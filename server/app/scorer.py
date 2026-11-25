"""Background issue scoring (docs/prd/issue-estimates.md, stage 1). Runs apart from the sync API.

A pass has two phases. Per opted-in GitHub project: mirror the repo, sync its CodeGraph index, build the retriever
index, list the open issues, upsert a ticket row per issue and work out which issues are due. Then the due issues
of every project are ordered (never scored and without usage first, then late scores, then the oldest score) and the
first `score_max_issues` are scored: context → one decider request → a `ticket_scores` row.

A ticket with usage is never re-scored: its baseline is fixed. An open one that got usage before any successful score
(work in progress when estimates were turned on) gets one late score instead, flagged `late`, which is never a
baseline. A failed issue gets a score row with `error`; a
failed project gets its error in `projects.scan_status`; neither stops the pass. `scan_status` is saved after each
project's prepare step and again at the end.

Every pass starts with the decider's `/health`. While it fails (the decider is still downloading or warming up),
nothing is cloned, each project's `scan_status` gets a "decider not ready" note, and the next pass runs after
`score_retry` seconds instead of `score_interval`. A decider that becomes unreachable mid-pass (`DeciderUnavailable`)
ends the pass the same way, without error rows for the issues left. The model id in `scorer_version` is the
configured `decider_model` when set (it is also what the decider is asked for), otherwise what `/health` reports.

A project disabled during a pass gets no more scores or `scan_status` writes, and each pass ends by deleting the
clones and retriever caches of projects that aren't enabled.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

import httpx
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from . import context, repos
from .config import Settings
from .decider import ContextTooLong, Decider, DeciderError, DeciderUnavailable
from .providers import Issue, Registry
from .providers.github import GitHub
from .questions import Question, question_set, scorer_version
from .retriever import CACHE_SUFFIX, Index, index_clone
from .validator import project_token

log = logging.getLogger("ticket_tracker.scorer")

RESCORE_AFTER = timedelta(days=30)
SHRINK = 0.6                    # state size for the retry after a decider "context window" 422
CODEGRAPH_SYNC_TIMEOUT = 900    # `sync` takes ~10 s, `init` minutes on sympy-sized repos
CODEGRAPH_TIMEOUT = 60          # per `impact` call while building a context
DECIDER_TIMEOUT = 600           # CPU decisions take tens of seconds, more under load
ERROR_CHARS = 1000
NOT_READY = "decider not ready, retrying"
LATE = "late"

ENABLED = """
SELECT project_id, provider, repo, web_url, token_enc FROM projects
WHERE estimates_enabled ORDER BY project_id
"""

# Rows clients created keep their validation status; the listing only fills in title, url and state.
UPSERT_TICKET = """
INSERT INTO tickets (project_id, ticket, title, url, state, validation_status, validated_at, issue_hash)
VALUES (%(project)s, %(ticket)s, %(title)s, %(url)s, %(state)s, 'valid', now(), %(hash)s)
ON CONFLICT (project_id, ticket) DO UPDATE SET
    title = COALESCE(EXCLUDED.title, tickets.title),
    url = COALESCE(EXCLUDED.url, tickets.url),
    state = COALESCE(EXCLUDED.state, tickets.state),
    issue_hash = EXCLUDED.issue_hash
RETURNING ticket_id
"""

# Per listed ticket: whether it has usage, its last successful score, and its last attempt (error rows count
# only there, so a ticket whose scores all failed is still "never scored").
CANDIDATES = """
SELECT t.ticket_id,
       EXISTS (SELECT 1 FROM usage u WHERE u.ticket_id = t.ticket_id) AS used,
       ok.scored_at, ok.issue_hash, ok.scorer_version, ok.context,
       (SELECT MAX(a.scored_at) FROM ticket_scores a WHERE a.ticket_id = t.ticket_id) AS attempted_at
FROM tickets t
LEFT JOIN LATERAL (
    SELECT s.scored_at, s.issue_hash, s.scorer_version, s.context FROM ticket_scores s
    WHERE s.ticket_id = t.ticket_id AND s.error IS NULL
    ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) ok ON true
