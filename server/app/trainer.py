"""Classifier training (docs/prd/issue-estimates.md, "Stage 3: classifier" and "Stage 6"). Runs apart from the sync
API and doesn't need the decider.

Scopes: one per repo × agent model (`project_id`, `agent_model`: the ticket's normalized model with the most tokens)
and one pooled scope over every repo and model (both None). Stage 3's per-repo scope (a project with agent_model
None) is retired: its rows stay listed, but no new ones are trained.

A training check looks at every repo × model scope with finished tickets (`queries.model_scopes_with_finished`) and
at the pooled scope, for both kinds ("tokens" and "review"). A scope is due once it has `train_min_tickets` training
rows (finished tickets of the scope whose baseline has the current `scorer_version`; review: with hand-entered review
hours), and again at `train_every` rows more than its last training for that `scorer_version` counted (failed
trainings included, so a failure isn't retried every check). A forced training ("retrain now") skips the
`train_every` wait but still needs the minimum. An active model saved by another scikit-learn version can't be
loaded, so its scope is due once after an upgrade.

The candidate is trained on all but the newest rows and compared on those held-out rows with the baseline estimate
(`views.Engine.baseline_estimate` of the row's project: history with the ticket left out, else the decider guess;
review: the decider's expected review hours), never with another classifier. The comparison is stored for
information only: every successful training is refitted on all rows and becomes the scope's current (active)
version. Whether a scope's current version is shown is the shadow check's call (stage 6). A failure is stored as a
model row with `error` (and logged); token counts and secrets are never logged.

One scope is trained by one process at a time: the background check and "retrain now" both take the scope's
session-level advisory lock (`scope_lock`) and skip the scope (`BUSY`) when someone else holds it.

Stage 6 also lives here: after training, every scope with a model row (and the pooled scope) gets its shadow check
(`shadow_check`: `queries.shadow_rows` judged by `shadow.check`, stored in `model_scopes`), then predictions are
recorded for every open issue whose latest good score is predictable (`record_predictions`: the decider guess, the
history estimate when history gives one, and the current version of each applicable classifier: pooled, and every
repo × model scope of the issue's project, whichever model is the repo's main one). The scoring pass records too
(`record`, after its scores are committed). Recording never calls the decider and is idempotent per score, kind,
source and model version."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import threading
from dataclasses import asdict, dataclass
from typing import Iterable, Iterator

import psycopg
import sklearn
from psycopg_pool import ConnectionPool

from . import classifier, queries, shadow
from .config import Settings
from .db import advisory_lock
from .questions import question_set
from .views import Engine, current_scorer_version, load_current, loaded

log = logging.getLogger("ticket_tracker.trainer")

BELOW, NOT_DUE, TRAINED, ERROR = "below threshold", "not due", "trained", "error"
BUSY = "already running"
TRAIN_LOCK = 0x7454_7261       # first key of the per-scope training advisory lock (the second: hashtext of
                               # '<project_id, -1 pooled>:<agent_model or empty>')
START_DELAY_SECONDS = 60       # the loop waits this long (at most its interval) before its first check
HISTORY_SOURCE = "history or decider guess"
DECIDER_SOURCE = "decider"
ERROR_CHARS = 1000

ScopeKey = tuple[str, int | None, str | None]   # (kind, project_id, agent_model): an outcome's key


@dataclass
class Outcome:
    status: str                    # BELOW, NOT_DUE, TRAINED, ERROR or BUSY
    message: str                   # one line for the log and the settings page
    version: int | None = None     # the stored model version (TRAINED, ERROR)


def scope_name(project_id: int | None, agent_model: str | None = None) -> str:
    """"pooled", "project 3" or "project 3 · claude-opus-4-5"."""
    if project_id is None:
        return "pooled"
    return f"project {project_id}" + (f" · {agent_model}" if agent_model else "")


def outcome_line(key: ScopeKey, outcome: Outcome) -> str:
    """One "retrain now" outcome line naming the scope: `project 3 · claude-opus-4-5 tokens model: …`."""
    kind, project_id, agent_model = key
    return f"{scope_name(project_id, agent_model)} {kind} model: {outcome.message}."


def baseline_predictor(conn: psycopg.Connection, settings: Settings, kind: str):
    """(predict(row) -> expected tokens or hours, source label) for the baseline estimate a candidate is compared
       with: `Engine.baseline_estimate` of the row's own project (history with the ticket left out, else the decider
       guess; review: the decider)."""
    engines: dict[int, Engine] = {}

    def predict(row) -> float | None:
        if row["project_id"] not in engines:
            engines[row["project_id"]] = Engine(conn, settings, row["project_id"])
        est = engines[row["project_id"]].baseline_estimate(row)
        return est.tokens if kind == "tokens" else est.review_hours

    return predict, HISTORY_SOURCE if kind == "tokens" else DECIDER_SOURCE


def _fit(conn: psycopg.Connection, settings: Settings, kind: str, rows: list[dict]) -> dict:
    """Train on the train split, compare with the baseline estimate on the held-out rows (information only), refit
       on all rows; returns the `save_model` fields (always `promoted`: the new current version)."""
    questions = question_set(settings)
    train, holdout = classifier.holdout_split(rows)
    candidate = classifier.train(train, kind, questions)
    baseline, source = baseline_predictor(conn, settings, kind)
    err_candidate, err_baseline, _ = classifier.evaluate(
        lambda row: classifier.predict(candidate, row["answers"], row["features"]).expected, baseline, holdout, kind)
    final = classifier.train(rows, kind, questions)
    return {"n_train": len(train), "n_holdout": len(holdout), "error_candidate": err_candidate,
            "error_current": err_baseline, "current_source": source, "promoted": True,
            "blob": classifier.dump(final),
            "meta": {"edges": final.edges, "medians": final.medians, "feature_names": final.feature_names}}


def _what(kind: str) -> str:
    return "finished tickets with review hours" if kind == "review" else "finished tickets"


def train_due(conn: psycopg.Connection, settings: Settings, kind: str, project_id: int | None,
              agent_model: str | None = None, force: bool = False) -> Outcome:
    """Train the `kind` model of one scope (repo × agent model, or pooled: both None) when it is due, or with
       `force` regardless of `train_every` (the minimum still applies), and store the result. A project without an
       agent model (the retired stage 3 per-repo scope) is refused with ValueError."""
    if (project_id is None) != (agent_model is None):
        raise ValueError("a training scope is a repo × agent model, or pooled (neither)")
    scope = scope_name(project_id, agent_model)
    version = current_scorer_version(conn, settings)
    rows = queries.training_rows(conn, project_id, kind, version, agent_model=agent_model)
    what = _what(kind)
    if len(rows) < settings.train_min_tickets:
        return Outcome(BELOW, f"{len(rows)} of {settings.train_min_tickets} {what} with a current baseline; "
                              f"training starts at {settings.train_min_tickets}")
    active = queries.active_model(conn, kind, project_id, agent_model=agent_model)
    trained_active = loaded(active, kind, version)
    last = queries.last_model(conn, kind, project_id, version, agent_model=agent_model)
    # An active model this scikit-learn can't load: due once, until a training under this version is stored.
    stale = (active is not None and active["scorer_version"] == version and trained_active is None
             and last is not None and last["sklearn_version"] != sklearn.__version__)
    if not force and not stale and last is not None and len(rows) < last["n_rows"] + settings.train_every:
        return Outcome(NOT_DUE, f"{len(rows)} {what}; the next training is due at "
                                f"{last['n_rows'] + settings.train_every}")

    base = {"kind": kind, "project_id": project_id, "agent_model": agent_model, "scorer_version": version,
            "n_rows": len(rows), "sklearn_version": sklearn.__version__}
    try:
        with conn.transaction():   # a database error inside rolls back to here, so the error row can be saved
            fields = _fit(conn, settings, kind, rows)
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
                    f"for {fields['current_source']}, for information")
    message = f"version {saved['version']} trained on {len(rows)} {what}, now current ({compared})"
    log.info("%s %s model: %s", scope, kind, message)
    return Outcome(TRAINED, message, saved["version"])


@contextlib.contextmanager
def scope_lock(conn: psycopg.Connection, project_id: int | None, agent_model: str | None = None) -> Iterator[bool]:
    """Try to take the training lock of one scope (project_id and agent_model None = pooled) on `conn`
       (`db.advisory_lock`: session level, never waits). Yields whether it was taken; released on exit."""
    scope = f"{-1 if project_id is None else project_id}:{agent_model or ''}"
    key = (TRAIN_LOCK, conn.execute("SELECT hashtext(%s) AS h", (scope,)).fetchone()["h"])
    with advisory_lock(conn, key, f"the {scope_name(project_id, agent_model)} training lock") as got:
        yield got


def busy(project_id: int | None, agent_model: str | None = None) -> Outcome:
    return Outcome(BUSY, f"training of the {scope_name(project_id, agent_model)} models is already running")


def train_scope(conn: psycopg.Connection, settings: Settings, project_id: int | None,
                force: bool = False) -> dict[ScopeKey, Outcome] | None:
    """"Retrain now": for a project, every repo × model scope of it with finished tickets; for None, the pooled
       scope. Both kinds per scope, each under the scope's own training lock and committed on its own. A scope being
       trained elsewhere gets `BUSY` outcomes; None when every scope is. A project without any scope gets one
       `BELOW` line per kind (key agent_model None) saying so. The scopes it trained (with a model row) then get
       their shadow check."""
    if project_id is None:
        scopes: list[tuple[int | None, str | None]] = [(None, None)]
    else:
        scopes = queries.model_scopes_with_finished(conn, project_id)
        if not scopes:
            n = settings.train_min_tickets
            return {(kind, project_id, None): Outcome(
                BELOW, f"0 of {n} {_what(kind)}: none with an agent model yet; training starts at {n} of one agent "
                       f"model") for kind in classifier.KINDS}
    outcomes: dict[ScopeKey, Outcome] = {}
    touched: list[tuple[int | None, str | None]] = []
    for scope_project, agent_model in scopes:
        with scope_lock(conn, scope_project, agent_model) as got:
            if got:
                touched.append((scope_project, agent_model))
            for kind in classifier.KINDS:
                if not got:
                    outcomes[(kind, scope_project, agent_model)] = busy(scope_project, agent_model)
                    continue
                outcomes[(kind, scope_project, agent_model)] = train_due(conn, settings, kind, scope_project,
                                                                         agent_model, force=force)
                conn.commit()
    with_models = set(queries.scopes_with_models(conn)) if touched else set()
    check_scopes(conn, settings, [s for s in touched if s in with_models])
    return outcomes if touched else None


def _check_text(result: shadow.Check) -> str:
    if result.n == 0:
        return "no finished tickets with recorded predictions yet"
    return (f"median error {result.error_classifier:.3f} vs {result.error_baseline:.3f} for the baseline estimate, "
            f"closer on {result.win_share:.0%} of the last {result.n} finished tickets")


def shadow_check(conn: psycopg.Connection, settings: Settings, kind: str, project_id: int | None,
                 agent_model: str | None = None) -> shadow.Check:
    """Run and store (`model_scopes`) the shadow check of one scope and kind (project_id and agent_model None =
       pooled) over its last `shadow_window` finished tickets with recorded predictions. Going live and going back
       to shadow are logged."""
    rows = queries.shadow_rows(conn, kind, project_id, agent_model, settings.shadow_window)
    result = shadow.check([(r["classifier"], r["baseline"], r["actual"]) for r in rows], settings.shadow_window,
                          settings.shadow_win_share)
    before = queries.model_scope(conn, kind, project_id, agent_model)
    queries.save_model_scope(conn, kind, project_id, agent_model, **asdict(result))
    was_live = bool(before and before["live"])
    if result.live != was_live:
        log.info("%s %s model %s (%s)", scope_name(project_id, agent_model), kind,
                 "went live" if result.live else "back to shadow", _check_text(result))
    return result


def check_scopes(conn: psycopg.Connection, settings: Settings, scopes: Iterable[tuple[int | None, str | None]],
                 stop: threading.Event | None = None) -> None:
    """`shadow_check` for both kinds of each scope, each committed on its own; a failing one is logged and the others
       go on. `stop` (set at shutdown) ends it before the next scope."""
    for project_id, agent_model in scopes:
        if stop is not None and stop.is_set():
            break
        for kind in classifier.KINDS:
            try:
                with conn.transaction():
                    shadow_check(conn, settings, kind, project_id, agent_model)
                conn.commit()
            except Exception:
                log.exception("%s %s model: shadow check failed", scope_name(project_id, agent_model), kind)
                conn.rollback()


def record_predictions(conn: psycopg.Connection, settings: Settings) -> int:
    """Record the predictions of every predictable score (`queries.predictable_scores`), per project with one
       `Engine`: the decider guess (tokens and review hours), the history estimate (tokens, only when history gives
       one) and, for a score of the current `scorer_version`, the current version of each classifier of both kinds
       that applies (pooled, and every repo × model scope of the score's project, not only its main model's, so each
       scope builds up the rows of its shadow check; live or in shadow, `views.load_current`) and loads and was
       trained for that version. Each scope's model is loaded once per pass. Only positive values are stored;
       existing rows are kept (once per score, kind, source and model). Returns the rows added. Doesn't commit."""
    version = current_scorer_version(conn, settings)
    pooled = {kind: load_current(conn, kind, None, None, version) for kind in classifier.KINDS}
    scopes: dict[int, list[str]] = {}
    for project_id, agent_model in queries.scopes_with_models(conn):
        if project_id is not None:
            scopes.setdefault(project_id, []).append(agent_model)

    added = 0
    for project_id, scores in itertools.groupby(queries.predictable_scores(conn), key=lambda r: r["project_id"]):
        engine = Engine(conn, settings, project_id)
        models = {kind: [m for m in (pooled[kind], *(load_current(conn, kind, project_id, agent_model, version)
                                                      for agent_model in scopes.get(project_id, [])))
                         if m is not None] for kind in classifier.KINDS}
        for score in scores:
            decider = engine.decider_estimate(score)
            values = [("tokens", "decider", decider.tokens, None), ("review", "decider", decider.review_hours, None)]
            unmodelled = engine.unmodelled(score)
            if unmodelled.tokens_source.startswith("history"):
                values.append(("tokens", "history", unmodelled.tokens, None))
            if version is not None and score["scorer_version"] == version:
                for kind in classifier.KINDS:
                    for model in models[kind]:
                        expected = classifier.predict(model.trained, score["answers"], score["features"]).expected
                        values.append((kind, "classifier", expected, model.model_id))
            for kind, source, value, model_id in values:
                if value is not None and value > 0:
                    added += queries.record_prediction(conn, score["ticket_id"], score["score_id"], kind, source,
                                                       float(value), model_id)
    return added


