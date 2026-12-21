"""Shared background job tests (docs/prd/worker-jobs.md): the job locks, one pass of each periodic job, "retrain now"
and clone removal. The DB tests need a Postgres at TEST_DATABASE_URL; each works in its own schema, dropped
afterwards."""
import asyncio
import os
import threading
import time
import unittest
from unittest import mock

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import jobs, queries, repos, trainer
from app.config import Settings
from app.db import make_pool
from app.providers import Registry
from tests.test_queries import DbCase

TEST_DB = os.environ.get("TEST_DATABASE_URL")
PASS_LOCK = jobs.pass_lock   # the real one, for SlowLock while it is patched


class JobsCase(DbCase):
    def setUp(self):
        super().setUp()
        self.url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        self.pool = make_pool(self.url)
        self.pool.open(True, 30)
        self.addCleanup(self.pool.close)

    def second_conn(self):
        conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)
        self.addCleanup(conn.close)
        return conn

    def run_job(self, name):
        """One run of a periodic job with its passes mocked; returns (result, the pass mocks)."""
        passes = {"validate_due": mock.AsyncMock(return_value=0),
                  "collect_pr_signals": mock.AsyncMock(return_value=0),
                  "score_due": mock.AsyncMock(return_value={"scored": 1, "retry": False}),
                  "train_pass": mock.Mock(return_value={})}
        with mock.patch("app.validator.validate_due", passes["validate_due"]), \
                mock.patch("app.validator.collect_pr_signals", passes["collect_pr_signals"]), \
                mock.patch("app.scorer.score_due", passes["score_due"]), \
                mock.patch("app.trainer.train_pass", passes["train_pass"]):
            s = Settings(decider_url="http://decider", secret_key="sk")
            if name == jobs.VALIDATE:
                return jobs.validate(self.pool, Registry([]), s), passes
            if name == jobs.SCORE:
                return jobs.score(self.pool, Registry([]), s), passes
            return jobs.train(self.pool, s), passes


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class JobLockTest(JobsCase):
    def test_lock_is_per_job_and_released(self):
        a, b = self.second_conn(), self.second_conn()
        with jobs.job_lock(a, jobs.SCORE) as got:
            self.assertTrue(got)
            with jobs.job_lock(b, jobs.SCORE) as again, jobs.job_lock(b, jobs.TRAIN) as train:
                self.assertEqual((again, train), (False, True))
        with jobs.job_lock(b, jobs.SCORE) as got:
            self.assertTrue(got)

    def test_job_lock_is_not_a_training_scope_lock(self):
        with jobs.job_lock(self.second_conn(), jobs.TRAIN) as got, trainer.scope_lock(self.second_conn(), None) as scope:
            self.assertEqual((got, scope), (True, True))

    def test_periodic_job_skips_while_its_lock_is_held_elsewhere(self):
        mocked = {jobs.VALIDATE: ("validate_due", "collect_pr_signals"), jobs.SCORE: ("score_due",),
                  jobs.TRAIN: ("train_pass",)}
        for name, names in mocked.items():
            with self.subTest(name), jobs.job_lock(self.second_conn(), name) as got:
                self.assertTrue(got)
                with self.assertLogs("ticket_tracker.jobs", "INFO") as logs:
                    result, passes = self.run_job(name)
                self.assertIsNone(result)
                self.assertIn(f"{name}: skipped, already running", logs.output[0])
                for n in names:
                    passes[n].assert_not_called()
            result, passes = self.run_job(name)         # released: the next run does the pass
            self.assertIsNotNone(result)
            for n in names:
                passes[n].assert_called_once()

    def test_the_lock_connection_goes_back_to_the_pool_unlocked(self):
        for name in (jobs.VALIDATE, jobs.SCORE, jobs.TRAIN):
            self.run_job(name)
        with self.pool.connection() as conn:
            held = conn.execute("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND classid = %s",
                                (jobs.JOB_LOCK,)).fetchone()["n"]
        self.assertEqual(held, 0)