WHERE t.ticket_id = ANY(%s)
"""

ENABLED_IDS = "SELECT project_id FROM projects WHERE estimates_enabled"

# FOR SHARE: a concurrent disable waits until the score is in, and every score after it sees the project disabled.
TICKET_PROJECT_ENABLED = """
SELECT 1 FROM tickets t JOIN projects p USING (project_id)
WHERE t.ticket_id = %s AND p.estimates_enabled FOR SHARE OF p
"""

INSERT_SCORE = """
INSERT INTO ticket_scores (ticket_id, scorer_version, decider_model, retriever, repo_commit, issue_hash, context,
                           answers, features, error, late)
VALUES (%(ticket)s, %(version)s, %(model)s, %(retriever)s, %(commit)s, %(hash)s, %(context)s, %(answers)s,
        %(features)s, %(error)s, %(late)s)
"""


def clone_url(project: dict) -> str:
    """HTTPS clone URL of a GitHub project (the token goes in a header, never in the URL)."""
    return f"{project['web_url'] or 'https://github.com/' + project['repo']}.git"


def issue_hash(issue: Issue) -> str:
    blob = json.dumps([issue.title or "", issue.body or "", sorted(issue.labels)], separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def scrub(text: str, secrets: list[str | None]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text[:ERROR_CHARS]


@dataclass
class _Due:
    project: "_Project"
    ticket_id: int
    issue: Issue
    hash: str
    order: tuple
    reason: str


@dataclass
class _Project:
    row: dict
    token: str | None               # the project's own token; None means the provider's global one
    secrets: list[str | None]       # scrubbed from every saved error
    repo_dir: Path | None = None
    commit: str | None = None
    index: Index | None = None
    status: dict = field(default_factory=dict)
    disabled: bool = False          # opted out during this pass: nothing more is written for it

    def error(self, text: str) -> None:
        self.status["last_error"] = scrub(text, self.secrets)


def _enabled(pool: ConnectionPool) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(ENABLED).fetchall()


def _upsert(pool: ConnectionPool, project_id: int, rows: list[dict]) -> list[int]:
    """Ticket ids in the order of `rows`. The rows are written in ticket order, like `sync.ingest` writes its tickets
       (by normalized ticket within a project), so a pass and a concurrent sync lock them in the same order."""
    ids: list[int] = [0] * len(rows)
    with pool.connection() as conn:
        for i in sorted(range(len(rows)), key=lambda i: rows[i]["ticket"]):
            ids[i] = conn.execute(UPSERT_TICKET, {"project": project_id, **rows[i]}).fetchone()["ticket_id"]
    return ids


def _candidates(pool: ConnectionPool, ticket_ids: list[int]) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(CANDIDATES, (ticket_ids,)).fetchall()


def _insert_score(pool: ConnectionPool, values: dict) -> bool:
    """Saves the score unless its project has been disabled meanwhile; returns whether it was saved."""
    with pool.connection() as conn:
        if not conn.execute(TICKET_PROJECT_ENABLED, (values["ticket"],)).fetchone():
            return False
        conn.execute(INSERT_SCORE, values)
        return True


def _save_status(pool: ConnectionPool, project_id: int, status: dict) -> bool:
    """Replaces the project's scan_status unless it has been disabled meanwhile; returns whether it was saved."""
    with pool.connection() as conn:
        return conn.execute("UPDATE projects SET scan_status = %s WHERE project_id = %s AND estimates_enabled",
                            (Jsonb(status), project_id)).rowcount > 0


def _note_all(pool: ConnectionPool, note: str) -> None:
    """Adds `note` to every enabled project's scan_status, keeping the last pass's numbers."""
    with pool.connection() as conn:
        conn.execute("UPDATE projects SET scan_status = COALESCE(scan_status, '{}'::jsonb) || %s "
                     "WHERE estimates_enabled", (Jsonb({"note": note}),))


