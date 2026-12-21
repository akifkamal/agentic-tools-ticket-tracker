"""Background jobs (docs/prd/worker-jobs.md): one pass of each periodic job (validate, score, train), "retrain now"
for one scope, and the removal of a project's clone. Shared by both modes, so they run the same code: the Celery
worker calls the blocking entry points (`validate`, `score`, `train`, `retrain`, `remove_clone`), and the API's
in-process loops (`run_validator`, `run_scorer`, `run_trainer`) await the async passes.

A periodic job runs under a session-level advisory lock named after it (`job_lock`), held on a pooled connection of
its own for the length of the pass, so two runs never overlap, across workers and in both modes. A run that finds it
taken logs "skipped, already running" and returns None. A failing pass is logged with the loops' messages, on the
loops' loggers, and never raised: the next run retries."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import zlib
from typing import AsyncIterator, Iterator

import httpx
import psycopg
from psycopg_pool import ConnectionPool

from . import queries, repos, scorer, trainer, validator
from .config import Settings
from .db import advisory_lock
from .decider import Decider
from .providers import Registry

log = logging.getLogger("ticket_tracker.jobs")

JOB_LOCK = 0x7454_4a62     # first key of the per-job advisory lock (the second: the job name's crc32)
VALIDATE, SCORE, TRAIN = "validate", "score", "train"
BUSY_TEXT = "Training of these models was already running; reload later to see them."


@contextlib.contextmanager
def job_lock(conn: psycopg.Connection, name: str) -> Iterator[bool]:
    """Try to take the lock of job `name` on `conn` (`db.advisory_lock`: session level, never waits). Yields whether
       it was taken; released on exit."""
    crc = zlib.crc32(name.encode())
    key = (JOB_LOCK, crc - (1 << 32) if crc >= 1 << 31 else crc)   # Postgres takes a signed int4
    with advisory_lock(conn, key, f"the {name} job lock") as got:
        yield got


@contextlib.contextmanager
def pass_lock(pool: ConnectionPool, name: str) -> Iterator[bool]:
    """`job_lock` on a pooled connection held for the block (the pass uses connections of its own). Committed at
       once, so the connection isn't idle in a transaction for the length of the pass."""
    with pool.connection() as conn, job_lock(conn, name) as got:
        conn.commit()
        if not got:
            log.info("%s: skipped, already running", name)
        yield got


async def _settle(fn, *args) -> tuple[object, bool]:
    """`fn(*args)` in a thread, awaited to the end even when the task is cancelled meanwhile (any number of times).
       Returns (its result, whether a cancel came), so the caller re-raises it once the thread is done. Its exception
       is raised, as a CancelledError when a cancel came, so that cancel isn't lost."""
    running = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    cancelled = False
    while not running.done():
        try:
            await asyncio.shield(running)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break           # raised below
    try:
        return running.result(), cancelled
    except Exception as exc:
        if cancelled:
            raise asyncio.CancelledError from exc
        raise


@contextlib.asynccontextmanager
async def _pass_lock_async(pool: ConnectionPool, name: str) -> AsyncIterator[bool]:
    """`pass_lock` from the event loop, entered and left in a thread. A cancel (even a second one) never interrupts
       either half: the lock is left before the cancel goes on, so no pooled connection keeps it, and the pool
       isn't closed under a thread still using it."""
    lock = pass_lock(pool, name)
    got, cancelled = await _settle(lock.__enter__)
    if cancelled:
        await _settle(lock.__exit__, None, None, None)
        raise asyncio.CancelledError
    try:
        yield got
    except BaseException:
        await _settle(lock.__exit__, None, None, None)   # a cancel meanwhile is dropped: this one goes on
        raise
    if (await _settle(lock.__exit__, None, None, None))[1]:
        raise asyncio.CancelledError


async def validate_pass(pool: ConnectionPool, registry: Registry, http: httpx.AsyncClient,
                        secret_key: str | None = None) -> bool | None:
    """One `validate_due` and one `collect_pr_signals` under the `validate` job lock, each logged when it fails (so
       one failing doesn't skip the other). True when they ran, None when skipped or the lock failed."""
    try:
        async with _pass_lock_async(pool, VALIDATE) as got:
            if not got:
                return None
            try:
                await validator.validate_due(pool, registry, http, secret_key=secret_key)
            except Exception:
                validator.log.exception("ticket validation pass failed")
            try:
                await validator.collect_pr_signals(pool, registry, http, secret_key)
            except Exception:
                validator.log.exception("PR signals pass failed")
            return True
    except Exception:  # the lock's connection, e.g. the database went away; the next run retries
        validator.log.exception("ticket validation pass failed")
        return None