class SlowLock:
    """`jobs.pass_lock` whose entry and exit each take `delay` seconds; `exited` is set once the real exit ran."""
    def __init__(self, pool, name, delay=0.3):
        self.lock, self.delay, self.exited = PASS_LOCK(pool, name), delay, threading.Event()

    def __enter__(self):
        time.sleep(self.delay)
        return self.lock.__enter__()

    def __exit__(self, *exc):
        time.sleep(self.delay)
        self.lock.__exit__(*exc)
        self.exited.set()


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class AsyncPassLockCancelTest(JobsCase):
    """A pass cancelled twice (the loop's task cancelled again while the lock is being entered or left) still leaves
       no job lock and no checked-out connection behind, and the cancel ends only once the lock was left."""
    def cancel_twice(self, while_entering: bool) -> SlowLock:
        locks = []

        def slow(pool, name):
            locks.append(SlowLock(pool, name))
            return locks[-1]

        async def body(inside: asyncio.Event):
            async with jobs._pass_lock_async(self.pool, jobs.SCORE) as got:
                self.assertTrue(got)
                inside.set()
                await asyncio.sleep(30)

        async def run():
            inside = asyncio.Event()
            task = asyncio.create_task(body(inside))
            if while_entering:
                await asyncio.sleep(0.1)               # entering takes 0.3 s
            else:
                await asyncio.wait_for(inside.wait(), 10)
            task.cancel()
            await asyncio.sleep(0.1)                   # still entering, or leaving (0.3 s)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(locks[0].exited.is_set(), "the cancel ended before the lock was left")

        with mock.patch("app.jobs.pass_lock", slow):
            asyncio.run(run())
        time.sleep(0.5)                                # a leaked entry would finish meanwhile
        return locks[0]

    def assert_nothing_held(self):
        held = self.second_conn().execute(
            "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND classid = %s",
            (jobs.JOB_LOCK,)).fetchone()["n"]
        self.assertEqual(held, 0)
        stats = self.pool.get_stats()
        self.assertEqual(stats["pool_size"] - stats.get("pool_available", 0), 0, stats)

    def test_cancel_while_entering(self):
        self.cancel_twice(while_entering=True)
        self.assert_nothing_held()

    def test_cancel_inside_the_body(self):
        self.cancel_twice(while_entering=False)
        self.assert_nothing_held()


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class PeriodicJobsTest(JobsCase):
    def test_validate_runs_both_passes_even_if_the_first_fails(self):
        with mock.patch("app.validator.validate_due", mock.AsyncMock(side_effect=RuntimeError("boom"))), \
                mock.patch("app.validator.collect_pr_signals", mock.AsyncMock(return_value=0)) as prs, \
                self.assertLogs("ticket_tracker.validator", "ERROR") as logs:
            self.assertTrue(jobs.validate(self.pool, Registry([]), Settings(secret_key="sk")))
        self.assertIn("ticket validation pass failed", logs.output[0])
        prs.assert_awaited_once()
        self.assertEqual(prs.await_args.args[3], "sk")

    def test_validate_logs_a_failing_pr_signals_pass(self):
        with mock.patch("app.validator.validate_due", mock.AsyncMock(return_value=0)) as due, \
                mock.patch("app.validator.collect_pr_signals", mock.AsyncMock(side_effect=RuntimeError("boom"))), \
                self.assertLogs("ticket_tracker.validator", "ERROR") as logs:
            jobs.validate(self.pool, Registry([]), Settings())
        due.assert_awaited_once()
        self.assertIn("PR signals pass failed", logs.output[0])

    def test_score_returns_the_summary(self):
        summary, passes = self.run_job(jobs.SCORE)
        self.assertEqual(summary, {"scored": 1, "retry": False})
        decider = passes["score_due"].await_args.args[2]
        self.assertEqual(decider.url, "http://decider")

    def test_score_failure_is_logged(self):
        with mock.patch("app.scorer.score_due", mock.AsyncMock(side_effect=RuntimeError("boom"))), \
                self.assertLogs("ticket_tracker.scorer", "ERROR") as logs:
            self.assertIsNone(jobs.score(self.pool, Registry([]), Settings(decider_url="http://decider")))
        self.assertIn("issue scoring pass failed", logs.output[0])

    def test_train_logs_the_counts(self):
        outcomes = {("tokens", None): trainer.Outcome(trainer.BELOW, "0 of 50"),
                    ("review", None): trainer.Outcome(trainer.BELOW, "0 of 50")}
        with mock.patch("app.trainer.train_pass", return_value=outcomes) as train_pass, \
                self.assertLogs("ticket_tracker.trainer", "INFO") as logs:
            self.assertEqual(jobs.train(self.pool, Settings()), outcomes)
        self.assertIn("training check: {'below threshold': 2}", logs.output[0])
        self.assertIsNone(train_pass.call_args.args[2])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class RetrainTest(JobsCase):
    def test_retrain_stores_the_outcome_lines(self):
        def fake(conn, settings, kind, project_id, agent_model=None, force=False):
            self.assertTrue(force)
            return trainer.Outcome(trainer.ERROR if kind == "review" else trainer.TRAINED, f"{kind} done", 3)

        with mock.patch("app.trainer.train_due", fake), self.scopes("gpt-5", "o3"):
            outcomes = jobs.retrain(self.pool, Settings(), self.project)
        self.assertEqual(set(outcomes), {(kind, self.project, m) for kind in ("tokens", "review")
                                         for m in ("gpt-5", "o3")})
        outcome = queries.retrain_outcome(self.conn, self.project)
        p = f"project {self.project}"
        self.assertEqual((outcome["message"], outcome["error"]),
                         (f"{p} · gpt-5 tokens model: tokens done. {p} · o3 tokens model: tokens done.",
                          f"{p} · gpt-5 review model: review done. {p} · o3 review model: review done."))
        self.assertIsNone(queries.retrain_outcome(self.conn, None))

    def scopes(self, *models):
        return mock.patch("app.queries.model_scopes_with_finished",
                          return_value=[(self.project, m) for m in models])

    def test_retrain_below_threshold(self):
        jobs.retrain(self.pool, Settings(), None)
        outcome = queries.retrain_outcome(self.conn, None)
        self.assertIn("tokens model: 0 of 50 finished tickets", outcome["message"])
        self.assertIsNone(outcome["error"])
        self.assertIsNotNone(outcome["at"])

    def test_a_project_without_scopes_says_so(self):
        jobs.retrain(self.pool, Settings(), self.project)
        outcome = queries.retrain_outcome(self.conn, self.project)
        self.assertIn(f"project {self.project} tokens model: 0 of 50 finished tickets", outcome["message"])
        self.assertIn("agent model", outcome["message"])
        self.assertIsNone(outcome["error"])

    def test_busy_scope_stores_the_already_running_error(self):
        with trainer.scope_lock(self.second_conn(), self.project, "gpt-5") as got, self.scopes("gpt-5"), \
                mock.patch("app.trainer.train_due") as train_due:
            self.assertTrue(got)
            self.assertIsNone(jobs.retrain(self.pool, Settings(), self.project))
        train_due.assert_not_called()
        outcome = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((outcome["message"], outcome["error"]), (None, jobs.BUSY_TEXT))

    def test_unexpected_failure_stores_an_error_outcome(self):
        # In both modes, so the settings page doesn't say "queued" after a crash
        with mock.patch("app.trainer.train_scope", side_effect=RuntimeError("boom")), \
                self.assertLogs("ticket_tracker.jobs", "ERROR") as logs:
            self.assertIsNone(jobs.retrain(self.pool, Settings(), self.project))
        self.assertIn("retrain of the", logs.output[0])
        outcome = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((outcome["message"], outcome["error"]), (None, "RuntimeError: boom"))
        self.assertIsNotNone(outcome["at"])

    def test_the_error_is_capped(self):
        with mock.patch("app.trainer.train_scope", side_effect=ValueError("x" * 5000)), \
                self.assertLogs("ticket_tracker.jobs", "ERROR"):
            jobs.retrain(self.pool, Settings(), None)
        error = queries.retrain_outcome(self.conn, None)["error"]
        self.assertTrue(error.startswith("ValueError: xxx"))
        self.assertEqual(len(error), trainer.ERROR_CHARS)


