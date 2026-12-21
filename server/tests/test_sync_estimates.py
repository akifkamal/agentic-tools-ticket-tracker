"""Estimates in the sync response (stage 4 of docs/prd/issue-estimates.md): the open, scored issues of the
GitHub projects a request covers, when the project has estimates enabled. Need a Postgres at TEST_DATABASE_URL."""
import unittest
import uuid
from unittest import mock

from app import queries, sync, views
from tests.test_api import TEST_DB, EstimatesCase, answers, body, session

FIELDS = {"ticket", "repo", "agent_tier", "agent_tier_p", "tokens", "tokens_low", "tokens_high", "tokens_suggested",
          "suggested_pct", "rate", "source"}


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SyncEstimatesTest(EstimatesCase):
    def setUp(self):
        super().setUp()
        self.alice = str(uuid.uuid4())

    def enable(self, project_id, on=True):
        with self.app.state.pool.connection() as conn:
            queries.set_estimates(conn, project_id, on)

    def widgets_sync(self):
        return self.sync(body(self.alice, sessions=[session("s5", "12")]))

    def test_response_carries_open_scored_issues(self):
        self.enable(self.gh)
        scored = self.issue("Scored")
        self.score(scored, answers())
        self.score(self.issue("Errored"), error="decider down")
        self.issue("Never scored")
        closed = self.issue("Closed", state="closed")
        self.score(closed, answers())
        res = self.widgets_sync()
        self.assertEqual(res["projects"], ["acme/widgets"])
        self.assertEqual(len(res["estimates"]), 1)
        est = res["estimates"][0]
        self.assertEqual(set(est), FIELDS)
        name = self.sql("SELECT ticket FROM tickets WHERE ticket_id = %s", scored)["ticket"]
        # The same numbers as the Estimates view.
        row = next(r for r in self.data()["rows"] if r["ticket_id"] == scored)
        self.assertEqual(est, {
            "ticket": name, "repo": "acme/widgets", "agent_tier": "3", "agent_tier_p": 0.6,
            "tokens": round(row["tokens"]), "tokens_low": round(row["tokens_low"]),
            "tokens_high": round(row["tokens_high"]), "tokens_suggested": round(row["tokens_suggested"]),
            "suggested_pct": 75, "rate": 3.0, "source": "decider guess"})
        self.assertEqual((est["tokens"], est["tokens_suggested"]), (447214, 668740))

    def test_cap_per_project(self):
        self.enable(self.gh)
        ids = [self.issue(f"Issue {n}") for n in range(3)]
        for ticket_id in ids:
            self.score(ticket_id, answers())
        with mock.patch.object(sync, "SYNC_ESTIMATES_MAX", 2):
            res = self.widgets_sync()
        names = {self.sql("SELECT ticket FROM tickets WHERE ticket_id = %s", i)["ticket"] for i in ids[1:]}
        self.assertEqual({e["ticket"] for e in res["estimates"]}, names)   # the newest issues

    def test_project_without_estimates_enabled(self):
        self.score(self.issue("Scored"), answers())
        self.assertEqual(self.widgets_sync()["estimates"], [])

    def test_other_providers_and_projects_get_none(self):
        self.enable(self.gh)
        self.enable(self.other)
        self.score(self.issue("Scored"), answers())
        gitlab = self.sql("SELECT ticket_id FROM tickets WHERE project_id = %s", self.other)["ticket_id"]
        self.score(gitlab, answers())
        res = self.sync(body(self.alice, sessions=[session("s6", "PROJ-7", remote="git@gitlab.com:team/app.git"),
                                                   session("s7", "x", remote=None, cwd="/work/scratch")]))
        self.assertEqual(len(res["projects"]), 2)
        self.assertEqual(res["estimates"], [])
        self.assertEqual(self.sync(body(self.alice))["estimates"], [])      # an empty request covers nothing

    def test_estimate_failure_never_fails_the_sync(self):
        self.enable(self.gh)
        self.score(self.issue("Scored"), answers())
        with mock.patch.object(views, "Engine", side_effect=RuntimeError("boom")), \
                self.assertLogs("ticket_tracker.sync", "ERROR") as logs:
            res = self.sync(body(self.alice, sessions=[session("s5", "12")]))
        self.assertIsNone(res["estimates"])                  # null: the client keeps what it has
        self.assertEqual(res["accepted_sessions"], 1)
        self.assertIn("boom", "\n".join(logs.output))
        self.assertIsNotNone(self.sql("SELECT 1 FROM sessions WHERE session_id = 's5'"))  # the sync was kept
        # A failing query too (it aborts the transaction): the connection is still usable afterwards.
        broken = lambda conn, *args: conn.execute("SELECT * FROM no_such_table")  # noqa: E731
        with mock.patch.object(queries, "open_scored_issues", side_effect=broken), \
                self.assertLogs("ticket_tracker.sync", "ERROR"):
            self.assertIsNone(self.widgets_sync()["estimates"])
        self.assertEqual(len(self.widgets_sync()["estimates"]), 1)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SyncEstimatesCacheTest(EstimatesCase):
    """`views.sync_estimates` keeps each project's list for `SYNC_CACHE_SECONDS`, keyed by a cheap fingerprint
       (scores, active models, budgeting settings, the project's tickets), so a client's sync pass of several
       requests builds one `Engine` per project."""

    def setUp(self):
        super().setUp()
        self.alice = str(uuid.uuid4())
        with self.app.state.pool.connection() as conn:
            queries.set_estimates(conn, self.gh, True)
        self.score(self.issue("Scored"), answers())
        self.addCleanup(views.clear_sync_cache)

    def run_counted(self, times=1, now=None):
        """Sync `times` requests; (estimates of the last one, Engines built)."""
        with mock.patch.object(views, "Engine", wraps=views.Engine) as engine:
            if now is not None:
                clock = mock.patch.object(views.time, "monotonic", return_value=now)
                clock.start()
                self.addCleanup(clock.stop)
            for _ in range(times):
                res = self.sync(body(self.alice, sessions=[session("s5", "12")]))
            if now is not None:
                clock.stop()
        return res["estimates"], engine.call_count

    def test_second_request_within_the_ttl_reuses_the_estimates(self):
        first, built = self.run_counted(3)
        self.assertEqual((len(first), built), (1, 1))
        again, built = self.run_counted()
        self.assertEqual((again, built), (first, 0))

    def test_a_new_score_invalidates(self):
        self.run_counted()
        self.score(self.issue("Another"), answers())
        estimates, built = self.run_counted()
        self.assertEqual((len(estimates), built), (2, 1))

    def test_a_new_active_model_invalidates(self):
        self.run_counted()
        self.sql("INSERT INTO ticket_models (kind, project_id, version, scorer_version, n_rows, sklearn_version, "
                 "active) VALUES ('tokens', NULL, 1, 'v1', 50, 'x', true)")
        self.assertEqual(self.run_counted()[1], 1)

    def test_a_scope_going_live_or_back_invalidates(self):
        self.run_counted()
        for project_id, agent_model in ((self.gh, "claude-opus-4-5"), (None, None)):
            for live in (True, False):
                with self.app.state.pool.connection() as conn:
                    queries.save_model_scope(conn, "tokens", project_id, agent_model, n=10, error_classifier=0.2,
                                             error_baseline=0.5, win_share=0.8, live=live)
                self.assertEqual(self.run_counted()[1], 1)
        with self.app.state.pool.connection() as conn:                  # another project's scope: no rebuild
            queries.save_model_scope(conn, "tokens", self.other, "gpt-5", n=10, error_classifier=0.2,
                                     error_baseline=0.5, win_share=0.8, live=True)
        self.assertEqual(self.run_counted()[1], 0)

    def test_a_budgeting_change_invalidates(self):
        self.assertEqual(self.run_counted()[0][0]["rate"], 3.0)
        self.sql("UPDATE projects SET usd_per_mtok = 5 WHERE project_id = %s", self.gh)
        estimates, built = self.run_counted()
        self.assertEqual((estimates[0]["rate"], built), (5.0, 1))
        self.sql("INSERT INTO app_settings (key, value) VALUES ('hourly_rate', '80')")
        self.assertEqual(self.run_counted()[1], 1)

    def test_a_closed_ticket_invalidates(self):
        self.run_counted()
        self.sql("UPDATE tickets SET state = 'closed' WHERE project_id = %s", self.gh)
        self.assertEqual(self.run_counted(), ([], 0))      # no open scored issue: no Engine at all

    def test_ttl_expiry_rebuilds(self):
        start = views.time.monotonic()
        self.assertEqual(self.run_counted(now=start)[1], 1)
        self.assertEqual(self.run_counted(now=start + views.SYNC_CACHE_SECONDS - 1)[1], 0)
        self.assertEqual(self.run_counted(now=start + views.SYNC_CACHE_SECONDS + 1)[1], 1)

    def test_cache_is_bounded(self):
        with mock.patch.object(views, "SYNC_CACHE_SIZE", 1):
            self.run_counted()
            other = {"project_id": self.other, "repo": "team/app"}
            with self.app.state.pool.connection() as conn:
                views.sync_estimates(conn, self.app.state.settings, other, 10)
            self.assertEqual(len(views._SYNC_CACHE), 1)


if __name__ == "__main__":
    unittest.main()