async def score_pass(pool: ConnectionPool, registry: Registry, settings: Settings, decider: Decider,
                     http: httpx.AsyncClient) -> dict | None:
    """One `score_due` under the `score` job lock, then `trainer.record` (predictions of the predictable scores; a
       failure there is logged on the scorer's logger and doesn't fail the pass). Returns the summary (`retry`: the
       decider isn't ready), or None when skipped or failed (logged)."""
    try:
        async with _pass_lock_async(pool, SCORE) as got:
            if not got:
                return None
            summary = await scorer.score_due(pool, registry, decider, settings, http)
            # Its scores are committed: record their predictions (in a transaction of its own, never raises).
            await asyncio.to_thread(trainer.record, pool, settings, scorer.log)
    except Exception:
        scorer.log.exception("issue scoring pass failed")
        return None
    scorer.log.info("scoring pass: %s", summary)
    return summary


def validate(pool: ConnectionPool, registry: Registry, settings: Settings) -> bool | None:
    """`validate_pass` with a client of its own, for a caller without an event loop (the worker)."""
    async def run():
        async with validator.http_client() as http:
            return await validate_pass(pool, registry, http, settings.secret_key)
    return asyncio.run(run())


def score(pool: ConnectionPool, registry: Registry, settings: Settings) -> dict | None:
    """`score_pass` with clients of its own, for a caller without an event loop (the worker)."""
    async def run():
        async with scorer.clients(settings) as (http, decider):
            return await score_pass(pool, registry, settings, decider, http)
    return asyncio.run(run())


def train(pool: ConnectionPool, settings: Settings,
          stop: threading.Event | None = None) -> dict[trainer.ScopeKey, trainer.Outcome] | None:
    """One `train_pass` under the `train` job lock, its outcome counts logged. Returns the outcomes, or None when
       skipped or failed (logged). Blocking; `stop` as in `train_pass`."""
    try:
        with pass_lock(pool, TRAIN) as got:
            if not got:
                return None
            outcomes = trainer.train_pass(pool, settings, stop)
    except Exception:
        trainer.log.exception("training check failed")
        return None
    counts: dict[str, int] = {}
    for outcome in outcomes.values():
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    trainer.log.info("training check: %s", counts)
    return outcomes


def retrain(pool: ConnectionPool, settings: Settings,
            project_id: int | None) -> dict[trainer.ScopeKey, trainer.Outcome] | None:
    """"Retrain now" for a project's repo × model scopes (None = the pooled scope): both kinds, forced (the minimum
       still applies), each under its scope's training lock (`trainer.train_scope`). Stores the outcome lines
       (`trainer.outcome_line`; failed and busy scopes as the error) for the settings page, or `BUSY_TEXT` as the
       error when every scope is being trained elsewhere, and returns the outcomes (None: busy or failed). Never
       raises: an unexpected failure is logged and stored as the outcome's error, in both modes, so the page doesn't
       say "queued" after it (when the database itself fails, that is only logged)."""
    try:
        with pool.connection() as conn:
            outcomes = trainer.train_scope(conn, settings, project_id, force=True)
            if outcomes is None:
                queries.save_retrain_outcome(conn, project_id, None, BUSY_TEXT)
            else:
                lines, failed = [], []
                for key, outcome in outcomes.items():
                    (failed if outcome.status in (trainer.ERROR, trainer.BUSY) else lines).append(
                        trainer.outcome_line(key, outcome))
                queries.save_retrain_outcome(conn, project_id, " ".join(lines) or None, " ".join(failed) or None)
            conn.commit()
            return outcomes
    except Exception as exc:
        log.exception("retrain of the %s models failed", trainer.scope_name(project_id))
        try:
            with pool.connection() as conn:
                queries.save_retrain_outcome(conn, project_id, None,
                                             f"{type(exc).__name__}: {exc}"[:trainer.ERROR_CHARS])
                conn.commit()
        except Exception:
            log.exception("storing the retrain outcome of the %s models failed", trainer.scope_name(project_id))
        return None


def valid_project_id(value: object) -> bool:
    """A project id from outside (a task argument): an int (not a bool) >= 1."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def remove_clone(settings: Settings, project_id: int) -> None:
    """Delete a project's clone and retriever cache (estimates disabled). A failure is logged; the scorer's sweep
       retries it at the end of its next pass. An id that isn't a positive int is refused (logged), since it names
       the directory under the data dir."""
    if not valid_project_id(project_id):
        log.warning("not deleting a clone for project id %r: not a positive int", project_id)
        return
    try:
        repos.remove(project_id, settings.score_data_dir)
    except OSError:
        log.exception("could not delete the clone of project %s", project_id)