def _sweep(pool: ConnectionPool, data_dir: str) -> None:
    """Deletes the clones and retriever caches (`<id>` and `<id>.retriever.json`) of projects that aren't enabled:
       disabled during a pass, or whose clone the settings page couldn't delete. Other entries are left alone."""
    root = Path(data_dir)
    if not root.is_dir():
        return
    with pool.connection() as conn:
        enabled = {r["project_id"] for r in conn.execute(ENABLED_IDS)}
    stale = set()
    for entry in root.iterdir():
        name = entry.name.removesuffix(CACHE_SUFFIX)
        if name.isascii() and name.isdigit() and int(name) >= 1 and int(name) not in enabled:
            stale.add(int(name))
    for project_id in sorted(stale):
        try:
            repos.remove(project_id, data_dir)
            log.info("deleted the clone of project %s (estimates are off)", project_id)
        except OSError:
            log.exception("could not delete the clone of project %s", project_id)


def _reason(row: dict, issue: Issue, current_hash: str, version: str, shas: dict[str, str],
            now: datetime) -> str | None:
    """Why a listed ticket is due for scoring, or None."""
    if row["used"]:  # the baseline is fixed; only an open ticket without any successful score gets one, late
        return LATE if row["scored_at"] is None and issue.state == "open" else None
    if row["scored_at"] is None:
        return "never scored"
    if row["issue_hash"] != current_hash:
        return "issue changed"
    if row["scorer_version"] != version:
        return "scorer version changed"
    for f in (row["context"] or {}).get("files") or []:
        if f.get("blob") and shas.get(f["path"]) != f["blob"]:
            return f"{f['path']} changed"
    if row["scored_at"] < now - RESCORE_AFTER:
        return "score is old"
    return None


async def _prepare(pool: ConnectionPool, provider: GitHub, project: _Project, settings: Settings,
                   http: httpx.AsyncClient, version: str) -> list[_Due]:
    """Mirror, index and list one project; returns its due issues. Raises on a project-level failure."""
    row, pid, data_dir = project.row, project.row["project_id"], settings.score_data_dir
    token = project.token
    size = await provider.repo_size_mb(row["repo"], http, token=token)  # None: unknown, the clone is measured
    if size is None or size <= settings.score_max_repo_mb:
        project.commit = await asyncio.to_thread(repos.sync, pid, clone_url(row), token or provider.token, data_dir)
        size = await asyncio.to_thread(repos.size_mb, pid, data_dir)
    if size > settings.score_max_repo_mb:
        project.status["skipped"] = f"repo is {size:.0f} MB, over the {settings.score_max_repo_mb} MB limit"
        await asyncio.to_thread(repos.remove, pid, data_dir)
        return []
    project.repo_dir = repos.clone_dir(pid, data_dir)
    if not await asyncio.to_thread(context.codegraph_sync, project.repo_dir, settings.codegraph_bin,
                                   CODEGRAPH_SYNC_TIMEOUT):
        log.info("no CodeGraph index for %s; scoring with code search only", row["repo"])
    project.index = await asyncio.to_thread(index_clone, project.repo_dir)

    issues = await provider.list_open_issues(row["repo"], http, token=token)
    project.status["issues_listed"] = len(issues)
    if not issues:
        return []
    hashes = [issue_hash(i) for i in issues]
    ticket_ids = await asyncio.to_thread(_upsert, pool, pid, [
        {"ticket": provider.normalize(str(i.number)), "title": i.title, "url": i.html_url, "state": i.state,
         "hash": h} for i, h in zip(issues, hashes)])
    by_id = {tid: (issue, h) for tid, issue, h in zip(ticket_ids, issues, hashes)}

    rows = await asyncio.to_thread(_candidates, pool, ticket_ids)
    paths = sorted({f["path"] for r in rows if not r["used"] for f in (r["context"] or {}).get("files") or []})
    shas = await asyncio.to_thread(repos.blob_shas, pid, data_dir, paths) if paths else {}
    now = datetime.now(timezone.utc)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    due = []
    for r in rows:
        issue, h = by_id[r["ticket_id"]]
        reason = _reason(r, issue, h, version, shas, now)
        if reason:
            # Never scored first (never attempted before failed ones), then late scores, then the oldest successful
            # score.
            group = 1 if reason == LATE else 2 if r["scored_at"] is not None else 0
            order = (group, r["scored_at"] or r["attempted_at"] or oldest, r["ticket_id"])
            due.append(_Due(project, r["ticket_id"], issue, h, order, reason))
    return due


