"""Classifier training tests (stage 3): model storage, the training thresholds, promotion and the training loop.
The DB tests need a Postgres at TEST_DATABASE_URL; each works in its own schema, dropped afterwards."""
import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app import classifier, queries, trainer
from app.config import Settings
from app.db import make_pool
from app.questions import question_set, scorer_version
from tests import no_job_lock
from tests.test_queries import CLIENT, DbCase

TEST_DB = os.environ.get("TEST_DATABASE_URL")
MODEL = "decider-test"
VERSION = scorer_version(question_set(Settings()), MODEL)
LEVEL_TOKENS = (20_000, 80_000, 300_000, 1_200_000)    # tokens per feature level: the decider can't see it
LEVEL_HOURS = (0.5, 2.0, 6.0, 16.0)                     # review hours per feature level
ANSWERS = {"agent_tier": {"3": 1.0}, "human_tier": {"2": 1.0}, "implement_hours": {"1-4h": 1.0},
           "review_hours": {"<1h": 1.0}, "agent_tokens": {"200K-1M": 1.0}}


def settings(**kw):
    return Settings(decider_model=MODEL, **{"train_min_tickets": 20, "train_every": 20, **kw})


class TrainerCase(DbCase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def project_named(self, repo):
        return self.conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', %s) RETURNING project_id",
                                 (repo,)).fetchone()["project_id"]

    def done(self, count=1, *, project=None, version=VERSION, review=True, tokens=None):
        """`count` finished tickets whose tokens (and hand-entered review hours, with `review`) follow the
           `n_named_files` feature; each finishes a little later than the one before."""
        project = project or self.project
        for _ in range(count):
            self.n += 1
            level = self.n % 4
            ticket = self.conn.execute(
                "INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, 'closed') RETURNING ticket_id",
                (project, f"#{1000 + self.n}")).fetchone()["ticket_id"]
            finished = datetime.now(timezone.utc) - timedelta(days=30) + timedelta(minutes=self.n)
            self.conn.execute(
                "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, answers, features) "
                "VALUES (%s, %s, %s, %s, %s)",
                (ticket, finished - timedelta(days=10), version, Jsonb(ANSWERS),
                 Jsonb({"n_named_files": level, "codegraph": "off"})))
            self.conn.execute(
                "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
                "input_tokens) VALUES (%s, %s, 's', 'claude', %s, %s, %s, %s)",
                (CLIENT, f"u{self.n}", project, ticket, finished,
                 tokens if tokens is not None else LEVEL_TOKENS[level] + self.n))
            if review:
                self.conn.execute("INSERT INTO ticket_effort (ticket_id, review_hours) VALUES (%s, %s)",
                                  (ticket, LEVEL_HOURS[level]))

    def models(self, kind="tokens", project_id=None):
        return [m for m in queries.models_for(self.conn, project_id) if m["kind"] == kind]

    def train(self, s=None, kind="tokens", project_id=-1, force=False):
        return trainer.train_due(self.conn, s or settings(), kind, self.project if project_id == -1 else project_id,
                                 force=force)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainingRowsTest(TrainerCase):
    def test_row_shape(self):
        self.done(3)
        rows = queries.training_rows(self.conn, self.project, "tokens", VERSION)
        self.assertEqual(len(rows), 3)
        row = rows[0]
        self.assertEqual(row["answers"], ANSWERS)
        self.assertEqual(row["features"]["n_named_files"], 1)
        self.assertEqual(row["tokens"], LEVEL_TOKENS[1] + 1)
        self.assertEqual(row["review_hours"], LEVEL_HOURS[1])
        self.assertEqual(row["project_id"], self.project)
        self.assertIsNotNone(row["finished_at"])
        self.assertIn("ticket_id", row)

    def test_old_scorer_version_rows_are_excluded(self):
        self.done(4, version="old")
        self.done(2)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", VERSION)), 2)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", None)), 0)
        self.done(18, version="old")
        outcome = self.train()
        self.assertEqual(outcome.status, trainer.BELOW)
        self.assertEqual(self.models(), [])

    def test_review_kind_needs_hand_entered_hours(self):
        self.done(3)
        self.done(2, review=False)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", VERSION)), 5)
        review = queries.training_rows(self.conn, self.project, "review", VERSION)
        self.assertEqual(len(review), 3)
        self.assertTrue(all(r["review_hours"] > 0 for r in review))

    def test_pooled_rows_span_projects(self):
        other = self.project_named("acme/gadgets")
        self.done(2)
        self.done(3, project=other)
        self.assertEqual(len(queries.training_rows(self.conn, None, "tokens", VERSION)), 5)
        self.assertEqual(len(queries.training_rows(self.conn, other, "tokens", VERSION)), 3)

    def test_current_scorer_version(self):
        self.assertEqual(trainer.current_scorer_version(self.conn, settings()), VERSION)
        unset = Settings()
        self.assertIsNone(trainer.current_scorer_version(self.conn, unset))   # nothing scored yet
        self.done(1, version="older")
        self.done(1, version="newest")
        self.conn.execute("INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, error) "
                          "VALUES (%s, now(), 'failed', 'boom')", (self.ticket,))
        self.assertEqual(trainer.current_scorer_version(self.conn, unset), "newest")


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainDueTest(TrainerCase):
    def test_threshold_49_vs_50(self):
        s = Settings(decider_model=MODEL)       # defaults: 50 tickets, every 20
        self.done(49)
        outcome = self.train(s)
        self.assertEqual(outcome.status, trainer.BELOW)
        self.assertIn("49", outcome.message)
        self.assertEqual(self.models(), [])
        self.done(1)
        outcome = self.train(s)
        self.assertIn(outcome.status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        [model] = self.models(project_id=self.project)
        self.assertEqual((model["n_rows"], model["n_train"], model["n_holdout"]), (50, 40, 10))

    def test_retrain_every_20_new_tickets(self):
        self.done(20)
        self.assertIn(self.train().status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.done(19)
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.done(1)
        self.assertIn(self.train().status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        self.assertEqual(sorted(m["version"] for m in self.models(project_id=self.project)), [1, 2])

    def test_force_trains_regardless_of_every_but_needs_the_minimum(self):
        self.done(19)
        self.assertEqual(self.train(force=True).status, trainer.BELOW)
        self.assertEqual(self.models(project_id=self.project), [])
        self.done(1)
        self.train()
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.assertIn(self.train(force=True).status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        self.assertEqual(len(self.models(project_id=self.project)), 2)

    def test_promoted_model_is_active_with_both_errors(self):
        self.done(20)
        outcome = self.train()
        self.assertEqual(outcome.status, trainer.PROMOTED)    # the feature tells the levels apart; history can't
        [model] = self.models(project_id=self.project)
        self.assertTrue(model["promoted"] and model["active"])
        self.assertLess(model["error_candidate"], model["error_current"])
        self.assertEqual(model["current_source"], "history or decider guess")
        self.assertEqual((model["n_rows"], model["n_train"], model["n_holdout"]), (20, 10, 10))
        self.assertEqual((model["scorer_version"], model["sklearn_version"]), (VERSION, sklearn.__version__))
        self.assertIsNone(model["error"])
        self.assertEqual(model["meta"]["feature_names"], ["n_named_files"])
        self.assertEqual(len(model["meta"]["edges"]), 5)
        active = queries.active_model(self.conn, "tokens", self.project)
        trained = classifier.load(active["blob"], active["sklearn_version"])
        self.assertIsNotNone(trained)
        guess = classifier.predict(trained, ANSWERS, {"n_named_files": 3}).expected
        self.assertGreater(guess, 500_000)          # refitted on all rows: the top level is learnt
        self.assertIsNone(queries.active_model(self.conn, "tokens", None))
        self.assertIsNone(queries.active_model(self.conn, "review", self.project))

        # The next promotion compares with the active model and replaces it.
        with mock.patch("app.trainer.classifier.evaluate", return_value=(0.1, 0.2, True)):
            self.assertEqual(self.train(force=True).status, trainer.PROMOTED)
        models = {m["version"]: m for m in self.models(project_id=self.project)}
        self.assertEqual(models[2]["current_source"], "classifier v1 (project)")
        self.assertEqual((models[1]["active"], models[2]["active"]), (False, True))
        self.assertTrue(models[1]["promoted"])
        self.assertEqual(queries.active_model(self.conn, "tokens", self.project)["version"], 2)

    def test_not_promoted_is_stored_inactive(self):
        self.done(20)
        self.train()
        with mock.patch("app.trainer.classifier.evaluate", return_value=(0.9, 0.5, False)):
            outcome = self.train(force=True)
        self.assertEqual(outcome.status, trainer.NOT_PROMOTED)
        models = {m["version"]: m for m in self.models(project_id=self.project)}
        self.assertEqual((models[2]["promoted"], models[2]["active"]), (False, False))
        self.assertEqual((models[2]["error_candidate"], models[2]["error_current"]), (0.9, 0.5))
        self.assertTrue(models[1]["active"])
        self.assertEqual(queries.active_model(self.conn, "tokens", self.project)["version"], 1)

    def test_failure_is_stored_and_logged(self):
        self.done(20, tokens=50_000)                  # one label class only
        with self.assertLogs("ticket_tracker.trainer", "WARNING") as logs:
            outcome = self.train()
        self.assertEqual(outcome.status, trainer.ERROR)
        self.assertIn("two label classes", outcome.message)
        self.assertNotIn("50000", " ".join(logs.output))
        [model] = self.models(project_id=self.project)
        self.assertIn("two label classes", model["error"])
        self.assertEqual((model["active"], model["promoted"], model["n_rows"]), (False, False, 20))
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project))
        self.assertEqual(self.train().status, trainer.NOT_DUE)     # no retry until 20 more tickets (or force)

    def test_unexpected_failure_is_stored(self):
        self.done(20)
        with mock.patch("app.trainer.classifier.train", side_effect=RuntimeError("solver exploded")):
            with self.assertLogs("ticket_tracker.trainer", "ERROR"):
                outcome = self.train()
        self.assertEqual(outcome.status, trainer.ERROR)
        [model] = self.models(project_id=self.project)
        self.assertIn("RuntimeError: solver exploded", model["error"])

    def test_model_from_another_sklearn_version_is_retrained(self):
        self.done(20)
        self.train()
        self.conn.execute("UPDATE ticket_models SET sklearn_version = '0.0'")
        outcome = self.train()
        self.assertIn(outcome.status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        self.assertEqual(self.models(project_id=self.project)[0]["current_source"], "history or decider guess")

    def test_pooled_model_spans_two_projects(self):
        other = self.project_named("acme/gadgets")
        self.done(10)
        self.done(10, project=other)
        self.assertEqual(self.train().status, trainer.BELOW)
        self.assertEqual(self.train(project_id=other).status, trainer.BELOW)
        outcome = self.train(project_id=None)
        self.assertEqual(outcome.status, trainer.PROMOTED)
        [model] = self.models(project_id=None)
        self.assertIsNone(model["project_id"])
        self.assertEqual(model["n_rows"], 20)
        self.assertEqual(self.models(project_id=self.project), [])
        self.assertTrue(queries.active_model(self.conn, "tokens", None)["active"])
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project))

    def test_repo_candidate_is_compared_with_the_pooled_model(self):
        self.done(20)
        self.assertEqual(self.train(project_id=None).status, trainer.PROMOTED)
        self.assertIn(self.train().status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        [model] = self.models(project_id=self.project)
        self.assertEqual(model["current_source"], "classifier v1 (pooled)")
        # The pooled scope never compares with a repo model.
        self.assertIn(self.train(project_id=None, force=True).status, (trainer.PROMOTED, trainer.NOT_PROMOTED))
        self.assertEqual(self.models(project_id=None)[0]["current_source"], "classifier v1 (pooled)")

    def test_review_kind_uses_hand_entered_hours(self):
        self.done(15)
        self.done(10, review=False)
        self.assertEqual(self.train(kind="review").status, trainer.BELOW)
        self.done(5)
        outcome = self.train(kind="review")
        self.assertEqual(outcome.status, trainer.PROMOTED)    # the decider always says "<1h"
        [model] = self.models("review", self.project)
        self.assertEqual(model["n_rows"], 20)
        self.assertEqual(model["current_source"], "decider")
        self.assertEqual(self.models("tokens", self.project), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainPassTest(TrainerCase):
    def test_pass_covers_projects_with_finished_tickets_and_pooled(self):
        other = self.project_named("acme/gadgets")
        self.project_named("acme/empty")
        self.done(20)
        self.done(5, project=other)
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        outcomes = trainer.train_pass(pool, settings())
        self.assertEqual(set(outcomes), {(kind, scope) for kind in ("tokens", "review")
                                         for scope in (self.project, other, None)})
        self.assertEqual(outcomes[("tokens", self.project)].status, trainer.PROMOTED)
        self.assertEqual(outcomes[("tokens", other)].status, trainer.BELOW)
        self.assertEqual(outcomes[("tokens", None)].status, trainer.PROMOTED)
        self.assertEqual(len(queries.models_for(self.conn, self.project)), 2)       # tokens and review

    def test_pass_skips_a_scope_being_trained(self):
        self.done(20)
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        with pool.connection() as other, trainer.scope_lock(other, self.project) as got:
            self.assertTrue(got)
            outcomes = trainer.train_pass(pool, settings())
        self.assertEqual(outcomes[("tokens", self.project)].status, trainer.BUSY)
        self.assertEqual(outcomes[("review", self.project)].status, trainer.BUSY)
        self.assertEqual(outcomes[("tokens", None)].status, trainer.PROMOTED)      # other scopes go on
        self.assertEqual(queries.models_for(self.conn, self.project), [])
        # Released: the next pass trains it.
        self.assertIn(trainer.train_pass(pool, settings())[("tokens", self.project)].status,
                      (trainer.PROMOTED, trainer.NOT_PROMOTED))

    def test_scope_lock_is_per_scope_and_released(self):
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        with pool.connection() as a, pool.connection() as b:
            with trainer.scope_lock(a, None) as got:
                self.assertTrue(got)
                with trainer.scope_lock(b, None) as again, trainer.scope_lock(b, self.project) as project:
                    self.assertEqual((again, project), (False, True))
            with trainer.scope_lock(b, None) as got:
                self.assertTrue(got)


class LoopTest(unittest.TestCase):
    def test_loop_waits_before_the_first_pass_and_survives_a_failing_one(self):
        calls, sleeps = [], []

        def failing(pool, s, stop=None):
            calls.append(len(sleeps))
            raise RuntimeError("boom")

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        async def go():
            with mock.patch("app.trainer.train_pass", failing), \
                    mock.patch("app.trainer.asyncio.sleep", fake_sleep), no_job_lock():
                await trainer.run_trainer(None, Settings(train_check_seconds=77))

        with self.assertLogs("ticket_tracker.trainer", "ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(go())
        # Start-up waits first (a short delay, at most the interval), then pass, sleep, pass, sleep.
        self.assertEqual(sleeps, [min(trainer.START_DELAY_SECONDS, 77), 77, 77])
        self.assertEqual(calls, [1, 2])

    def test_cancel_waits_for_the_pass_in_flight(self):
        """Shutdown cancels the loop, then closes the pool: the pass running in its thread is told to stop and
           awaited first, so it never uses a closed pool."""
        import threading
        started, release, seen = threading.Event(), threading.Event(), {}

        def slow(pool, s, stop=None):
            started.set()
            release.wait(5)
            seen["stop"] = stop.is_set()
            seen["finished"] = True
            return {}

        async def go():
            with mock.patch("app.trainer.train_pass", slow), \
                    mock.patch.object(trainer, "START_DELAY_SECONDS", 0), no_job_lock():
                task = asyncio.create_task(trainer.run_trainer(None, Settings(train_check_seconds=77)))
                await asyncio.to_thread(started.wait, 5)
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())            # still waiting for the pass
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(seen, {"stop": True, "finished": True})

        asyncio.run(go())


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LifespanTest(unittest.TestCase):
    def test_trainer_runs_only_with_an_interval(self):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from app.providers import Registry
        from tests import drop_app_log_handler

        for interval, expected in ((3600, True), (0, False)):
            state = {"started": False, "cancelled": False}

            async def fake(pool, s):
                state["started"] = True
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    state["cancelled"] = True
                    raise

            # The env key skips the startup api_keys lookup (init_schema is mocked, so there is no table).
            s = Settings(database_url=TEST_DB, api_keys={"k1": "alice"}, validate_interval=0,
                         train_check_seconds=interval)
            self.addCleanup(drop_app_log_handler)
            with mock.patch("app.main.run_trainer", fake), mock.patch("app.main.init_schema"):
                with TestClient(create_app(s, Registry([]))):
                    pass
            self.assertEqual((state["started"], state["cancelled"]), (expected, expected))


if __name__ == "__main__":
    unittest.main()