class RetrainWithoutDatabaseTest(unittest.TestCase):
    def test_storing_the_error_outcome_failing_is_only_logged(self):
        pool = mock.MagicMock(name="pool")
        pool.connection.side_effect = OSError("db gone")
        with self.assertLogs("ticket_tracker.jobs", "ERROR") as logs:
            self.assertIsNone(jobs.retrain(pool, Settings(), 5))
        self.assertEqual(len(logs.records), 2)
        self.assertIn("storing the retrain outcome", logs.output[1])


class RemoveCloneTest(unittest.TestCase):
    def test_an_os_error_is_logged_not_raised(self):
        with mock.patch("app.jobs.repos.remove", side_effect=OSError("in use")) as remove, \
                self.assertLogs("ticket_tracker.jobs", "ERROR") as logs:
            jobs.remove_clone(Settings(score_data_dir="/data"), 7)
        remove.assert_called_once_with(7, "/data")
        self.assertIn("could not delete the clone of project 7", logs.output[0])

    def test_removes_the_clone(self):
        with mock.patch("app.jobs.repos.remove") as remove:
            jobs.remove_clone(Settings(score_data_dir="/data"), 7)
        remove.assert_called_once_with(7, "/data")

    def test_refuses_an_id_that_is_not_a_positive_int(self):
        # Defence in depth: Path(data_dir) / "/" would be the filesystem root
        for bad in (True, 0, -1, "/", "7", None, 7.0):
            with self.subTest(bad=bad), mock.patch("app.jobs.repos.remove") as remove, \
                    self.assertLogs("ticket_tracker.jobs", "WARNING"):
                jobs.remove_clone(Settings(score_data_dir="/data"), bad)
            remove.assert_not_called()

    def test_repos_remove_refuses_it_too(self):
        for bad in (False, 0, "/", "..", None):
            with self.subTest(bad=bad), mock.patch("app.repos.remove_tree") as remove_tree, \
                    self.assertRaises(ValueError):
                repos.remove(bad, "/data")
            remove_tree.assert_not_called()

    def test_valid_project_id(self):
        self.assertEqual([jobs.valid_project_id(v) for v in (1, 2**31 - 1, 0, -3, True, "1", 1.0, None)],
                         [True, True, False, False, False, False, False, False])


if __name__ == "__main__":
    unittest.main()
