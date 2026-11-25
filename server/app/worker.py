"""Celery app for worker mode (docs/prd/worker-jobs.md): `celery -A app.worker worker` runs the background jobs,
`celery -A app.worker beat` enqueues the periodic ones. The tasks are thin wrappers over `app/jobs.py`, which the
API's in-process loops share, and never raise for an expected failure (the jobs log them; the next tick retries).

Each worker process builds its settings, pool and registry on first use (`_state`); the cache is reset after fork
(`worker_process_init`), so no pool is shared across processes. Nothing touches the database at import, and the module
imports without `CELERY_BROKER_URL` (tests, the API in in-process mode). The worker's main process configures logging
and applies the schema once at start-up (`worker_init`). Task arguments come from the broker, so `retrain` and
`remove_clone` drop (and log) a project id that isn't a positive int (`jobs.valid_project_id`).

Celery's prefork pool doesn't work on Windows: run the worker there with `--pool solo` (or use in-process mode)."""
from __future__ import annotations

import logging
import threading

from celery import Celery, signals
from psycopg_pool import ConnectionPool

from . import jobs, queries, trainer
from .config import Settings
from .db import init_schema, make_pool
from .main import configure_logging
from .providers import Registry, default_registry

log = logging.getLogger("ticket_tracker.worker")

PREFIX = "ticket_tracker"      # task names are `ticket_tracker.<job>`, stable across refactors (beat and queued
                               # messages refer to them)
POOL_OPEN_TIMEOUT = 30         # seconds, as in the API's lifespan
# Publishing fails fast when the broker is unreachable, so "retrain now" answers with an error instead of hanging:
# redis-py waits forever by default on a host that drops packets (no connect or read timeout), and Celery retries a
# failed publish 3 times. A refused connection fails at once either way. socket_timeout stays above kombu's BRPOP
# timeout (1 s), which the worker's consumer connection relies on.
# visibility_timeout: a message with an ETA (a countdown: the score retry, beat's first train run) stays unacked in
# the worker until it runs, and Redis redelivers an unacked message after this long, so it must outlast any
# countdown (12 h; the default, 1 h, is less than a long SCORE_RETRY_SECONDS) or the task would run twice.
TRANSPORT_OPTIONS = {"socket_connect_timeout": 3, "socket_timeout": 10, "visibility_timeout": 12 * 3600}
PUBLISH_RETRY_POLICY = {"max_retries": 1, "interval_start": 0, "interval_step": 0.5, "interval_max": 0.5}


def beat_schedule(settings: Settings) -> dict:
    """The periodic jobs at their intervals (seconds); an interval <= 0 turns a job off, and `score` also needs the
       decider. A tick expires after one interval, so ticks queued while no worker runs don't pile up."""
    jobs_on = {jobs.VALIDATE: settings.validate_interval,
               jobs.SCORE: settings.score_interval if settings.decider_url else 0,
               jobs.TRAIN: settings.train_check_seconds}
    return {name: {"task": f"{PREFIX}.{name}", "schedule": seconds, "options": {"expires": seconds}}
            for name, seconds in jobs_on.items() if seconds > 0}


def make_celery(settings: Settings) -> Celery:
    """The app for `settings`. Tasks are acked on receipt (a killed worker loses the run, and the next tick redoes it,
       so a long pass is never redelivered after Redis' visibility timeout) and fetched one at a time. Results are
       ignored: the outcomes live in Postgres. Messages are JSON only (never pickle), so the broker can't make the
       worker unpickle anything."""
    app = Celery(PREFIX, broker=settings.broker_url, backend=settings.broker_url)
    app.conf.update(
        task_acks_late=False,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        beat_schedule=beat_schedule(settings),
        timezone="UTC",
        broker_connection_retry_on_startup=True,
        broker_transport_options=TRANSPORT_OPTIONS,
        task_publish_retry_policy=PUBLISH_RETRY_POLICY,
    )
    return app


_STATE: tuple[Settings, ConnectionPool, Registry] | None = None
_STATE_LOCK = threading.Lock()


def _state() -> tuple[Settings, ConnectionPool, Registry]:
    """This process's (settings, open pool, registry), built on first use."""
    global _STATE
    with _STATE_LOCK:
        if _STATE is None:
            settings = Settings.from_env()
            if not settings.database_url:
                raise RuntimeError("DATABASE_URL is not set")
            pool = make_pool(settings.database_url)
            pool.open(True, POOL_OPEN_TIMEOUT)
            _STATE = settings, pool, default_registry(settings)
        return _STATE


