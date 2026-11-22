"""Query tests. Need a Postgres at TEST_DATABASE_URL; each test works in its own schema, dropped afterwards."""
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import queries
from app.db import SCHEMA

TEST_DB = os.environ.get("TEST_DATABASE_URL")
CLIENT = str(uuid.uuid4())


def at(day, hour=10):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


def ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


class DbCase(unittest.TestCase):
    def setUp(self):
        self.schema = f"tt_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {self.schema}")
        url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        self.conn.execute(SCHEMA)
        self.conn.execute("INSERT INTO clients (client_id) VALUES (%s)", (CLIENT,))
        self.project = self.conn.execute(
            "INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets') RETURNING project_id"
        ).fetchone()["project_id"]
        self.ticket = self.new_ticket("12")
        self.other = self.new_ticket("13")

    def tearDown(self):
        self.conn.close()
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def new_ticket(self, name):
        return self.conn.execute("INSERT INTO tickets (project_id, ticket) VALUES (%s, %s) RETURNING ticket_id",
                                 (self.project, name)).fetchone()["ticket_id"]

    def score(self, when, ticket=None, error=None, late=False, answers=None):
        return self.conn.execute(
            "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, error, late, answers) "
            "VALUES (%s, %s, 'v1', %s, %s, %s) RETURNING score_id",
            (ticket or self.ticket, when, error, late, answers and Jsonb(answers))).fetchone()["score_id"]

    def use(self, uid, when, session="s1", ticket=None, tokens=0, cost=None, model=None, project=None,
            subagent=False):
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
            "input_tokens, cost_usd, model, is_subagent) VALUES (%s, %s, %s, 'claude', %s, %s, %s, %s, %s, %s, %s)",
            (CLIENT, uid, session, project or self.project, ticket or self.ticket, when, tokens, cost, model,
             subagent))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BaselineScoreTest(DbCase):

    def baseline(self):
        row = queries.baseline_score(self.conn, self.ticket)
        return row and row["score_id"]

    def test_no_scores(self):
        self.score(at(1), ticket=self.other)
        self.assertIsNone(queries.baseline_score(self.conn, self.ticket))

    def test_no_usage_takes_the_latest_score(self):
        self.score(at(1))
        latest = self.score(at(3))
        self.score(at(2))
        self.score(at(4), error="decider down")
        self.score(at(5), ticket=self.other)
        self.use("o1", at(1, 0), ticket=self.other)
        self.assertEqual(self.baseline(), latest)

    def test_last_score_before_first_usage(self):
        self.score(at(1))
        before = self.score(at(2))
        self.use("u1", at(3))
        self.score(at(4))
        self.assertEqual(self.baseline(), before)
        row = queries.baseline_score(self.conn, self.ticket)
        self.assertEqual((row["ticket_id"], row["scorer_version"]), (self.ticket, "v1"))

    def test_error_rows_are_skipped(self):
        good = self.score(at(1))
        self.score(at(2), error="codegraph crashed")
        self.use("u1", at(3))
        self.assertEqual(self.baseline(), good)

    def test_only_scores_after_usage(self):
        self.use("u1", at(1))
        self.score(at(2))
        self.assertIsNone(queries.baseline_score(self.conn, self.ticket))

    def test_late_scores_are_never_baselines(self):
        good = self.score(at(1))
        self.score(at(2), late=True)  # timed before the usage only artificially: a late score comes after it
        self.use("u1", at(3))
        self.assertEqual(self.baseline(), good)
        self.conn.execute("DELETE FROM usage")
        self.assertEqual(self.baseline(), good)  # without usage too

    def test_earliest_usage_across_sessions_counts(self):
        early = self.score(at(1))
        self.use("u2", at(2), session="s1")
        self.score(at(3))
        self.use("u1", at(5), session="s2")
        self.assertEqual(self.baseline(), early)


