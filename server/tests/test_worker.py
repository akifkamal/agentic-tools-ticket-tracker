"""Celery app tests (docs/prd/worker-jobs.md, W1, W2, W3, W5, W11): the beat schedule, the tasks run eagerly against
mocked jobs, the score retry (one pending at a time), argument checks, the per-process state and the API's lifespan
in both modes. No Redis is needed."""
import logging
import os
import subprocess
import sys
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import worker
from app.config import Settings
from app.main import create_app
from app.providers import Registry
from tests import drop_app_log_handler
from tests.test_jobs import JobsCase

TEST_DB = os.environ.get("TEST_DATABASE_URL")

SERVER = Path(__file__).resolve().parent.parent


class ScheduleTest(unittest.TestCase):
    def test_entries_at_their_intervals(self):
        schedule = worker.beat_schedule(Settings(validate_interval=60, decider_url="http://decider",
                                                 score_interval=86400, train_check_seconds=3600))
        self.assertEqual({name: (entry["task"], entry["schedule"]) for name, entry in schedule.items()},
                         {"validate": ("ticket_tracker.validate", 60), "score": ("ticket_tracker.score", 86400),
                          "train": ("ticket_tracker.train", 3600)})
        self.assertEqual({name: entry["options"]["expires"] for name, entry in schedule.items()},
                         {"validate": 60, "score": 86400, "train": 3600})

    def test_off_switches(self):
        self.assertEqual(worker.beat_schedule(Settings(validate_interval=0, decider_url="http://decider",
                                                       score_interval=0, train_check_seconds=0)), {})
        self.assertEqual(set(worker.beat_schedule(Settings(decider_url=None))), {"validate", "train"})
        self.assertEqual(set(worker.beat_schedule(Settings(validate_interval=-1, decider_url="http://d",
                                                           train_check_seconds=-5))), {"score"})

    def test_make_celery_config(self):
        app = worker.make_celery(Settings(broker_url="redis://broker:6379/0", train_check_seconds=0))
        conf = app.conf
        self.assertEqual(conf.broker_url, "redis://broker:6379/0")
        self.assertEqual(conf.result_backend, "redis://broker:6379/0")
        self.assertFalse(conf.task_acks_late)
        self.assertEqual(conf.worker_prefetch_multiplier, 1)
        self.assertTrue(conf.task_ignore_result)
        self.assertEqual(conf.timezone, "UTC")
        self.assertTrue(conf.broker_connection_retry_on_startup)
        self.assertEqual(set(conf.beat_schedule), {"validate"})
        self.assertIn("socket_connect_timeout", conf.broker_transport_options)
        # ETA (countdown) messages are redelivered after the visibility timeout: it must outlast any countdown
        self.assertGreaterEqual(conf.broker_transport_options["visibility_timeout"], 12 * 3600)
        self.assertEqual((conf.task_serializer, conf.result_serializer, conf.accept_content),
                         ("json", "json", ["json"]))

    def test_first_runs_at_beat_start(self):
        # beat's first tick is one interval after it starts; the loops ran validate and score at once, train after
        # START_DELAY_SECONDS
        settings = Settings(validate_interval=60, decider_url="http://decider", score_interval=86400,
                            train_check_seconds=30)
        app = mock.Mock()
        with mock.patch.object(worker.Settings, "from_env", return_value=settings), \
                mock.patch.object(worker, "setup_logging"):
            worker.first_runs(sender=mock.Mock(app=app))
        calls = {c.args[0]: c.kwargs for c in app.send_task.call_args_list}
        once = {"ignore_result": True}
        self.assertEqual(calls, {"ticket_tracker.validate": {"countdown": 0, "expires": 60, **once},
                                 "ticket_tracker.score": {"countdown": 0, "expires": 86400, **once},
                                 "ticket_tracker.train": {"countdown": 30, "expires": 60, **once}})

    def test_beat_logs_each_line_once(self):
        # Beat's root logger has Celery's handler too: like the worker, the app's logger doesn't propagate to it
        app_log = logging.getLogger("ticket_tracker")
        self.addCleanup(setattr, app_log, "propagate", app_log.propagate)
        self.addCleanup(drop_app_log_handler)
        with mock.patch.object(worker.Settings, "from_env", return_value=Settings(log_level="DEBUG")):
            worker.first_runs(sender=mock.Mock())
        self.assertFalse(app_log.propagate)
        self.assertEqual(app_log.level, logging.DEBUG)

    def test_first_runs_skip_jobs_that_are_off_and_survive_a_broker_error(self):
        app = mock.Mock()
        app.send_task.side_effect = OSError("broker down")
        with mock.patch.object(worker.Settings, "from_env", return_value=Settings(decider_url=None)), \
                mock.patch.object(worker, "setup_logging"), self.assertLogs("ticket_tracker.worker", "ERROR"):
            worker.first_runs(sender=mock.Mock(app=app))
        self.assertEqual({c.args[0] for c in app.send_task.call_args_list},
                         {"ticket_tracker.validate", "ticket_tracker.train"})

    def test_task_names(self):
        self.assertTrue({"ticket_tracker.validate", "ticket_tracker.score", "ticket_tracker.train",
                         "ticket_tracker.retrain", "ticket_tracker.remove_clone"} <= set(worker.celery.tasks))


class TasksTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(score_retry=123)
        self.pool, self.registry = mock.MagicMock(name="pool"), mock.Mock(name="registry")
        patcher = mock.patch.object(worker, "_state", return_value=(self.settings, self.pool, self.registry))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_validate(self):
        with mock.patch("app.jobs.validate", return_value=True) as job:
            worker.validate.apply().get()
        job.assert_called_once_with(self.pool, self.registry, self.settings)

    def test_train(self):
        with mock.patch("app.jobs.train", return_value={}) as job:
            worker.train.apply().get()
        job.assert_called_once_with(self.pool, self.settings)

    def test_retrain(self):
        with mock.patch("app.jobs.retrain", return_value={}) as job:
            worker.retrain.apply(args=(7,)).get()
            worker.retrain.apply(args=(None,)).get()
        self.assertEqual(job.call_args_list, [mock.call(self.pool, self.settings, 7),
                                              mock.call(self.pool, self.settings, None)])

    def test_remove_clone(self):
        with mock.patch("app.jobs.remove_clone") as job:
            worker.remove_clone.apply(args=(3,)).get()
        job.assert_called_once_with(self.settings, 3)

    def test_score_without_retry(self):
        with mock.patch("app.jobs.score", return_value={"scored": 2, "retry": False}) as job, \
                mock.patch.object(worker.score, "apply_async") as again:
            worker.score.apply().get()
        job.assert_called_once_with(self.pool, self.registry, self.settings)
        again.assert_not_called()

    def test_score_skipped(self):
        with mock.patch("app.jobs.score", return_value=None), \
                mock.patch.object(worker.score, "apply_async") as again:
            worker.score.apply().get()
        again.assert_not_called()

    def test_score_retry_enqueues_with_countdown(self):
        with mock.patch("app.jobs.score", return_value={"scored": 0, "retry": True}), \
                mock.patch("app.queries.claim_retry", return_value=True) as claim, \
                mock.patch.object(worker.score, "apply_async") as again:
            worker.score.apply().get()
        again.assert_called_once_with(countdown=123)
        self.assertEqual(claim.call_args.args[1:], ("score", 123))

    def test_score_retry_already_pending(self):
        with mock.patch("app.jobs.score", return_value={"scored": 0, "retry": True}), \
                mock.patch("app.queries.claim_retry", return_value=False), \
                mock.patch.object(worker.score, "apply_async") as again:
            worker.score.apply().get()
        again.assert_not_called()

    def test_score_retry_failure_is_logged(self):
        with mock.patch("app.jobs.score", return_value={"scored": 0, "retry": True}), \
                mock.patch("app.queries.claim_retry", return_value=True), \
                mock.patch.object(worker.score, "apply_async", side_effect=OSError("broker down")), \
                self.assertLogs("ticket_tracker.worker", "ERROR"):
            worker.score.apply().get()

    def test_bad_arguments_are_refused(self):
        # Task arguments come from the broker: anything but a positive int (or None: pooled) is logged and dropped
        with mock.patch("app.jobs.retrain") as retrain, mock.patch("app.jobs.remove_clone") as remove_clone:
            for bad in (True, 0, -2, "7", "/", 1.5, [1]):
                with self.subTest(bad=bad), self.assertLogs("ticket_tracker.worker", "WARNING"):
                    worker.retrain.apply(args=(bad,)).get()
                    worker.remove_clone.apply(args=(bad,)).get()
            with self.assertLogs("ticket_tracker.worker", "WARNING"):
                worker.remove_clone.apply(args=(None,)).get()
        retrain.assert_not_called()
        remove_clone.assert_not_called()

    def test_retrain_without_state_is_logged(self):
        # The pool can't be built (e.g. the database is down): nothing can be stored, the task only logs
        with mock.patch.object(worker, "_state", side_effect=OSError("db gone")), \
                mock.patch("app.jobs.retrain") as job, self.assertLogs("ticket_tracker.worker", "ERROR") as logs:
            worker.retrain.apply(args=(5,)).get()
        job.assert_not_called()
        self.assertIn("retrain of the", logs.output[0])