async def _score(pool: ConnectionPool, decider: Decider, settings: Settings, questions: list[Question],
                 version: str, model: str, item: _Due) -> str | None:
    """Scores one issue and saves the row; returns the error text, or None on success (or when the project was
       disabled meanwhile, which sets `project.disabled`). Raises DeciderUnavailable without saving anything."""
    project = item.project
    repo, number = project.row["repo"], item.issue.number
    log.info("scoring %s #%s (%s)", repo, number, item.reason)
    values = {"ticket": item.ticket_id, "version": version, "model": model, "retriever": None,
              "commit": project.commit, "hash": item.hash, "context": None, "answers": None, "features": None,
              "error": None, "late": item.reason == LATE}
    try:
        pack = await asyncio.to_thread(context.build, item.issue, project.repo_dir, codegraph_bin=settings.codegraph_bin,
                                       timeout=CODEGRAPH_TIMEOUT, index=project.index)
        values.update(retriever=pack.retriever, features=Jsonb(pack.features),
                      context=Jsonb({"files": pack.files, "symbols": pack.symbols}))
        try:
            answers = await decider.decide(pack.text, questions)
        except ContextTooLong as exc:
            log.info("%s #%s: prompt of %s tokens (%s state + %s question) is over the decider's %s; retrying with "
                     "%d%% of the state", repo, number, exc.prompt_tokens, exc.state_tokens, exc.question_tokens,
                     exc.limit, SHRINK * 100)
            pack = pack.shrink(SHRINK)
            values["context"] = Jsonb({"files": pack.files, "symbols": pack.symbols})
            answers = await decider.decide(pack.text, questions)
            log.info("%s #%s: the smaller state fit (%s input tokens)", repo, number, answers.input_tokens)
        values.update(answers=Jsonb(answers.probs), model=answers.model or model)
    except DeciderUnavailable:
        raise
    except Exception as exc:  # decider confused, unreadable clone, ...: saved, then the next issue
        if not isinstance(exc, DeciderError):
            log.exception("scoring %s #%s failed", repo, number)
        values["error"] = scrub(f"{type(exc).__name__}: {exc}", project.secrets)
    try:
        saved = await asyncio.to_thread(_insert_score, pool, values)
    except Exception as exc:  # a row the database refuses: counted as this issue's error, then the next issue
        log.exception("saving the score of %s #%s failed", repo, number)
        return scrub(f"{type(exc).__name__}: {exc}", project.secrets)
    if not saved:
        log.info("estimates were turned off for %s during the pass; its remaining issues are skipped", repo)
        project.disabled = True
    return values["error"]


async def _model(decider: Decider, settings: Settings) -> str | None:
    """The model id for `scorer_version`, or None when the decider isn't ready. `/health` is asked even when
       `decider_model` is set, so a decider that is still warming up never costs a clone."""
    try:
        health = await decider.health()
    except DeciderError as exc:
        log.warning("decider not ready, next pass in %ss: %s", settings.score_retry, exc)
        return None
    model = settings.decider_model or (health.get("model") if isinstance(health, dict) else None)
    if not model:
        log.warning("the decider's /health names no model and DECIDER_MODEL is unset; next pass in %ss",
                    settings.score_retry)
    return model


def _log_prepared(project: _Project) -> None:
    """One line per project after its prepare step; the error (already scrubbed of tokens) makes it a warning."""
    status = project.status
    line = f"{project.row['repo']}: {status['issues_listed']} open issues, {status['due']} due"
    if status["last_error"]:
        log.warning("%s; error: %s", line, status["last_error"])
    else:
        log.info("%s%s", line, f"; skipped: {status['skipped']}" if status["skipped"] else "")