def tier(name, p=0.7):
    return {"agent_tier": {name: p, "other": round(1 - p, 2)}}


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class FinishedTicketsTest(DbCase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def finished(self, name, state="closed", tokens=20000, last_used=10, answers=None, late=False, project=None,
                 cost=1.5):
        """A ticket scored 30 days ago and used in two calls (20 days ago, and `last_used` days ago by a subagent)."""
        project = project or self.project
        tid = self.conn.execute("INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, %s) "
                                "RETURNING ticket_id", (project, name, state)).fetchone()["ticket_id"]
        self.score(ago(30), ticket=tid, late=late, answers=answers or tier("easy"))
        for i, (when, share) in enumerate(((20, tokens // 2), (last_used, tokens - tokens // 2))):
            self.n += 1
            self.use(f"f{self.n}", ago(when), ticket=tid, tokens=share, cost=cost / 2, project=project,
                     subagent=bool(i))
        return tid

    def ids(self, project_id=None):
        return {r["ticket_id"] for r in queries.finished_tickets(self.conn, project_id)}

    def test_definition(self):
        good = self.finished("20")
        self.finished("21", state="open")
        self.finished("22", last_used=3)
        self.finished("23", tokens=9000)
        self.finished("24", late=True)
        bare = self.conn.execute("INSERT INTO tickets (project_id, ticket, state) VALUES (%s, '25', 'closed') "
                                 "RETURNING ticket_id", (self.project,)).fetchone()["ticket_id"]
        self.use("bare", ago(20), ticket=bare, tokens=50000)  # no score at all
        self.assertEqual(self.ids(), {good})
        row = queries.finished_tickets(self.conn)[0]
        self.assertEqual((row["project_id"], row["tokens"], row["cost"], row["unpriced"]),
                         (self.project, 20000, 1.5, 0))
        self.assertEqual(row["answers"], tier("easy"))
        self.assertNotIn("token_enc", row)  # only the PR signals collector needs the token
        self.assertIn("token_enc", queries.finished_tickets(self.conn, prs_due_limit=5)[0])
        self.use("free", ago(20), ticket=good, tokens=10)  # an unpriced call
        row = queries.finished_tickets(self.conn)[0]
        self.assertEqual((row["tokens"], row["cost"], row["unpriced"]), (20010, 1.5, 1))

    def test_baseline_is_the_score_before_first_usage(self):
        tid = self.finished("20", answers=tier("easy"))
        self.score(ago(19), ticket=tid, answers=tier("hard"))  # after the first usage: not the baseline
        self.score(ago(25), ticket=tid, error="down")
        self.assertEqual(queries.finished_tickets(self.conn)[0]["answers"], tier("easy"))

    def test_reopened_ticket_drops_out(self):
        tid = self.finished("20")
        self.conn.execute("UPDATE tickets SET state = 'open' WHERE ticket_id = %s", (tid,))
        self.assertEqual(self.ids(), set())

    def test_project_filter_and_history(self):
        other = self.conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/other') "
                                  "RETURNING project_id").fetchone()["project_id"]
        self.finished("20", tokens=20000, answers=tier("easy"))
        self.finished("21", tokens=30000, answers=tier("hard"))
        self.finished("22", tokens=40000, answers=tier("easy", 0.4))  # "other" wins at 0.6
        o = self.finished("30", tokens=50000, answers=tier("easy"), project=other)
        self.assertEqual(self.ids(other), {o})
        proj, glob = queries.history_by_tier(self.conn, self.project)
        self.assertEqual({k: sorted(v) for k, v in proj.items()},
                         {"easy": [20000], "hard": [30000], "other": [40000]})
        self.assertEqual({k: sorted(v) for k, v in glob.items()},
                         {"easy": [20000, 50000], "hard": [30000], "other": [40000]})


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class RateTest(DbCase):
    def test_observed_rate(self):
        self.assertIsNone(queries.observed_rate(self.conn))
        self.use("a", ago(1), tokens=1_000_000, cost=3.0, model="opus")
        self.use("b", ago(2), tokens=5_000_000, cost=None, model="opus")  # unpriced: ignored
        self.assertAlmostEqual(queries.observed_rate(self.conn), 3.0)
        self.use("c", ago(3), tokens=1_000_000, cost=1.0, model="haiku")
        self.assertAlmostEqual(queries.observed_rate(self.conn, self.project), 2.0)
        self.assertIsNone(queries.observed_rate(self.conn, project_id=self.project + 1))
        self.use("old", ago(100), tokens=1_000_000, cost=100.0, model="haiku")  # outside 90 days
        self.assertAlmostEqual(queries.observed_rate(self.conn), 2.0)
        self.assertAlmostEqual(queries.observed_rate(self.conn, days=120), 104 / 3)

    def test_observed_rates_by_model(self):
        self.assertEqual(queries.observed_rates_by_model(self.conn), {})
        self.use("a", ago(1), tokens=1_000_000, cost=3.0, model="opus")
        self.use("b", ago(1), tokens=999_999, cost=1.0, model="haiku")  # under 1M priced tokens: left out
        self.use("c", ago(1), tokens=5_000_000, cost=None, model="haiku")  # unpriced: ignored
        self.use("old", ago(100), tokens=1_000_000, cost=9.0, model="sonnet")  # outside 90 days
        rates = queries.observed_rates_by_model(self.conn)
        self.assertEqual(set(rates), {"opus"})
        self.assertAlmostEqual(rates["opus"], 3.0)
        self.assertEqual(queries.observed_rates_by_model(self.conn, self.project + 1), {})

    def test_below_threshold(self):
        self.use("a", ago(1), tokens=999_999, cost=3.0)
        self.assertIsNone(queries.observed_rate(self.conn))

    def test_models_seen(self):
        self.use("a", ago(1), tokens=10, model="haiku")
        self.use("b", ago(1), tokens=10, model="opus")
        self.use("c", ago(1), tokens=10, model="opus")
        self.use("d", ago(1), tokens=10)
        self.assertEqual(queries.models_seen(self.conn), ["opus", "haiku"])
        self.assertEqual(queries.models_seen(self.conn, self.project + 1), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LatestScoresTest(DbCase):
    def test_latest_scores(self):
        self.conn.execute("UPDATE tickets SET state = 'open'")
        self.score(at(1), answers=tier("easy"))
        self.score(at(2), answers=tier("hard"), late=True)
        self.score(at(3), error="decider down")
        self.score(at(1), ticket=self.other, error="old error")
        self.score(at(2), ticket=self.other, error="new error")
        closed = self.new_ticket("14")
        self.conn.execute("UPDATE tickets SET state = 'closed' WHERE ticket_id = %s", (closed,))
        self.score(at(1), ticket=closed, answers=tier("easy"))
        fresh = self.new_ticket("15")
        self.conn.execute("UPDATE tickets SET state = 'open' WHERE ticket_id = %s", (fresh,))
        self.use("u1", at(4))
        rows = {r["ticket_id"]: r for r in queries.latest_scores(self.conn, self.project)}
        self.assertEqual(set(rows), {self.ticket, self.other, fresh})
        mine = rows[self.ticket]
        self.assertEqual((mine["ticket"], mine["answers"], mine["late"], mine["scored_at"], mine["error"]),
                         ("12", tier("hard"), True, at(2), None))
        self.assertEqual((rows[self.other]["answers"], rows[self.other]["error"]), (None, "new error"))
        self.assertEqual((rows[fresh]["answers"], rows[fresh]["error"]), (None, None))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SettingsTest(DbCase):
    def test_app_settings(self):
        self.assertEqual(queries.get_app_settings(self.conn), {})
        queries.set_app_setting(self.conn, "hourly_rate", "80")
        queries.set_app_setting(self.conn, "budget_model", "opus")
        queries.set_app_setting(self.conn, "hourly_rate", "90")
        self.assertEqual(queries.get_app_settings(self.conn), {"hourly_rate": "90", "budget_model": "opus"})
        queries.set_app_setting(self.conn, "hourly_rate", None)
        queries.set_app_setting(self.conn, "budget_model", "")
        self.assertEqual(queries.get_app_settings(self.conn), {})

    def test_project_budgeting(self):
        self.assertEqual(queries.project_budgeting(self.conn, self.project),
                         {"budget_model": None, "usd_per_mtok": None, "hourly_rate": None})
        queries.set_project_budgeting(self.conn, self.project, "opus", 4.5, 100.0)
        self.assertEqual(queries.project_budgeting(self.conn, self.project),
                         {"budget_model": "opus", "usd_per_mtok": 4.5, "hourly_rate": 100.0})
        queries.set_project_budgeting(self.conn, self.project, None, None, 100.0)
        self.assertIsNone(queries.project_budgeting(self.conn, self.project)["usd_per_mtok"])

    def test_ticket_effort(self):
        self.assertIsNone(queries.ticket_effort(self.conn, self.ticket))
        queries.set_ticket_effort(self.conn, self.ticket, 1.5, None)
        queries.set_ticket_effort(self.conn, self.ticket, 2.0, 6.0)
        row = queries.ticket_effort(self.conn, self.ticket)
        self.assertEqual((row["review_hours"], row["by_hand_hours"]), (2.0, 6.0))
        self.assertIsNotNone(row["entered_at"])
        queries.set_ticket_effort(self.conn, self.ticket, None, None)
        self.assertIsNone(queries.ticket_effort(self.conn, self.ticket))

    def test_ticket_prs(self):
        self.assertEqual(queries.ticket_prs(self.conn, self.ticket), [])
        for n, merged in ((7, at(3)), (5, at(1))):
            self.conn.execute("INSERT INTO ticket_prs (ticket_id, pr_number, merged_at, review_rounds) "
                              "VALUES (%s, %s, %s, 2)", (self.ticket, n, merged))
        self.assertEqual([r["pr_number"] for r in queries.ticket_prs(self.conn, self.ticket)], [5, 7])


if __name__ == "__main__":
    unittest.main()
