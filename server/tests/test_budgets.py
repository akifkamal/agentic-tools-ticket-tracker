"""Budget history and admin budgets (stage 5 of docs/prd/issue-estimates.md): budget events in the sync, admin
budgets set on the ticket page, and what the sync response hands back. Need a Postgres at TEST_DATABASE_URL."""
import unittest
import uuid

from app import queries
from tests.test_api import (KEY, SAME_ORIGIN, TEST_DB, EstimatesCase, answers, body, section, session, usage)


def budget(eid, sid, ticket, usd=None, tokens=None, source="user", set_at="2026-11-18T10:02:00+00:00"):
    return {"event_id": eid, "session_id": sid, "ticket": ticket, "budget_usd": usd, "budget_tokens": tokens,
            "source": source, "set_at": set_at}


def with_budgets(payload, *budgets):
    return {**payload, "budgets": list(budgets)}


class BudgetCase(EstimatesCase):
    def setUp(self):
        super().setUp()
        self.alice = str(uuid.uuid4())

    def post_sync(self, payload):
        return self.client.post("/api/v1/sync", json=payload, headers=KEY)

    def events(self, ticket_id):
        with self.app.state.pool.connection() as conn:
            return queries.budget_history(conn, ticket_id)

    def ticket_id(self, repo, name):
        return self.sql("SELECT t.ticket_id FROM tickets t JOIN projects p USING (project_id) "
                        "WHERE p.repo = %s AND t.ticket = %s", repo, name)["ticket_id"]

    def set_admin(self, ticket_id, usd=None, tokens=None, who="u"):
        with self.app.state.pool.connection() as conn:
            queries.set_admin_budget(conn, ticket_id, usd, tokens, who)

    def clear_admin(self, ticket_id, who="u"):
        with self.app.state.pool.connection() as conn:
            return queries.clear_admin_budget(conn, ticket_id, who)

    def post_budget(self, ticket_id, data, action="budget", auth=("u", "p"), headers=SAME_ORIGIN):
        return self.client.post(f"/tickets/{ticket_id}/{action}", data=data, auth=auth, headers=headers,
                                follow_redirects=False)

    def ticket_page(self, ticket_id):
        resp = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SyncBudgetTest(BudgetCase):
    def test_events_are_stored_once(self):
        payload = with_budgets(body(self.alice, sessions=[session("s5", "12")]),
                               budget("e1", "s5", "12", usd=5.0, source="default"),
                               budget("e2", "s5", "12", tokens=2_000_000, set_at="2026-11-18T10:03:00+00:00"))
        self.sync(payload)
        self.sync(payload)                                   # a resend is harmless
        events = self.events(self.ticket_id("acme/widgets", "#12"))
        self.assertEqual([(e["source"], e["budget_usd"], e["budget_tokens"], e["set_by"]) for e in events],
                         [("user", None, 2_000_000, "dev@laptop"), ("default", 5.0, None, "dev@laptop")])

    def test_event_for_a_stored_session(self):
        self.sync(body(self.alice, sessions=[session("s5", "12")]))
        self.sync(with_budgets(body(self.alice), budget("e1", "s5", "#12", usd=3.0)))  # session already on the server
        self.assertEqual(len(self.events(self.ticket_id("acme/widgets", "#12"))), 1)

    def test_unknown_session_is_rejected(self):
        resp = self.post_sync(with_budgets(body(self.alice, sessions=[session("s5", "12")]),
                                           budget("e1", "nope", "12", usd=3.0)))
        self.assertEqual(resp.status_code, 422, resp.text)
        # Nothing of the request was kept.
        self.assertIsNone(self.sql("SELECT 1 FROM sessions WHERE session_id = 's5'"))
        # Another client's session doesn't count either.
        bob = str(uuid.uuid4())
        self.sync(body(bob, sessions=[session("s7", "12")]))
        self.assertEqual(self.post_sync(with_budgets(body(self.alice), budget("e1", "s7", "12", usd=1))).status_code,
                         422)

    def test_invalid_events_are_rejected(self):
        base = body(self.alice, sessions=[session("s5", "12")])
        for bad in (budget("e1", "s5", "12", usd=-1), budget("e1", "s5", "12", tokens=-5),
                    budget("e1", "s5", "12", usd=1, source="admin"), budget("", "s5", "12", usd=1),
                    budget("e1", "s5", "", usd=1)):
            self.assertEqual(self.post_sync(with_budgets(base, bad)).status_code, 422, bad)

    def test_old_clients_still_sync(self):
        res = self.sync(body(self.alice, sessions=[session("s5", "12")], usage=[usage("u9", "s5", "12")]))
        self.assertEqual(res["accepted_usage"], 1)
        self.assertEqual(res["admin_budgets"], [])
        self.assertEqual(res["projects"], ["acme/widgets"])
        self.assertEqual(res["remotes"], [{"remote": "https://github.com/acme/widgets.git", "repo": "acme/widgets"}])
        empty = self.sync(body(self.alice))
        self.assertEqual((empty["admin_budgets"], empty["projects"], empty["remotes"], empty["tickets"]),
                         ([], [], [], []))

    def test_response_carries_admin_budgets_of_the_projects_in_the_request(self):
        unworked = self.issue("Not started")                 # no usage, no session
        worked = self.ticket_id("acme/widgets", "#12")
        self.set_admin(unworked, tokens=1_500_000, who="admin1")
        self.set_admin(worked, usd=20.0)
        gitlab = self.ticket_id("gitlab.com/team/app", "PROJ-7")
        self.set_admin(gitlab, usd=7.0)                      # another project: not in this request
        res = self.sync(body(self.alice, sessions=[session("s5", "12"),
                                                   session("s6", "12", remote="git@github.com:acme/widgets.git")]))
        self.assertEqual(res["projects"], ["acme/widgets"])
        got = {b["ticket"]: b for b in res["admin_budgets"]}
        self.assertEqual(set(got), {"#12", self.sql("SELECT ticket FROM tickets WHERE ticket_id = %s",
                                                     unworked)["ticket"]})
        mine = got["#12"]
        self.assertEqual((mine["repo"], mine["budget_usd"], mine["budget_tokens"], mine["set_by"]),
                         ("acme/widgets", 20.0, None, "u"))
        self.assertIsNotNone(mine["set_at"])
        other = next(b for t, b in got.items() if t != "#12")
        self.assertEqual((other["budget_usd"], other["budget_tokens"], other["set_by"]), (None, 1_500_000, "admin1"))
        self.assertEqual(res["remotes"], [
            {"remote": "git@github.com:acme/widgets.git", "repo": "acme/widgets"},
            {"remote": "https://github.com/acme/widgets.git", "repo": "acme/widgets"}])

        # A usage-only request covers its stored sessions' projects; a cleared budget is gone.
        self.assertTrue(self.clear_admin(worked))
        res = self.sync(body(self.alice, usage=[usage("u9", "s6", "12")]))
        self.assertEqual(res["projects"], ["acme/widgets"])
        self.assertEqual([b["budget_tokens"] for b in res["admin_budgets"]], [1_500_000])
        self.assertEqual(res["remotes"], [])                 # no sessions in the request

    def test_budget_only_request_covers_its_project(self):
        self.sync(body(self.alice, sessions=[session("s6", "PROJ-7", remote="git@gitlab.com:team/app.git")]))
        gitlab = self.ticket_id("gitlab.com/team/app", "PROJ-7")
        self.set_admin(gitlab, usd=7.0)
        res = self.sync(with_budgets(body(self.alice), budget("e1", "s6", "PROJ-7", usd=1)))
        self.assertEqual(res["projects"], ["gitlab.com/team/app"])
        self.assertEqual([(b["ticket"], b["repo"], b["budget_usd"]) for b in res["admin_budgets"]],
                         [("PROJ-7", "gitlab.com/team/app", 7.0)])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class AdminBudgetQueryTest(BudgetCase):
    def test_set_and_clear_write_history_and_the_current_row(self):
        ticket_id = self.issue("Budgeted")
        self.assertFalse(self.clear_admin(ticket_id))        # nothing to clear: no-op, no event
        self.assertEqual(self.events(ticket_id), [])
        self.set_admin(ticket_id, usd=10.0, who="u")
        self.set_admin(ticket_id, usd=12.0, tokens=3_000_000, who="u")
        with self.app.state.pool.connection() as conn:
            now = queries.ticket_budget(conn, ticket_id)
        self.assertEqual((now["in_force"]["source"], now["in_force"]["budget_usd"], now["in_force"]["budget_tokens"],
                          now["in_force"]["set_by"]), ("admin", 12.0, 3_000_000, "u"))
        self.assertTrue(now["is_admin"])
        self.assertTrue(self.clear_admin(ticket_id, who="v"))
        self.assertEqual([(e["source"], e["budget_usd"], e["budget_tokens"], e["set_by"])
                          for e in self.events(ticket_id)],
                         [("admin cleared", None, None, "v"), ("admin", 12.0, 3_000_000, "u"),
                          ("admin", 10.0, None, "u")])
        with self.app.state.pool.connection() as conn:
            now = queries.ticket_budget(conn, ticket_id)
            self.assertIsNone(now["in_force"])
            self.assertFalse(now["is_admin"])
            self.assertIsNone(self.sql("SELECT 1 FROM ticket_admin_budgets WHERE ticket_id = %s", ticket_id))

    def test_in_force_without_admin_is_the_latest_client_event(self):
        bob = str(uuid.uuid4())
        self.sync(with_budgets(body(self.alice, sessions=[session("s5", "12")]),
                               budget("e1", "s5", "12", usd=5.0, set_at="2026-11-18T10:00:00+00:00")))
        self.sync(with_budgets({**body(bob, sessions=[session("s9", "#12")]),
                                "client": {"client_id": bob, "user": "bob", "host": "desk"}},
                               budget("e1", "s9", "#12", tokens=900_000, source="auto",
                                      set_at="2026-11-18T11:00:00+00:00")))
        ticket_id = self.ticket_id("acme/widgets", "#12")
        with self.app.state.pool.connection() as conn:
            now = queries.ticket_budget(conn, ticket_id)
            by_project = queries.budgets_for_project(conn, self.gh)
        self.assertEqual((now["in_force"]["source"], now["in_force"]["budget_tokens"], now["in_force"]["set_by"]),
                         ("auto", 900_000, "bob@desk"))
        self.assertFalse(now["is_admin"])
        self.assertEqual([c["set_by"] for c in now["clients"]], ["bob@desk", "dev@laptop"])
        self.assertEqual((by_project[ticket_id]["budget_tokens"], by_project[ticket_id]["is_admin"]),
                         (900_000, False))
        self.set_admin(ticket_id, usd=30.0)
        with self.app.state.pool.connection() as conn:
            self.assertEqual(queries.budgets_for_project(conn, self.gh)[ticket_id]["budget_usd"], 30.0)
            self.assertTrue(queries.budgets_for_project(conn, self.gh)[ticket_id]["is_admin"])
            rows = queries.admin_budgets_for_projects(conn, [self.gh, self.other])
            self.assertEqual([(r["ticket"], r["repo"], r["budget_usd"]) for r in rows],
                             [("#12", "acme/widgets", 30.0)])
            self.assertEqual(queries.admin_budgets_for_projects(conn, []), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BudgetPanelTest(BudgetCase):
    def test_set_and_clear_from_the_ticket_page(self):
        ticket_id = self.issue("Budgeted")
        resp = self.post_budget(ticket_id, {"budget_usd": "25", "budget_tokens": "2M"})
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertTrue(resp.headers["location"].startswith(f"/tickets/{ticket_id}?msg=admin-budget-saved&"))
        page = self.client.get(resp.headers["location"], auth=("u", "p")).text
        self.assertIn("Admin budget saved.", page)
        panel = section(page, "budget")
        for text in ("set by admin", "$25.00", "2.00M", "next sync"):
            self.assertIn(text, panel)
        self.assertIn("<form", section(page, "admin-budget"))
        with self.app.state.pool.connection() as conn:
            now = queries.ticket_budget(conn, ticket_id)
        self.assertEqual((now["in_force"]["budget_usd"], now["in_force"]["budget_tokens"], now["in_force"]["set_by"]),
                         (25.0, 2_000_000, "u"))
        resp = self.post_budget(ticket_id, {"budget_usd": "", "budget_tokens": "500k"})
        self.assertEqual(resp.status_code, 303, resp.text)
        with self.app.state.pool.connection() as conn:
            now = queries.ticket_budget(conn, ticket_id)
        self.assertEqual((now["in_force"]["budget_usd"], now["in_force"]["budget_tokens"]), (None, 500_000))
        resp = self.post_budget(ticket_id, {}, action="budget/clear")
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertTrue(resp.headers["location"].startswith(f"/tickets/{ticket_id}?msg=admin-budget-cleared&"))
        page = self.client.get(resp.headers["location"], auth=("u", "p")).text
        self.assertIn("Admin budget cleared.", page)
        panel = section(page, "budget")
        self.assertNotIn("set by admin", panel)
        self.assertIn("admin cleared", panel)                # in the history table
        self.assertEqual([e["source"] for e in self.events(ticket_id)], ["admin cleared", "admin", "admin"])
        # Nothing left to clear: a distinct message, and no history event.
        resp = self.post_budget(ticket_id, {}, action="budget/clear")
        self.assertTrue(resp.headers["location"].startswith(f"/tickets/{ticket_id}?msg=admin-budget-none&"))
        self.assertIn("No admin budget to clear.", self.client.get(resp.headers["location"], auth=("u", "p")).text)
        self.assertEqual(len(self.events(ticket_id)), 3)
        self.assertEqual(self.post_budget(999999, {"budget_usd": "1"}).status_code, 404)
        self.assertEqual(self.post_budget(999999, {}, action="budget/clear").status_code, 404)

    def test_validation(self):
        ticket_id = self.issue("Budgeted")
        for bad in ({}, {"budget_usd": "", "budget_tokens": " "}, {"budget_usd": "0"}, {"budget_usd": "-3"},
                    {"budget_usd": "abc"}, {"budget_usd": "nan"}, {"budget_usd": "inf"}, {"budget_usd": "1000001"},
                    {"budget_tokens": "0"}, {"budget_tokens": "1.5"}, {"budget_tokens": "abc"},
                    {"budget_tokens": "10000000001"}, {"budget_tokens": "11G"}, {"budget_tokens": "-5"}):
            resp = self.post_budget(ticket_id, bad)
            self.assertEqual(resp.status_code, 400, bad)
            self.assertRegex(resp.text, "USD budget|token budget")
        self.assertEqual(self.events(ticket_id), [])
        resp = self.post_budget(ticket_id, {"budget_usd": "abc", "budget_tokens": "7"})
        self.assertIn('value="abc"', section(resp.text, "admin-budget"))  # typed values are kept
        self.assertEqual(self.post_budget(ticket_id, {"budget_usd": "1000000", "budget_tokens": "10000000000"})
                         .status_code, 303)
        self.assertEqual(self.post_budget(ticket_id, {"budget_tokens": "1.5M"}).status_code, 303)
        with self.app.state.pool.connection() as conn:
            self.assertEqual(queries.ticket_budget(conn, ticket_id)["in_force"]["budget_tokens"], 1_500_000)

    def test_posts_need_login_and_same_origin(self):
        ticket_id = self.issue("Budgeted")
        for action in ("budget", "budget/clear"):
            data = {"budget_usd": "5"}
            self.assertEqual(self.post_budget(ticket_id, data, action, auth=None).status_code, 401)
            self.assertEqual(self.post_budget(ticket_id, data, action, auth=("u", "wrong")).status_code, 401)
            for headers in ({}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"}):
                self.assertEqual(self.post_budget(ticket_id, data, action, headers=headers).status_code, 403)
        self.assertEqual(self.events(ticket_id), [])

    def test_overridden_client_budgets_and_history(self):
        self.sync(with_budgets(body(self.alice, sessions=[session("s5", "12")]),
                               budget("e1", "s5", "12", usd=5.0, set_at="2026-11-18T10:00:00+00:00"),
                               budget("e2", "s5", "12", usd=8.0, set_at="2026-11-18T10:30:00+00:00")))
        ticket_id = self.ticket_id("acme/widgets", "#12")
        panel = section(self.ticket_page(ticket_id), "budget")
        self.assertIn("$8.00", panel)
        self.assertIn("dev@laptop", panel)
        self.assertNotIn("overridden by admin", panel)
        self.assertNotIn("set by admin", panel)
        self.assertIn("user", panel)

        self.set_admin(ticket_id, usd=40.0, who="boss")
        panel = section(self.ticket_page(ticket_id), "budget")
        self.assertIn("set by admin", panel)
        self.assertIn("boss", panel)
        self.assertIn("$40.00", panel)
        over = panel[panel.index("overridden by admin"):]
        self.assertIn("dev@laptop", over)
        self.assertIn("$8.00", over)
        history = panel[panel.index("<table"):]
        for text in ("2026-11-18 10:00", "2026-11-18 10:30", "$5.00", "$8.00", "$40.00", "boss", "admin"):
            self.assertIn(text, history)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EstimatesBudgetColumnTest(BudgetCase):
    def test_budget_column_with_admin_marker(self):
        scored = self.issue("Scored")
        self.score(scored, answers())
        unscored = self.issue("Unscored")
        plain = self.issue("No budget")
        self.score(plain, answers())
        self.set_admin(scored, tokens=1_200_000)
        self.set_admin(unscored, usd=9.0)
        page = self.page()
        self.assertIn(">Budget<", page)
        row = self.row(page, scored)
        self.assertIn("1.20M", row)
        self.assertIn(">admin<", row)
        row = self.row(page, unscored)
        self.assertIn("$9.00", row)
        self.assertIn(">admin<", row)
        self.assertNotIn(">admin<", self.row(page, plain))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlyBudgetTest(BudgetCase):
    password = None

    def test_no_form_and_posts_refused(self):
        ticket_id = self.issue("Budgeted")
        for action in ("budget", "budget/clear"):
            resp = self.client.post(f"/tickets/{ticket_id}/{action}", data={"budget_usd": "1"}, headers=SAME_ORIGIN)
            self.assertEqual(resp.status_code, 403)
        page = self.client.get(f"/tickets/{ticket_id}").text
        self.assertNotIn("<form", page)
        self.assertIn("read-only", section(page, "admin-budget"))


if __name__ == "__main__":
    unittest.main()