def record(pool: ConnectionPool, settings: Settings, logger: logging.Logger = log) -> int | None:
    """`record_predictions` on a pooled connection of its own, committed. Returns the rows added, or None when it
       failed: logged on `logger` (the pass that called it), never raised, so it never fails that pass."""
    try:
        with pool.connection() as conn:
            added = record_predictions(conn, settings)
            conn.commit()
    except Exception:
        logger.exception("recording predictions failed")
        return None
    if added:
        logger.info("recorded %d predictions", added)
    return added


def train_pass(pool: ConnectionPool, settings: Settings,
               stop: threading.Event | None = None) -> dict[ScopeKey, Outcome]:
    """One training check: every repo × model scope with finished tickets, then the pooled scope, both kinds. A
       scope being trained elsewhere is skipped (`BUSY`); one scope's failure doesn't stop the others; `stop` (set
       at shutdown) ends the pass before its next scope. Then (unless stopped) the shadow check of every scope with
       a model row and of the pooled scope, and recording predictions (`record`), each also cut short by `stop`;
       neither ever fails the pass.
       Blocking; the loop runs it in a thread."""
    with pool.connection() as conn:
        scopes: list[tuple[int | None, str | None]] = [*queries.model_scopes_with_finished(conn), (None, None)]
    outcomes: dict[ScopeKey, Outcome] = {}

    def failed(kind: str, project_id: int | None, agent_model: str | None, exc: Exception) -> None:
        # e.g. the database went away; the next check retries
        log.exception("%s %s model: training check failed", scope_name(project_id, agent_model), kind)
        outcomes[(kind, project_id, agent_model)] = Outcome(ERROR, f"{type(exc).__name__}: {exc}"[:ERROR_CHARS])

    for project_id, agent_model in scopes:
        if stop is not None and stop.is_set():
            break
        try:
            with pool.connection() as conn, scope_lock(conn, project_id, agent_model) as got:
                for kind in classifier.KINDS:
                    if not got:
                        outcomes[(kind, project_id, agent_model)] = busy(project_id, agent_model)
                        continue
                    try:
                        outcomes[(kind, project_id, agent_model)] = train_due(conn, settings, kind, project_id,
                                                                              agent_model)
                        conn.commit()
                    except Exception as exc:
                        failed(kind, project_id, agent_model, exc)
                        conn.rollback()
        except Exception as exc:
            for kind in classifier.KINDS:
                if (kind, project_id, agent_model) not in outcomes:
                    failed(kind, project_id, agent_model, exc)
    if stop is not None and stop.is_set():
        return outcomes
    try:
        with pool.connection() as conn:
            checked = queries.scopes_with_models(conn)
            if (None, None) not in checked:
                checked.append((None, None))
            check_scopes(conn, settings, checked, stop)
    except Exception:   # e.g. the database went away; the next check retries
        log.exception("shadow checks failed")
    if stop is None or not stop.is_set():
        record(pool, settings, log)
    return outcomes


async def _pass(pool: ConnectionPool, settings: Settings) -> dict | None:
    """`jobs.train` (the job lock, `train_pass`, its log lines) in a thread. Cancelled (shutdown), it tells the pass
       to stop after its current scope and waits for it, so the pass never outlives the pool the lifespan closes
       next."""
    from . import jobs  # jobs imports this module
    stop = threading.Event()
    running = asyncio.ensure_future(asyncio.to_thread(jobs.train, pool, settings, stop))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        stop.set()
        with contextlib.suppress(Exception):
            await running
        raise


async def run_trainer(pool: ConnectionPool, settings: Settings) -> None:
    """The training loop: a short delay first (so start-up isn't spent training), then a check every
       `train_check_seconds`. A failing check is logged by `jobs.train`; the next one retries."""
    await asyncio.sleep(min(START_DELAY_SECONDS, settings.train_check_seconds))
    while True:
        await _pass(pool, settings)
        await asyncio.sleep(settings.train_check_seconds)