async def _save(pool: ConnectionPool, project: _Project) -> None:
    project.status["last_pass_at"] = datetime.now(timezone.utc).isoformat()
    if not await asyncio.to_thread(_save_status, pool, project.row["project_id"], project.status):
        project.disabled = True


async def score_due(pool: ConnectionPool, registry: Registry, decider: Decider, settings: Settings,
                    http: httpx.AsyncClient) -> dict:
    """One scoring pass over every opted-in project. Returns counts for the log; `retry` is True when the pass was
       skipped or cut short because the decider isn't ready."""
    summary = {"projects": 0, "listed": 0, "due": 0, "scored": 0, "late": 0, "errors": 0, "retry": False}
    try:
        await _score_projects(pool, registry, decider, settings, http, summary)
    finally:
        await asyncio.to_thread(_sweep, pool, settings.score_data_dir)
    return summary


async def _score_projects(pool: ConnectionPool, registry: Registry, decider: Decider, settings: Settings,
                          http: httpx.AsyncClient, summary: dict) -> None:
    model = await _model(decider, settings)
    if not model:
        summary["retry"] = True
        await asyncio.to_thread(_note_all, pool, NOT_READY)
        return
    questions = question_set(settings)
    version = scorer_version(questions, model)

    projects: list[_Project] = []
    due: list[_Due] = []
    for row in await asyncio.to_thread(_enabled, pool):
        provider = registry.get(row["provider"])
        if not isinstance(provider, GitHub):
            continue
        token = project_token(row, settings.secret_key)
        project = _Project(row, token, [token, provider.token],
                           status={"last_pass_at": None, "issues_listed": 0, "due": 0, "scored": 0, "late": 0,
                                   "errors": 0, "last_error": None, "skipped": None})
        projects.append(project)
        try:
            found = await _prepare(pool, provider, project, settings, http, version)
        except Exception as exc:  # clone or list failure, rate limit: recorded, then the next project
            project.error(f"{type(exc).__name__}: {exc}")
            found = []
        project.status["due"] = len(found)
        _log_prepared(project)
        await _save(pool, project)
        if not project.disabled:
            due += found

    due.sort(key=lambda d: d.order)
    for item in due[:max(settings.score_max_issues, 0)]:
        if item.project.disabled:
            continue
        try:
            error = await _score(pool, decider, settings, questions, version, model, item)
        except DeciderUnavailable as exc:
            log.warning("decider unreachable, ending this pass; next pass in %ss: %s", settings.score_retry, exc)
            summary["retry"] = True
            break
        status = item.project.status
        if item.project.disabled:
            continue
        if error:
            status["errors"] += 1
            status["last_error"] = error
        else:
            status["scored"] += 1
            if item.reason == LATE:
                status["late"] += 1

    for project in projects:
        if summary["retry"]:
            project.status["note"] = NOT_READY
        if not project.disabled:
            await _save(pool, project)
        for key in ("listed", "due", "scored", "late", "errors"):
            summary[key] += project.status["issues_listed" if key == "listed" else key]
    summary["projects"] = len(projects)


@contextlib.asynccontextmanager
async def clients(settings: Settings) -> AsyncIterator[tuple[httpx.AsyncClient, Decider]]:
    """The GitHub client and the decider of a scoring run (the loop, or one worker pass)."""
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as http, \
            httpx.AsyncClient(timeout=DECIDER_TIMEOUT) as decider_http:
        yield http, Decider(settings.decider_url or "", decider_http, model=settings.decider_model,
                            timeout=DECIDER_TIMEOUT)


async def run_scorer(pool: ConnectionPool, registry: Registry, settings: Settings) -> None:
    """The scoring loop: `jobs.score_pass` (the job lock, `score_due`, its log lines), then the next pass after
       `score_interval`, or `score_retry` while the decider isn't ready."""
    from . import jobs  # jobs imports this module
    async with clients(settings) as (http, decider):
        while True:
            summary = await jobs.score_pass(pool, registry, settings, decider, http)
            await asyncio.sleep(settings.score_retry if summary and summary.get("retry") else settings.score_interval)