class StateTest(unittest.TestCase):
    def setUp(self):
        worker._reset_state()
        self.addCleanup(worker._reset_state)

    def test_state_is_built_once_and_reset_after_fork(self):
        settings = Settings(database_url="postgresql://x/y")
        pools = [mock.Mock(name="pool1"), mock.Mock(name="pool2")]
        with mock.patch.object(worker.Settings, "from_env", return_value=settings), \
                mock.patch.object(worker, "make_pool", side_effect=pools) as make_pool, \
                mock.patch.object(worker, "default_registry", return_value="registry"):
            first = worker._state()
            self.assertIs(worker._state(), first)
            self.assertEqual(first, (settings, pools[0], "registry"))
            pools[0].open.assert_called_once_with(True, 30)
            worker.reset_after_fork()  # the worker_process_init handler
            self.assertEqual(worker._state()[1], pools[1])
        self.assertEqual(make_pool.call_count, 2)

    def test_handler_is_connected_to_worker_process_init(self):
        from celery import signals

        def live(signal):  # receivers are stored as weak references unless connected with weak=False
            return [ref() if isinstance(ref, weakref.ReferenceType) else ref for _, ref in signal.receivers]
        self.assertIn(worker.reset_after_fork, live(signals.worker_process_init))
        self.assertIn(worker.on_worker_init, live(signals.worker_init))
        self.assertIn(worker.first_runs, live(signals.beat_init))

    def test_worker_start_runs_logging_and_schema_on_a_temporary_pool(self):
        settings = Settings(database_url="postgresql://x/y", log_level="DEBUG")
        pool = mock.Mock(name="pool")
        app_log = logging.getLogger("ticket_tracker")
        self.addCleanup(setattr, app_log, "propagate", app_log.propagate)
        self.addCleanup(app_log.setLevel, app_log.level)
        with mock.patch.object(worker.Settings, "from_env", return_value=settings), \
                mock.patch.object(worker, "make_pool", return_value=pool), \
                mock.patch.object(worker, "configure_logging") as logging_setup, \
                mock.patch.object(worker, "init_schema") as init_schema:
            worker.on_worker_init()
        logging_setup.assert_called_once_with("DEBUG")
        pool.open.assert_called_once_with(True, 30)
        init_schema.assert_called_once_with(pool)
        pool.close.assert_called_once()
        self.assertIsNone(worker._STATE)
        self.assertFalse(app_log.propagate)

    def test_import_with_only_the_broker_url(self):
        # Beat gets no secrets (compose): importing app.worker, and so app.main's create_app(), needs no DATABASE_URL.
        # Set empty rather than removed: Settings.from_env() loads server/.env, which never overrides a set variable.
        env = {**os.environ, "DATABASE_URL": "", "GITHUB_TOKEN": "", "SECRET_KEY": "", "API_KEYS": "",
               "CELERY_BROKER_URL": "redis://127.0.0.1:1/0"}
        out = subprocess.run([sys.executable, "-c", "import app.worker as w; print(w.celery.conf.broker_url)"],
                             cwd=SERVER, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("redis://127.0.0.1:1/0", out.stdout)

    def test_import_without_broker_url(self):
        env = {**os.environ, "CELERY_BROKER_URL": "", "DATABASE_URL": ""}  # empty, so server/.env can't fill them
        out = subprocess.run([sys.executable, "-c", "import app.worker as w; print(sorted(w.celery.tasks))"],
                             cwd=SERVER, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ticket_tracker.score", out.stdout)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ScoreRetryTest(JobsCase):
    """At most one score retry is pending (`job_state`), however many runs ask for one."""
    def run_score(self):
        settings = Settings(score_retry=300)
        with mock.patch.object(worker, "_state", return_value=(settings, self.pool, Registry([]))), \
                mock.patch("app.jobs.score", return_value={"scored": 0, "retry": True}), \
                mock.patch.object(worker.score, "apply_async") as again:
            worker.score.apply().get()
        return again.call_count

    def test_one_pending_retry(self):
        self.assertEqual(self.run_score(), 1)
        self.assertEqual(self.run_score(), 0)        # a beat tick while the retry is pending queues none
        self.conn.execute("UPDATE job_state SET retry_at = now() - interval '1 second' WHERE name = 'score'")
        self.assertEqual(self.run_score(), 1)        # the retry ran (its time passed): the next one can be queued
        self.assertEqual(self.run_score(), 0)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ApiLifespanTest(unittest.TestCase):
    def test_worker_mode_starts_no_loop(self):
        # W1: with a broker the worker runs the jobs, so the API starts none of its loops; without one it does.
        for broker_url, expected in (("redis://broker:6379/0", set()), (None, {"validator", "scorer", "trainer"})):
            started = set()

            def fake(name):
                async def loop(*args):
                    started.add(name)
                return loop

            # An env key skips the startup key check, which needs the (here uncreated) api_keys table.
            settings = Settings(database_url=TEST_DB, api_keys={"k1": "alice"}, broker_url=broker_url,
                                validate_interval=60,
                                decider_url="http://decider", score_interval=60, train_check_seconds=60)
            self.addCleanup(drop_app_log_handler)
            with mock.patch("app.main.run_validator", fake("validator")), \
                    mock.patch("app.main.run_scorer", fake("scorer")), \
                    mock.patch("app.main.run_trainer", fake("trainer")), mock.patch("app.main.init_schema"):
                with TestClient(create_app(settings, Registry([]))):
                    pass
            self.assertEqual(started, expected)

    def in_process_app(self):
        self.addCleanup(drop_app_log_handler)
        return create_app(Settings(database_url=TEST_DB, api_keys={"k1": "alice"}, validate_interval=0,
                                   train_check_seconds=0), Registry([]))  # the key: no api_keys lookup at startup

    def test_shutdown_waits_for_in_process_jobs(self):
        # The pool is closed only after a running job finished, so the job doesn't fail half-way
        seen = []

        def job(pool, settings, project_id):
            time.sleep(0.5)
            seen.append((project_id, pool.closed))

        with mock.patch("app.jobs.retrain", job), mock.patch("app.main.init_schema"):
            app = self.in_process_app()
            with TestClient(app):
                app.state.dispatch("retrain", 5)
                self.assertEqual(len(app.state.job_threads), 1)
        self.assertEqual(seen, [(5, False)])
        self.assertEqual(app.state.job_threads, set())

    def test_shutdown_gives_up_on_a_stuck_job(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def job(pool, settings, project_id):
            release.wait(30)

        with mock.patch("app.jobs.retrain", job), mock.patch("app.main.init_schema"), \
                mock.patch("app.main.JOB_JOIN_SECONDS", 0.2):
            app = self.in_process_app()
            began = time.monotonic()
            with self.assertLogs("ticket_tracker", "WARNING") as logs, TestClient(app):
                app.state.dispatch("retrain", 5)
        self.assertLess(time.monotonic() - began, 10)
        self.assertTrue(any("still running" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
