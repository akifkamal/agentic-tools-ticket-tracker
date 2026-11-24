"""Classifier training (docs/prd/issue-estimates.md, "Stage 3: classifier"). Runs apart from the sync API and
doesn't need the decider.

A training check looks at every project with finished tickets and at the pooled scope (every project), for both
kinds ("tokens" and "review"). A scope is due once it has `train_min_tickets` training rows (finished tickets whose
baseline has the current `scorer_version`; review: with hand-entered review hours), and again at `train_every` rows
more than its last training for that `scorer_version` counted (failed trainings included, so a failure isn't retried
every check). A forced training ("retrain now") skips the `train_every` wait but still needs the minimum. An active
model saved by another scikit-learn version can't be loaded, so its scope is due once after an upgrade.

The candidate is trained on all but the newest rows and compared on those held-out rows with the current predictor,
which is what the views would show for that finished ticket: `views.Engine.baseline` (tokens or review hours), run by
the engine of the row's own project (the same path as the Estimates view, so trainer and views agree):

- project scope: the project's active model, else the pooled active model (each only with the current
  `scorer_version` and when it loads), else, for tokens, history with the ticket left out, else the decider guess;
  for review, the decider's expected review hours;
- pooled scope: the same, but repo models are not considered (the pooled model competes only with itself).

An active model may have seen the held-out ticket in its own training (it was refitted on all rows), which favours
the incumbent; a candidate must beat it anyway.

A candidate that beats it is refitted on all rows and stored as the active model; otherwise it is stored inactive.
A failure is stored as a model row with `error` (and logged); token counts and secrets are never logged.

One scope is trained by one process at a time: the background check and "retrain now" both take the scope's
session-level advisory lock (`scope_lock`) and skip the scope (`BUSY`) when someone else holds it."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from dataclasses import dataclass
from typing import Iterator

import psycopg
from psycopg import pq
import sklearn
from psycopg_pool import ConnectionPool

from . import classifier, queries, views
from .config import Settings
from .questions import question_set
from .views import Engine, current_scorer_version

log = logging.getLogger("ticket_tracker.trainer")

BELOW, NOT_DUE, PROMOTED, NOT_PROMOTED, ERROR = "below threshold", "not due", "promoted", "not promoted", "error"
BUSY = "already running"
TRAIN_LOCK = 0x7454_7261       # first key of the per-scope training advisory lock (the second: project_id, -1 pooled)
START_DELAY_SECONDS = 60       # the loop waits this long (at most its interval) before its first check
HISTORY_SOURCE = "history or decider guess"
DECIDER_SOURCE = "decider"
ERROR_CHARS = 1000


@dataclass
class Outcome:
    status: str                    # BELOW, NOT_DUE, PROMOTED, NOT_PROMOTED or ERROR
    message: str                   # one line for the log and the settings page
    version: int | None = None     # the stored model version (PROMOTED, NOT_PROMOTED, ERROR)


def scope_name(project_id: int | None) -> str:
    return "pooled" if project_id is None else f"project {project_id}"


def _loaded(active: dict | None, version: str) -> classifier.Trained | None:
    if active is None or active["scorer_version"] != version:
        return None
    return classifier.load(active["blob"], active["sklearn_version"])


def current_predictor(conn: psycopg.Connection, settings: Settings, kind: str, project_id: int | None):
    """(predict(row) -> expected tokens or hours, source label) for the predictor a candidate must beat: the views'
       `Engine.baseline` of the row's project (pooled scope: pooled models only). The label names the model that
       applies (`classifier vN (project|pooled)`), else history or the decider guess (review: the decider)."""
    scopes = views.MODEL_SCOPES if project_id is not None else ("pooled",)
    engines: dict[int, Engine] = {}

    def engine(pid: int) -> Engine:
        if pid not in engines:
            engines[pid] = Engine(conn, settings, pid, scopes)
        return engines[pid]

    def predict(row) -> float | None:
        est = engine(row["project_id"]).baseline(row)
        return est.tokens if kind == "tokens" else est.review_hours

    if project_id is not None:
        label = engine(project_id).model_label(kind)
    else:                          # the pooled model is the same for every project's engine
        model = views.load_active(conn, kind, None, current_scorer_version(conn, settings), scopes)
        label = model and model.label
    return predict, label or (HISTORY_SOURCE if kind == "tokens" else DECIDER_SOURCE)


def _fit(conn: psycopg.Connection, settings: Settings, kind: str, project_id: int | None, rows: list[dict]) -> dict:
    """Train, compare and (if promoted) refit; returns the `save_model` fields."""
    questions = question_set(settings)
    train, holdout = classifier.holdout_split(rows)
    candidate = classifier.train(train, kind, questions)
    current, source = current_predictor(conn, settings, kind, project_id)
    err_candidate, err_current, promote = classifier.evaluate(
        lambda row: classifier.predict(candidate, row["answers"], row["features"]).expected, current, holdout, kind)
    final = classifier.train(rows, kind, questions) if promote else candidate
    return {"n_train": len(train), "n_holdout": len(holdout), "error_candidate": err_candidate,
            "error_current": err_current, "current_source": source, "promoted": promote,
            "blob": classifier.dump(final),
            "meta": {"edges": final.edges, "medians": final.medians, "feature_names": final.feature_names}}


def train_due(conn: psycopg.Connection, settings: Settings, kind: str, project_id: int | None,
              force: bool = False) -> Outcome:
    """Train the `kind` model of one scope (project_id None = pooled) when it is due, or with `force` regardless of
       `train_every` (the minimum still applies), and store the result."""
    scope = scope_name(project_id)
    version = current_scorer_version(conn, settings)
    rows = queries.training_rows(conn, project_id, kind, version)
    what = "finished tickets with review hours" if kind == "review" else "finished tickets"
    if len(rows) < settings.train_min_tickets:
        return Outcome(BELOW, f"{len(rows)} of {settings.train_min_tickets} {what} with a current baseline; "
                              f"training starts at {settings.train_min_tickets}")
    active = queries.active_model(conn, kind, project_id)
    trained_active = _loaded(active, version)
    last = queries.last_model(conn, kind, project_id, version)
    # An active model this scikit-learn can't load: due once, until a training under this version is stored.
    stale = (active is not None and active["scorer_version"] == version and trained_active is None
             and last is not None and last["sklearn_version"] != sklearn.__version__)
    if not force and not stale and last is not None and len(rows) < last["n_rows"] + settings.train_every:
        return Outcome(NOT_DUE, f"{len(rows)} {what}; the next training is due at "
                                f"{last['n_rows'] + settings.train_every}")

    base = {"kind": kind, "project_id": project_id, "scorer_version": version, "n_rows": len(rows),
            "sklearn_version": sklearn.__version__}
    try:
        with conn.transaction():   # a database error inside rolls back to here, so the error row can be saved
            fields = _fit(conn, settings, kind, project_id, rows)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:ERROR_CHARS]
        if isinstance(exc, ValueError):
            log.warning("%s %s model: training failed: %s", scope, kind, error)
        else:
            log.exception("%s %s model: training failed", scope, kind)
        saved = queries.save_model(conn, **base, error=error)
        return Outcome(ERROR, f"version {saved['version']} failed: {error}", saved["version"])

    saved = queries.save_model(conn, **base, **fields)
    if fields["error_candidate"] is None:
        compared = "no comparable held-out tickets"
    else:
        compared = (f"held-out error {fields['error_candidate']:.3f} vs {fields['error_current']:.3f} "
                    f"for {fields['current_source']}")
    status = PROMOTED if fields["promoted"] else NOT_PROMOTED
    message = f"version {saved['version']} trained on {len(rows)} {what}, {status} ({compared})"
    log.info("%s %s model: %s", scope, kind, message)
    return Outcome(status, message, saved["version"])


@contextlib.contextmanager
def scope_lock(conn: psycopg.Connection, project_id: int | None) -> Iterator[bool]:
    """Try to take the training lock of one scope (project_id None = pooled) on `conn`: a session-level
       `pg_try_advisory_lock`, so it spans the commits in between and works across processes. Yields whether it was
       taken (never waits); released on exit. A connection that breaks meanwhile loses the lock with its session."""
    key = (TRAIN_LOCK, -1 if project_id is None else project_id)
    got = conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS got", key).fetchone()["got"]
    try:
        yield got
    finally:
        if got:
            try:
                if conn.info.transaction_status == pq.TransactionStatus.INERROR:
                    conn.rollback()
                conn.execute("SELECT pg_advisory_unlock(%s, %s)", key)
            except Exception:
                log.exception("%s: releasing the training lock failed", scope_name(project_id))


def busy(project_id: int | None) -> Outcome:
    return Outcome(BUSY, f"training of the {scope_name(project_id)} models is already running")


def train_scope(conn: psycopg.Connection, settings: Settings, project_id: int | None,
                force: bool = False) -> dict[str, Outcome] | None:
    """Both kinds of one scope under its training lock ("retrain now"), each committed on its own; None when the
       scope is being trained elsewhere (the background check or another "retrain now")."""
    with scope_lock(conn, project_id) as got:
        if not got:
            return None
        outcomes = {}
        for kind in classifier.KINDS:
            outcomes[kind] = train_due(conn, settings, kind, project_id, force)
            conn.commit()
        return outcomes


def train_pass(pool: ConnectionPool, settings: Settings,
               stop: threading.Event | None = None) -> dict[tuple[str, int | None], Outcome]:
    """One training check: every project with finished tickets, then the pooled scope, both kinds. A scope being
       trained elsewhere is skipped (`BUSY`); one scope's failure doesn't stop the others; `stop` (set at shutdown)
       ends the pass before its next scope. Blocking; the loop runs it in a thread."""
    with pool.connection() as conn:
        scopes: list[int | None] = [*queries.projects_with_finished(conn), None]
    outcomes: dict[tuple[str, int | None], Outcome] = {}

    def failed(kind: str, project_id: int | None, exc: Exception) -> None:
        # e.g. the database went away; the next check retries
        log.exception("%s %s model: training check failed", scope_name(project_id), kind)
        outcomes[(kind, project_id)] = Outcome(ERROR, f"{type(exc).__name__}: {exc}"[:ERROR_CHARS])

    for project_id in scopes:
        if stop is not None and stop.is_set():
            break
        try:
            with pool.connection() as conn, scope_lock(conn, project_id) as got:
                for kind in classifier.KINDS:
                    if not got:
                        outcomes[(kind, project_id)] = busy(project_id)
                        continue
                    try:
                        outcomes[(kind, project_id)] = train_due(conn, settings, kind, project_id)
                        conn.commit()
                    except Exception as exc:
                        failed(kind, project_id, exc)
                        conn.rollback()
        except Exception as exc:
            for kind in classifier.KINDS:
                if (kind, project_id) not in outcomes:
                    failed(kind, project_id, exc)
    return outcomes


async def _pass(pool: ConnectionPool, settings: Settings) -> dict:
    """`train_pass` in a thread. Cancelled (shutdown), it tells the pass to stop after its current scope and waits
       for it, so the pass never outlives the pool the lifespan closes next."""
    stop = threading.Event()
    running = asyncio.ensure_future(asyncio.to_thread(train_pass, pool, settings, stop))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        stop.set()
        with contextlib.suppress(Exception):
            await running
        raise


async def run_trainer(pool: ConnectionPool, settings: Settings) -> None:
    """The training loop: a short delay first (so start-up isn't spent training), then a check every
       `train_check_seconds`."""
    await asyncio.sleep(min(START_DELAY_SECONDS, settings.train_check_seconds))
    while True:
        try:
            outcomes = await _pass(pool, settings)
            counts: dict[str, int] = {}
            for outcome in outcomes.values():
                counts[outcome.status] = counts.get(outcome.status, 0) + 1
            log.info("training check: %s", counts)
        except Exception:  # keep the loop alive; the next check retries
            log.exception("training check failed")
        await asyncio.sleep(settings.train_check_seconds)