def _reset_state() -> None:
    global _STATE, _STATE_LOCK
    _STATE, _STATE_LOCK = None, threading.Lock()   # a lock held in the parent at fork time stays held in the child


@signals.worker_process_init.connect
def reset_after_fork(**_) -> None:
    """A forked pool process starts without state: the parent's pool connections must not be shared. The parent's
       pool isn't closed here, since closing it would close the parent's sockets too."""
    _reset_state()


def setup_logging(settings: Settings) -> None:
    """The app's logging as in `create_app`, for the worker and beat. Celery gives the root logger a handler of its
       own; without `propagate = False`, every app line would be printed twice."""
    configure_logging(settings.log_level)
    logging.getLogger(PREFIX).propagate = False


@signals.worker_init.connect
def on_worker_init(**_) -> None:
    """Once, in the worker's main process before the pool starts: logging, and the schema, on a temporary pool of
       its own (closed before forking)."""
    settings = Settings.from_env()
    setup_logging(settings)
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    pool = make_pool(settings.database_url)
    try:
        pool.open(True, POOL_OPEN_TIMEOUT)
        init_schema(pool)
    finally:
        pool.close()


@signals.beat_init.connect
def first_runs(sender, **_) -> None:
    """Beat's first tick comes one interval after it starts (its schedule file is lost with the container), so a
       daily score would wait a day after every deploy. As the in-process loops do, validate and score run at once
       and train after `START_DELAY_SECONDS` (at most its interval). A job already running skips its job lock. Also
       sets up beat's logging (it has no `worker_init`)."""
    settings = Settings.from_env()
    setup_logging(settings)
    for name, entry in beat_schedule(settings).items():
        countdown = min(trainer.START_DELAY_SECONDS, entry["schedule"]) if name == jobs.TRAIN else 0
        try:
            sender.app.send_task(entry["task"], countdown=countdown, expires=countdown + entry["schedule"],
                                 ignore_result=True)
        except Exception:  # beat keeps running; its first tick still comes
            log.exception("could not queue the first %s run", name)


celery = make_celery(Settings.from_env())


@celery.task(name=f"{PREFIX}.validate")
def validate() -> None:
    settings, pool, registry = _state()
    jobs.validate(pool, registry, settings)


@celery.task(name=f"{PREFIX}.score", bind=True)
def score(self) -> None:
    """A pass whose summary says `retry` (the decider isn't ready) runs again after `score_retry` seconds, unless a
       retry is pending already (`queries.claim_retry`), so beat ticks and retries during a long outage don't each
       start a chain of their own."""
    settings, pool, registry = _state()
    summary = jobs.score(pool, registry, settings)
    if summary and summary.get("retry"):
        try:
            with pool.connection() as conn:
                claimed = queries.claim_retry(conn, jobs.SCORE, settings.score_retry)
                conn.commit()
            if claimed:
                self.apply_async(countdown=settings.score_retry)
        except Exception:  # the next beat tick scores anyway
            log.exception("could not queue the score retry")


@celery.task(name=f"{PREFIX}.train")
def train() -> None:
    settings, pool, _ = _state()
    jobs.train(pool, settings)


@celery.task(name=f"{PREFIX}.retrain")
def retrain(project_id: int | None) -> None:
    """`jobs.retrain`, which stores any failure as the outcome. Without a pool (e.g. the database is down) nothing
       can be stored: that is only logged, and the page stops saying "queued" after `queries.RETRAIN_STALE`."""
    if project_id is not None and not jobs.valid_project_id(project_id):
        log.warning("retrain: ignoring the project id %r, not a positive int", project_id)
        return
    try:
        settings, pool, _ = _state()
    except Exception:
        log.exception("retrain of the %s models failed", trainer.scope_name(project_id))
        return
    jobs.retrain(pool, settings, project_id)


@celery.task(name=f"{PREFIX}.remove_clone")
def remove_clone(project_id: int) -> None:
    if not jobs.valid_project_id(project_id):
        log.warning("remove_clone: ignoring the project id %r, not a positive int", project_id)
        return
    settings, _, _ = _state()
    jobs.remove_clone(settings, project_id)
