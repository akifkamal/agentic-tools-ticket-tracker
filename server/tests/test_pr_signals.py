"""PR signals collection for finished tickets (validator loop). Needs a Postgres at TEST_DATABASE_URL."""
import asyncio
import unittest
import uuid

import httpx

from app.secrets import encrypt
from app.validator import collect_pr_signals
from tests.test_api import TEST_DB, DatabaseCase, body, session, usage


def xref(number, repo="acme/widgets"):
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": {
        "number": number, "repository": {"full_name": repo},
        "pull_request": {"merged_at": "2026-11-10T12:00:00Z"}}}}


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class PrSignalsTest(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.cid = str(uuid.uuid4())
        self.timelines = {}       # issue number -> timeline events
        self.pulls_status = 200   # status of every /pulls/ request
        self.timeline_status = {}  # issue number -> status of its timeline (default 200)
        self.seen = []

        def github(request):
            self.seen.append(request)
            parts = request.url.path.split("/")  # "", repos, acme, widgets, issues|pulls, n[, timeline|reviews]
            if parts[4] == "issues" and parts[6:] == ["timeline"]:
                if self.timeline_status.get(int(parts[5]), 200) != 200:
                    return httpx.Response(self.timeline_status[int(parts[5])])
                return httpx.Response(200, json=self.timelines.get(int(parts[5]), []))
            if parts[4] == "pulls":
                if self.pulls_status != 200:
                    return httpx.Response(self.pulls_status)
                if parts[6:] == ["reviews"]:
                    return httpx.Response(200, json=[{"state": "APPROVED", "submitted_at": "2026-11-08T10:00:00Z"}])
                return httpx.Response(200, json={"number": int(parts[5]), "additions": 40, "deletions": 4,
                                                 "review_comments": 2, "created_at": "2026-11-05T09:00:00Z",
                                                 "merged_at": "2026-11-10T12:00:00Z"})
            return httpx.Response(404)
        self.transport = httpx.MockTransport(github)

    def ticket(self, number, state="closed", tokens=6000, days_ago=8, late=False, score=True):
        """A ticket #number with one usage row of 2 * `tokens` tokens recorded `days_ago` days ago."""
        sid = f"s{number}"
        self.sync(body(self.cid, sessions=[session(sid, str(number))],
                       usage=[usage(f"u{number}", sid, str(number), tokens=tokens)]))
        with self.app.state.pool.connection() as conn:
            ticket_id = conn.execute("SELECT ticket_id FROM tickets WHERE ticket = %s",
                                     (f"#{number}",)).fetchone()["ticket_id"]
            conn.execute("UPDATE tickets SET state = %s, validation_status = 'valid' WHERE ticket_id = %s",
                         (state, ticket_id))
            conn.execute("UPDATE usage SET recorded_at = now() - make_interval(days => %s) WHERE ticket_id = %s",
                         (days_ago, ticket_id))
            if score:
                # A baseline: scored before the first usage (queries.finished_tickets).
                conn.execute("INSERT INTO ticket_scores (ticket_id, scorer_version, answers, late, scored_at) "
                             "VALUES (%s, 'v1', '{}'::jsonb, %s, now() - make_interval(days => %s))",
                             (ticket_id, late, days_ago + 1))
        return ticket_id

    def collect(self, secret_key=None, limit=5):
        async def run():
            async with httpx.AsyncClient(transport=self.transport) as http:
                return await collect_pr_signals(self.app.state.pool, self.registry, http, secret_key, limit=limit)
        return asyncio.run(run())

    def prs(self, ticket_id):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT * FROM ticket_prs WHERE ticket_id = %s ORDER BY pr_number",
                                (ticket_id,)).fetchall()

    def fetched_at(self, ticket_id):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT prs_fetched_at FROM tickets WHERE ticket_id = %s",
                                (ticket_id,)).fetchone()["prs_fetched_at"]

    def token_missing(self):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT token_missing FROM projects WHERE repo = 'acme/widgets'").fetchone()[
                "token_missing"]

    def test_finished_ticket_gets_its_prs(self):
        done = self.ticket(12)
        self.timelines[12] = [xref(30), xref(31), xref(32, repo="other/repo")]
        unfinished = [self.ticket(13, state="open"), self.ticket(14, days_ago=2), self.ticket(15, tokens=1000),
                      self.ticket(16, late=True), self.ticket(17, score=False)]
        for n in (13, 14, 15, 16, 17):
            self.timelines[n] = [xref(40 + n)]

        self.collect()
        rows = self.prs(done)
        self.assertEqual([r["pr_number"] for r in rows], [30, 31])
        first = rows[0]
        self.assertEqual((first["additions"], first["deletions"], first["review_comments"], first["review_rounds"]),
                         (40, 4, 2, 1))
        self.assertEqual(first["first_approved_at"].isoformat(), "2026-11-08T10:00:00+00:00")
        self.assertEqual(first["opened_at"].isoformat(), "2026-11-05T09:00:00+00:00")
        self.assertIsNotNone(self.fetched_at(done))
        for ticket_id in unfinished:
            self.assertEqual(self.prs(ticket_id), [])
            self.assertIsNone(self.fetched_at(ticket_id))

        # Fetched recently: not refetched. Once stale, the ticket's set is replaced.
        self.seen.clear()
        self.collect()
        self.assertEqual(self.seen, [])
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE tickets SET prs_fetched_at = now() - interval '8 days'")
        self.timelines[12] = [xref(31)]
        self.collect()
        self.assertEqual([r["pr_number"] for r in self.prs(done)], [31])

    def set_token(self, token="project-tok"):
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE projects SET token_enc = %s", (encrypt("key1", token),))

    def test_unreadable_pulls_are_reported_and_the_pass_continues(self):
        first, second = self.ticket(12), self.ticket(13)
        self.timelines[12] = self.timelines[13] = [xref(30)]
        self.pulls_status = 403
        self.set_token()
        self.collect(secret_key="key1")
        self.assertEqual(self.token_missing(), ["pulls"])
        self.assertIsNotNone(self.fetched_at(first))
        self.assertIsNotNone(self.fetched_at(second))  # still attempted after the first failed
        self.assertEqual(len([r for r in self.seen if r.url.path.endswith("/timeline")]), 2)

        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE tickets SET prs_fetched_at = NULL")
        self.collect(secret_key="key1")
        self.assertEqual(self.token_missing(), ["pulls"])  # no duplicates

        # A successful fetch with the project token clears the flag.
        self.pulls_status = 200
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE projects SET token_missing = '{issues,pulls}'")
            conn.execute("UPDATE tickets SET prs_fetched_at = NULL")
        self.collect(secret_key="key1")
        self.assertEqual(self.token_missing(), ["issues"])

    def test_unreadable_pulls_with_the_global_token_only_warn(self):
        self.ticket(12)
        self.timelines[12] = [xref(30)]
        self.pulls_status = 403
        with self.assertLogs("ticket_tracker.validator", "WARNING") as logs:
            self.collect()
        self.assertIsNone(self.token_missing())  # the settings page is about the project's own token
        self.assertIn("global token", "\n".join(logs.output))

    def test_token_replaced_mid_pass_is_not_flagged(self):
        self.ticket(12)
        self.timelines[12] = [xref(30)]
        self.set_token("old-tok")

        def github(request, inner=self.transport.handler):
            if "/pulls/" in request.url.path:
                self.set_token("new-tok")  # the user saves a new token while the pass runs
                with self.app.state.pool.connection() as conn:
                    conn.execute("UPDATE projects SET token_missing = '{}'")
                return httpx.Response(403)
            return inner(request)
        self.transport = httpx.MockTransport(github)
        self.collect(secret_key="key1")
        self.assertEqual(self.token_missing(), [])

    def test_timeline_403_is_a_per_ticket_failure(self):
        first, second = self.ticket(12), self.ticket(13)
        self.timelines[13] = [xref(30)]
        self.timeline_status[12] = 403  # e.g. the issue moved to a repo the token can't read
        self.collect()
        self.assertIsNotNone(self.fetched_at(first))
        self.assertIsNotNone(self.fetched_at(second))  # the pass went on to the next ticket
        self.assertEqual([r["pr_number"] for r in self.prs(second)], [30])
        self.assertIsNone(self.token_missing())

    def test_rate_limit_stops_the_pass(self):
        first, second = self.ticket(12), self.ticket(13)
        self.timelines[12] = self.timelines[13] = [xref(30)]
        self.pulls_status = 429
        self.collect()
        self.assertEqual(len([r for r in self.seen if r.url.path.endswith("/timeline")]), 1)
        self.assertIsNone(self.fetched_at(first))  # retried on a later pass
        self.assertIsNone(self.fetched_at(second))
        self.assertIsNone(self.token_missing())

    def test_other_errors_are_logged_and_skipped(self):
        first, second = self.ticket(12), self.ticket(13)
        self.timelines[12] = self.timelines[13] = [xref(30)]
        self.pulls_status = 500
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE projects SET token_enc = %s", (encrypt("key1", "project-tok"),))
        with self.assertLogs("ticket_tracker.validator", "WARNING") as logs:
            self.collect(secret_key="key1")
        self.assertIsNotNone(self.fetched_at(first))
        self.assertIsNotNone(self.fetched_at(second))
        output = "\n".join(logs.output)
        self.assertIn("#12", output)
        self.assertNotIn("project-tok", output)

    def test_project_token_is_used(self):
        self.ticket(12)
        self.timelines[12] = [xref(30)]
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE projects SET token_enc = %s", (encrypt("key1", "project-tok"),))
        self.collect(secret_key="key1")
        self.assertTrue(self.seen)
        self.assertEqual({r.headers.get("Authorization") for r in self.seen}, {"Bearer project-tok"})


if __name__ == "__main__":
    unittest.main()
