"""Central AgentFinOps service: the sync API clients push to, and the usage dashboard.

Run with `uvicorn app.main:app` from the server/ folder (see the README for the environment variables)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import math
import re
import threading
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates

from . import activity, estimates, jobs, queries, repos, secrets, trainer, views
from .auth import (LOGIN_MAX_DELAY_SECONDS, SESSION_COOKIE, client_ip, login_delay, make_session, safe_next,
                   session_key, valid_session, wait_text)
from .config import Settings, dashboard_shaped, key_hash, key_id, new_api_key
from .db import init_schema, make_pool
from .models import SyncRequest, SyncResponse
from .providers import Registry, default_registry
from .providers.github import GitHub
from .sync import ClientKeyMismatch, KeyRevoked, UnknownSession, ingest
from .scorer import run_scorer
from .trainer import run_trainer
from .validator import run_validator

log = logging.getLogger("ticket_tracker")
auth_log = logging.getLogger("ticket_tracker.auth")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
JOB_JOIN_SECONDS = 30  # how long shutdown waits, in all, for in-process background jobs before closing the pool


def configure_logging(level: str) -> None:
    """Sends the app's own loggers (`ticket_tracker.*`) to stderr at `level`. uvicorn only sets up its own loggers,
       so without this the scorer's and validator's INFO lines go nowhere. The root and uvicorn loggers are left
       alone, and a repeated call (one per `create_app`) only updates the level."""
    log.setLevel(level)
    if not any(getattr(h, "ticket_tracker", False) for h in log.handlers):
        handler = logging.StreamHandler()  # sys.stderr
        handler.setFormatter(logging.Formatter(LOG_FORMAT, "%Y-%m-%d %H:%M:%S"))
        handler.ticket_tracker = True  # type: ignore[attr-defined]
        log.addHandler(handler)


def fmt_tokens(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def duration(seconds) -> str:
    """Session time as hours and minutes: 3900 -> "1h 05m", 2700 -> "45m", under a minute "<1m", None "—"."""
    if seconds is None:
        return "—"
    hours, minutes = divmod(max(int(seconds), 0) // 60, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m" if minutes else "<1m"


SOURCE_TERMS = re.compile(r"\bdecider(?: guess)?\b")


def source_label(source: str | None) -> str | None:
    """An estimate source as the pages show it: "decider guess"/"decider" -> "AI estimate", "(pooled)" ->
       "(all projects)", "(project · <model>)" -> "(this repo · <model>)". Display only; the JSON API keeps the
       stored strings."""
    if not source:
        return source
    return (SOURCE_TERMS.sub("AI estimate", source).replace("(pooled)", "(all projects)")
            .replace("(project · ", "(this repo · "))


def error_pct(error: float) -> str:
    """A model error (median |log(expected / actual)|) as the typical miss: 0.25 -> "±28 %"."""
    return f"±{round((math.exp(error) - 1) * 100)} %"


# What a scope's classifier has to beat, per kind (the baseline estimate), as the settings pages name it.
SHADOW_BASELINE = {"tokens": "history/AI estimate", "review": "the AI estimate"}


def shadow_status(check: dict | None, window: int, kind: str) -> str:
    """A scope's stored shadow check of one kind (a `model_scopes` row, None before its first) as the settings pages
       say it; `window` is the current SHADOW_WINDOW."""
    if not check or not check["n"]:
        return "recording, no finished tickets yet"
    errors = (f"errors {error_pct(check['error_classifier'])} vs {error_pct(check['error_baseline'])}, "
              f"closer on {round(check['win_share'] * 100)} %")
    if check["live"]:
        return f"live since {check['live_since'].strftime('%Y-%m-%d %H:%M UTC')} ({errors})"
    if check["n"] < window:
        return f"recording, {check['n']} of {window} finished tickets"
    return f"recording, not ahead of {SHADOW_BASELINE.get(kind, SHADOW_BASELINE['tokens'])} ({errors})"


def model_groups(rows: list[dict], checks: list[dict], window: int, main_model: str | None = None,
                 pooled: bool = False) -> dict:
    """The settings pages' model list: `groups`, one per scope (a project's repo × model scopes by model name, or
       the pooled scope; the main model first), each with `agent_model`, `main` (the repo's main model), `status` ([(kind, text)] for the
       kinds with a current version) and `models` (its rows, newest first per kind); and `retired`: a project's
       stage 3 per-repo rows (agent_model None), no longer used."""
    by_scope: dict[str | None, list[dict]] = {}
    retired = []
    for row in rows:
        if row["agent_model"] is None and not pooled:
            retired.append(row)
        else:
            by_scope.setdefault(row["agent_model"], []).append(row)
    stored = {(c["agent_model"], c["kind"]): c for c in checks}
    groups = []
    for agent_model in sorted(by_scope, key=lambda m: (m != main_model, m or "")):  # the main model first
        models = by_scope[agent_model]
        kinds = [k for k in ("tokens", "review") if any(m["kind"] == k and m["active"] for m in models)]
        groups.append({"agent_model": agent_model, "main": agent_model is not None and agent_model == main_model,
                       "status": [(k, shadow_status(stored.get((agent_model, k)), window, k)) for k in kinds],
                       "models": models})
    return {"groups": groups, "retired": retired}


# What each token check covers, as the settings page names it.
TOKEN_PARTS = {"contents": "code (commits)", "issues": "issues", "pulls": "pull requests"}
# Messages a settings redirect can show, by key, so a URL can't put arbitrary text on the page.
FLASH = {
    "enabled": "Estimates enabled.",
    "disabled": "Estimates disabled; the clone was deleted, scores are kept.",
    "disabled-clone-kept": "Estimates disabled, but the clone couldn't be deleted (see the server log).",
    "disabled-clone-queued": "Estimates disabled; the clone will be deleted by the worker, scores are kept.",
    "token-saved": "Token saved.",
    "token-removed": "Token removed.",
    "budget-saved": "Budgeting saved.",
    "effort-saved": "Hours saved.",
    "admin-budget-saved": "Admin budget saved.",
    "admin-budget-cleared": "Admin budget cleared.",
    "admin-budget-none": "No admin budget to clear.",
    "retrain-queued": "Retraining queued; reload this page in a minute to see the outcome.",
    "logged-out": "Logged out.",
    "key-revoked": "Key revoked; its clients can now sync with another key.",
    "key-copied": "Key created; it is no longer shown.",
    "slice-moved": "Session moved; its usage now counts on the new ticket.",
    "slice-unmoved": "Session moved back to the ticket it was reported under.",
    "slice-wasted": "Session marked wasted; its tokens are left out of model training.",
    "slice-unwasted": "Session no longer marked wasted.",
}
# The same for redirects reporting a failure, shown as errors.
FLASH_ERRORS = {
    "retrain-failed": "Couldn't queue the retrain: the job queue is unreachable.",
    "key-unknown": "No such active dashboard key (already revoked, or an API_KEYS key, which only the env var removes).",
    "slice-unknown": "That session is no longer on that ticket (someone may have moved it); nothing was changed.",
    "slice-no-remote": "That session has no git remote yet, so it can't be corrected; nothing was changed.",
}
# A dashboard API key's name (docs/prd/api-credentials.md K2): shown on the dashboard and stored with each client.
KEY_NAME = re.compile(r"[A-Za-z0-9._@-]+")  # the length rule is KEY_NAME_MAX
KEY_NAME_MAX = 64
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")  # where a plain-http sync URL is fine
BUDGET_FIELDS = ("budget_model", "usd_per_mtok", "hourly_rate")
BUDGET_MAX = 10_000.0      # upper bound for the rate (USD per 1M tokens) and the hourly rate (USD)
BUDGET_MODEL_MAX = 200
HOURS_MAX = 1000.0         # upper bound for hand-entered hours
HOURS_TEXT = re.compile(r"-?\d+(\.\d+)?", re.ASCII)  # plain decimal; "-0" passes and is stored as 0
ADMIN_USD_MAX = 1e6        # upper bounds for an admin budget
ADMIN_TOKENS_MAX = 10**10
TOKENS_TEXT = re.compile(r"(\d+(?:\.\d+)?)([kKmM]?)", re.ASCII)  # 2000000, 2M, 1.5M, 500k


def key_name_error(name: str, taken) -> str | None:
    """Why `name` (already trimmed) can't name a new dashboard key, or None. `taken`: the names in use, casefolded
       (active dashboard keys and API_KEYS)."""
    if not name:
        return "Enter a name for the key."
    if len(name) > KEY_NAME_MAX:
        return f"The name must be at most {KEY_NAME_MAX} characters."
    if not KEY_NAME.fullmatch(name):
        return "The name may only use letters, digits and . _ @ -"
    if name.casefold() in taken:
        return "That name is already used by an active key."
    return None


TOKEN_UNITS = {"": 1, "k": 1_000, "m": 1_000_000}
ADMIN_BUDGET_FIELDS = ("budget_usd", "budget_tokens")


def fmt_number(v) -> str:
    """A stored number as it was typed: 90.0 -> "90", 4.5 -> "4.5"."""
    text = repr(float(v))
    return text[:-2] if text.endswith(".0") else text


def filter_fields(f: queries.Filters) -> dict[str, str]:
    """The filters as query/form fields: start and end always, project and agent only when set."""
    pairs = {"start": f.start, "end": f.end, "project": f.project_id, "agent": f.agent}
    return {k: str(v) for k, v in pairs.items() if v is not None}


def filter_query(f: queries.Filters) -> str:
    """The filters as a query string for links that keep them (project and agent only when set)."""
    return urlencode(filter_fields(f))


def form_filters(data: dict[str, str]) -> queries.Filters:
    """The filters a ticket-page form carries in hidden fields; values that don't parse fall back to the defaults
       (a form post has no page to show a 422 on)."""
    try:
        return queries.Filters.parse(*((data.get(k) or "").strip() for k in ("start", "end", "project", "agent")))
    except ValueError:
        return queries.Filters.parse()


METER_WARN = 0.8  # a budget meter turns --warn at 80 % of the limit, --bad over 100 %


def budget_meters(in_force: dict | None, lifetime: dict) -> list[dict]:
    """One meter per limit of the budget in force, against the ticket's lifetime spend: kind (usd / tokens),
       spent, limit, max (the larger of limit and spent), low / high (80 % and 100 % of the limit, for <meter>),
       pct (rounded) and level ("", warn or bad)."""
    meters = []
    for kind, key, spent in (("usd", "budget_usd", lifetime["cost"]), ("tokens", "budget_tokens", lifetime["tokens"])):
        limit = (in_force or {}).get(key)
        if not limit:  # None = no limit of that kind; stored limits are > 0
            continue
        ratio = spent / limit
        # Over the limit, max grows to the spend: the value then lies past `high` (the red region) instead of
        # being clamped to max, where the browser would draw it at "high" as well.
        meters.append({"kind": kind, "spent": spent, "limit": limit, "max": max(limit, spent),
                       "low": round(limit * METER_WARN, 6), "high": limit, "pct": round(ratio * 100),
                       "level": "bad" if ratio > 1 else "warn" if ratio >= METER_WARN else ""})
    return meters


def usd(v) -> str:
    return f"${float(v or 0):,.2f}"


# The trends page's charts: metric -> (name in the aria-label summary, how a value reads there).
TREND_METRICS = {
    "turns": ("turns", lambda v: fmt_number(round(v, 1))),
    "tokens": ("tokens", fmt_tokens),
    "sessions": ("sessions", lambda v: fmt_number(round(v, 1))),
    "hours": ("session time", lambda v: duration(round(v * 3600))),
}


TREND_MAX_DAYS = 5 * 366  # the trends page draws one point per week; longer ranges are refused


def trend_chart(rows: list[dict], start: date, end: date) -> dict:
    """Chart data for `queries.ticket_trends` rows: `weeks` (ISO Mondays, every week from start's Monday to end)
       and per metric `p50` / `p75` lists aligned with them (None where no ticket finished: a gap, not a zero) plus
       an aria-label `summary` comparing the first and last week with data."""
    by_week = {r["week"]: r for r in rows}
    first = start - timedelta(days=start.weekday())
    # Counted, not stepped, so a range ending in date.max's week never adds a week past it.
    weeks = [first + timedelta(weeks=i) for i in range((end - first).days // 7 + 1)] if end >= first else []
    series = {}
    for metric, (name, fmt) in TREND_METRICS.items():
        def value(row, q):
            v = row[f"{metric}_{q}"] if row else None
            if v is None:
                return None
            return int(round(v)) if metric == "tokens" else round(float(v), 2)
        p50 = [value(by_week.get(w), "p50") for w in weeks]
        seen = [(w, by_week[w][f"{metric}_p50"]) for w in weeks if w in by_week]
        summary = f"Median {name} per finished ticket by week"
        if len(seen) == 1:
            summary += f"; week of {seen[0][0]} {fmt(seen[0][1])}"
        elif seen:
            (first, a), (last, b) = seen[0], seen[-1]
            summary += f"; first week ({first}) {fmt(a)}, last week ({last}) {fmt(b)}"
        series[metric] = {"p50": p50, "p75": [value(by_week.get(w), "p75") for w in weeks], "summary": summary}
    return {"weeks": [w.isoformat() for w in weeks], "series": series}


def _count(n: int, noun: str, plural: str | None = None) -> str:
    return f"{n} {noun if n == 1 else plural or noun + 's'}"


def flow_summary(flow: dict) -> str:
    """The activity flow canvas's aria-label: the period, how many people, agents, models and tickets (the
       `(no ticket)` node is "work without a ticket", not a ticket), and the person -> ticket path with the most
       tokens (summed over every bucket, agent and model)."""
    tickets = sum(t["ticket_id"] is not None for t in flow["tickets"])
    untracked = len(flow["tickets"]) > tickets
    work = " and ".join(([_count(tickets, "ticket")] if tickets or not untracked else [])
                        + (["work without a ticket"] if untracked else []))
    text = (f"Activity flow, {flow['start']} to {flow['end']}: {_count(len(flow['people']), 'person', 'people')}, "
            f"{_count(len(flow['agents']), 'agent')}, {_count(len(flow['models']), 'model')}, {work}")
    paths: dict[tuple[int, int], int] = {}
    for _, person, _, _, ticket, tokens, *_ in flow["events"]:
        paths[person, ticket] = paths.get((person, ticket), 0) + tokens
    if not paths:
        return text
    # most tokens first; ties go to the earlier (bigger) nodes
    (person, ticket), tokens = min(paths.items(), key=lambda kv: (-kv[1], kv[0]))
    return (f"{text}; biggest path {flow['people'][person]['label']} → {flow['tickets'][ticket]['label']}, "
            f"{fmt_tokens(tokens)} tokens")


def flow_view(flow: dict, f: queries.Filters) -> dict:
    """`activity.graph()` output as the dashboard embeds it: each ticket node gets `url` (its ticket page, keeping
       the filters; None for "(no ticket)") and the whole gets `summary` (the canvas's aria-label)."""
    query = filter_query(f)
    tickets = [{**t, "url": None if t["ticket_id"] is None else f"/tickets/{t['ticket_id']}?{query}"}
               for t in flow["tickets"]]
    return {**flow, "tickets": tickets, "summary": flow_summary(flow)}


TEMPLATE_FILTERS = {"tokens": fmt_tokens, "usd": usd, "number": fmt_number, "source_label": source_label,
                    "error_pct": error_pct, "duration": duration, "query": filter_query, "filter_fields": filter_fields}


class FieldError(ValueError):
    """A form value the parser rejected, naming its field, so the page can mark that input (None: the whole
       form, e.g. "enter at least one")."""

    def __init__(self, message: str, field: str | None):
        super().__init__(message)
        self.field = field


def parse_rate(raw: str | None, label: str) -> float | None:
    """A budgeting amount from a form field: None when blank, else finite, > 0 and <= BUDGET_MAX."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{label} must be a number.") from None
    if not math.isfinite(value) or not 0 < value <= BUDGET_MAX:
        raise ValueError(f"{label} must be more than 0 and at most {BUDGET_MAX:,.0f}.")
    return value


def parse_hours(raw: str | None, label: str, field: str) -> float | None:
    """Hand-entered hours from the form field `field`: None when blank, else a plain ASCII decimal (no exponent,
       underscore or other digits) from 0 to HOURS_MAX; -0 becomes 0. Raises FieldError."""
    raw = (raw or "").strip()
    if not raw:
        return None
    value = float(raw) if HOURS_TEXT.fullmatch(raw) else math.nan
    if not 0 <= value <= HOURS_MAX:  # also false for NaN
        raise FieldError(f"{label} must be a number from 0 to {HOURS_MAX:,.0f}.", field)
    return value + 0.0  # -0.0 + 0.0 == 0.0


SLICE_ID_MAX = 512  # a session id, as the sync API caps it


def parse_slice_key(data: dict[str, str]) -> tuple[str, str, int, int]:
    """(client_id, root session_id, reported from_ticket_id, current_ticket_id) from a ticket page's session form.
       Raises ValueError on a malformed field: the forms are the page's own, so it isn't a user error to show."""
    client_id = str(uuid.UUID(data.get("client_id") or ""))
    session_id = data.get("session_id") or ""
    if not 1 <= len(session_id) <= SLICE_ID_MAX:
        raise ValueError("bad session_id")
    ids = []
    for key in ("from_ticket_id", "current_ticket_id"):
        raw = data.get(key) or ""
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= queries.PG_INT_MAX:
            raise ValueError(f"bad {key}")
        ids.append(int(raw))
    return client_id, session_id, ids[0], ids[1]


def slice_key(client_id, session_id: str, from_ticket_id: int) -> str:
    """A slice's key as one string: the ticket page marks the row a 400 is about with it."""
    return f"{client_id}/{session_id}/{from_ticket_id}"


def parse_admin_budget(data: dict[str, str]) -> tuple[float | None, int | None]:
    """(USD, tokens) from the ticket page's budget form; a blank field is None (no limit of that kind), but not
       both. USD: finite, > 0 and <= ADMIN_USD_MAX. Tokens: a whole number, optionally with a k/M suffix, > 0 and
       <= ADMIN_TOKENS_MAX. Raises FieldError (field None when both are blank)."""
    usd_raw, tokens_raw = ((data.get(k) or "").strip() for k in ADMIN_BUDGET_FIELDS)
    if not usd_raw and not tokens_raw:
        raise FieldError("Enter a USD budget, a token budget or both.", None)
    usd = tokens = None
    if usd_raw:
        try:
            usd = float(usd_raw)
        except ValueError:
            usd = math.nan
        if not math.isfinite(usd) or not 0 < usd <= ADMIN_USD_MAX:
            raise FieldError(f"The USD budget must be more than 0 and at most {ADMIN_USD_MAX:,.0f}.",
                             "budget_usd")
    if tokens_raw:
        found = TOKENS_TEXT.fullmatch(tokens_raw)  # Decimal: 1.1M is exactly 1,100,000
        value = Decimal(found.group(1)) * TOKEN_UNITS[found.group(2).lower()] if found else None
        if value is None or value != value.to_integral_value() or not 0 < value <= ADMIN_TOKENS_MAX:
            raise FieldError(f"The token budget must be a whole number (2000000, 500k or 2M) more than 0 and at "
                             f"most {ADMIN_TOKENS_MAX:,}.", "budget_tokens")
        tokens = int(value)
    return usd, tokens


def form_values(stored: dict) -> dict[str, str]:
    """A budgeting form's field values: the model as stored, numbers as typed (`fmt_number`), unset as ""."""
    return {k: "" if stored.get(k) in (None, "") else stored[k] if k == "budget_model" else fmt_number(stored[k])
            for k in BUDGET_FIELDS}


def parse_budget(data: dict[str, str]) -> tuple[str | None, float | None, float | None]:
    """(model, USD per 1M tokens, hourly rate) from a budgeting form; blank fields are None. Raises FieldError."""
    model = (data.get("budget_model") or "").strip()
    if len(model) > BUDGET_MODEL_MAX:
        raise FieldError(f"The budget model can be at most {BUDGET_MODEL_MAX} characters.", "budget_model")
    rates = []
    for field, label in (("usd_per_mtok", "The rate"), ("hourly_rate", "The hourly rate")):
        try:
            rates.append(parse_rate(data.get(field), label))
        except ValueError as exc:
            raise FieldError(str(exc), field) from None
    return (model or None, *rates)


def same_origin(request: Request) -> None:
    """403 unless the Origin (or Referer) is the request's own origin: refuses cross-site form posts."""
    sent = request.headers.get("origin") or request.headers.get("referer")
    if origin(sent) != origin(str(request.url)):
        raise HTTPException(403, "cross-origin request refused")


def origin(url: str | None) -> str | None:
    """`scheme://host[:port]` of a URL, or None for anything else (including the literal `null` origin)."""
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme and parts.netloc else None


async def form(request: Request) -> dict[str, str]:
    """A urlencoded form body (last value wins), without needing python-multipart."""
    body = (await request.body()).decode("utf-8", "replace")
    return {k: v[-1] for k, v in parse_qs(body, keep_blank_values=True).items()}


def create_app(settings: Settings | None = None, registry: Registry | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)
    registry = registry or default_registry(settings)
    pool = make_pool(settings.database_url) if settings.database_url else None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if pool is None:
            raise RuntimeError("DATABASE_URL is not set")
        await asyncio.to_thread(pool.open, True, 30) # type: ignore
        await asyncio.to_thread(init_schema, pool)  # type: ignore[reportUnknownArgumentType]
        if not settings.api_keys:
            try:
                keyless = not await asyncio.to_thread(with_conn, queries.has_active_api_key)
            except Exception:  # only a warning depends on it: never a reason not to start
                log.exception("could not check for active dashboard keys")
                keyless = False
            if keyless:
                log.warning("API_KEYS is empty and there is no active dashboard key: every sync request will be rejected")
        tasks = []
        if not settings.worker_mode:  # in worker mode, the Celery worker and beat run the background jobs
            if settings.validate_interval > 0:
                tasks.append(asyncio.create_task(run_validator(pool, registry, settings.validate_interval,
                                                               settings.secret_key)))
            if settings.decider_url and settings.score_interval > 0:
                tasks.append(asyncio.create_task(run_scorer(pool, registry, settings)))
            if settings.train_check_seconds > 0:
                tasks.append(asyncio.create_task(run_trainer(pool, settings)))
        yield
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(join_jobs)
        await asyncio.to_thread(pool.close)

    def join_jobs() -> None:
        """Wait up to `JOB_JOIN_SECONDS` in all for the in-process jobs' threads, so a retrain isn't cut off by the
           pool closing under it. One still running then is left to fail (its scope shows "never reported back"
           after `queries.RETRAIN_STALE`)."""
        deadline = time.monotonic() + JOB_JOIN_SECONDS
        for thread in list(app.state.job_threads):
            thread.join(max(0.0, deadline - time.monotonic()))
        if running := [t.name for t in app.state.job_threads if t.is_alive()]:
            log.warning("closing the pool with background jobs still running: %s", ", ".join(running))

    app = FastAPI(title="AgentFinOps", lifespan=lifespan)
    app.state.pool, app.state.registry, app.state.settings = pool, registry, settings
    app.state.http_transport = None  # tests swap in an httpx.MockTransport for provider calls
    app.state.job_threads = set()     # the in-process jobs running, joined at shutdown

    def dispatch(name: str, *args) -> None:
        """Run job `name` in the background. Worker mode publishes the Celery task (`retrain`, `remove_clone`): a
           broker error is raised, after a few seconds, so call this in a thread. In-process mode runs
           `jobs.<name>(pool, settings, *args)` in a daemon thread, which logs a failure and is joined at shutdown
           (`join_jobs`); only `retrain` comes here, since disabling estimates deletes the clone in the request."""
        if settings.worker_mode:
            from . import worker  # lazily: worker imports configure_logging from this module
            getattr(worker, name).delay(*args)
            return

        def run():
            try:
                getattr(jobs, name)(pool, settings, *args)
            except Exception:
                log.exception("background job %s%s failed", name, args)
            finally:
                app.state.job_threads.discard(threading.current_thread())

        thread = threading.Thread(target=run, name=f"job-{name}{args}", daemon=True)
        app.state.job_threads.add(thread)
        thread.start()

    app.state.dispatch = dispatch  # the routes call it through app.state, so tests can swap it
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    templates.env.filters.update(TEMPLATE_FILTERS)

    def db():
        if pool is None:
            raise HTTPException(503, "database is not configured")
        with pool.connection() as conn:
            yield conn

    def with_conn(fn, *args):
        """`fn(conn, *args)` on a pooled connection held only for the call (committed on success)."""
        if pool is None:
            raise HTTPException(503, "database is not configured")
        with pool.connection() as conn:
            return fn(conn, *args)

    def client_key(creds: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
        """(name, fingerprint) of the API key the request was made with: an `API_KEYS` key (constant-time compare)
           or an active dashboard key (looked up by hash on a short pooled connection; sync, so it runs in the
           threadpool). A database error refuses the request with 503 (fail closed), as `login_guard` does."""
        if creds:
            for key, name in settings.api_keys.items():
                if hmac.compare_digest(creds.credentials.encode(), key.encode()):
                    return name, key_id(key)
            if pool is not None and dashboard_shaped(creds.credentials):
                try:
                    found = with_conn(queries.api_key_by_hash, key_hash(creds.credentials))
                except Exception:
                    auth_log.exception("API key check unavailable")  # never the key itself
                    raise HTTPException(503, "API key check unavailable") from None
                if found:
                    return found
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"})

    signing_key = session_key(settings)
    basic = HTTPBasic(auto_error=False)

    async def basic_creds(request: Request) -> HTTPBasicCredentials | None:
        """Basic credentials, or None when missing or malformed (HTTPBasic raises a 401 challenge on a malformed
           header even with auto_error=False, which would bring the browser's dialog back over a valid cookie)."""
        try:
            return await basic(request)
        except HTTPException:
            return None

    def right_login(user: str, password: str) -> bool:
        """The dashboard account's credentials, compared in constant time; both compares always run, so a wrong
           user name takes as long as a wrong password."""
        user_ok = hmac.compare_digest(user.encode(), (settings.dashboard_user or "").encode())
        password_ok = hmac.compare_digest(password.encode(), (settings.dashboard_password or "").encode())
        return user_ok and password_ok

    def login_guard(ip: str, user: str, password: str) -> tuple[bool, int | None]:
        """A credential attempt (form or basic auth) under the per-IP failed-login delay (R1-R4, R8, R9): (right?,
           None), or (False, seconds to wait) while the IP is throttled, without checking the credentials or
           counting the attempt. Blocking: async code calls it in a thread. No database, no throttling; a database
           error refuses the attempt with 503 (fail closed)."""
        if pool is None:
            return right_login(user, password), None
        try:
            with pool.connection() as conn:  # one transaction: the IP's lock is held until the outcome is stored
                queries.lock_login_ip(conn, ip)
                wait = queries.login_wait(conn, ip)
                if wait:
                    return False, wait
                if right_login(user, password):
                    queries.clear_login_failures(conn, ip)
                    return True, None
                failures, delay = queries.record_login_failure(conn, ip)
        except Exception:
            auth_log.exception("failed-login check unavailable for %s", ip)
            raise HTTPException(503, "login check unavailable") from None
        if delay >= LOGIN_MAX_DELAY_SECONDS > login_delay(failures - 1):
            auth_log.warning("login throttled at the cap for %s", ip)  # the IP only, never the user or password
        return False, None

    def authenticated(request: Request, creds: HTTPBasicCredentials | None = Depends(basic_creds)) -> str | None:
        """"cookie" or "basic" for a logged-in request, else None (always None without DASHBOARD_PASSWORD);
           recorded on `request.state.auth` for the templates. A valid cookie never touches the failed-login table
           (R5); basic credentials go through `login_guard`, with 429 while the IP is throttled (R3)."""
        request.state.auth = None
        if not settings.dashboard_password:
            return None
        if valid_session(signing_key, request.cookies.get(SESSION_COOKIE), time.time()):
            request.state.auth = "cookie"
        elif creds:
            ok, wait = login_guard(client_ip(request.client), creds.username, creds.password)
            if wait:
                raise HTTPException(429, "too many failed logins", headers={"Retry-After": str(wait)})
            if ok:
                request.state.auth = "basic"
        return request.state.auth

    def viewer(request: Request, auth: str | None = Depends(authenticated)) -> None:
        """HTML pages: without a login, a redirect to the login form (no basic-auth challenge, A1)."""
        if settings.dashboard_password and auth is None:
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise HTTPException(303, "login required", headers={"Location": "/login?" + urlencode({"next": target})})

    def api_viewer(auth: str | None = Depends(authenticated)) -> None:
        """The JSON API: without a login, 401 with a basic-auth challenge (A2)."""
        if settings.dashboard_password and auth is None:
            raise HTTPException(401, "login required", headers={"WWW-Authenticate": 'Basic realm="ticket-tracker"'})

    def editor(request: Request, auth: str | None = Depends(authenticated)) -> None:
        """Settings writes: need DASHBOARD_PASSWORD and its login (cookie or basic), and a same-origin request,
           since the browser resends both on cross-site form posts."""
        if not settings.dashboard_password:
            raise HTTPException(403, "settings are read-only: DASHBOARD_PASSWORD is not set")
        if auth is None:
            raise HTTPException(401, "login required")
        same_origin(request)

    def login_page(request: Request, next_path: str, user: str = "", message: str | None = None,
                   error: str | None = None, status: int = 200):
        request.state.auth = None  # the topbar shows no logout here
        return templates.TemplateResponse(request, "login.html", {
            "next": next_path, "user": user, "message": message, "error": error}, status_code=status)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "", msg: str = ""):
        """The login form (L1); without a password there is nothing to log in to (L6), and a valid cookie skips it
           (L7)."""
        if not settings.dashboard_password:
            return RedirectResponse("/", status_code=303)
        if valid_session(signing_key, request.cookies.get(SESSION_COOKIE), time.time()):
            return RedirectResponse(safe_next(next), status_code=303)
        return login_page(request, next, message=FLASH.get(msg))

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        """Right credentials set the browser-session cookie and go to `next` (L2, S3); wrong ones re-render the
           form with one generic error (L3), and a throttled IP gets the form back with 429 (R3). Same-origin only,
           so another site can't log a browser in (L5)."""
        if not settings.dashboard_password:
            return RedirectResponse("/", status_code=303)
        same_origin(request)
        data = await form(request)
        user, next_path = data.get("user", ""), data.get("next", "")
        ok, wait = await asyncio.to_thread(login_guard, client_ip(request.client), user, data.get("password", ""))
        if wait:
            return login_page(request, next_path, user=user, status=429,
                              error=f"too many failed logins; try again in {wait_text(wait)}")
        if not ok:
            return login_page(request, next_path, user=user, error="wrong user or password", status=401)
        resp = RedirectResponse(safe_next(next_path), status_code=303)
        # No max_age / expires: the cookie ends with the browser session (the signature also caps it at 7 days).
        resp.set_cookie(SESSION_COOKIE, make_session(signing_key, time.time()), path="/", httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")
        return resp

    @app.post("/logout")
    def logout(request: Request):
        """Clears the cookie (O1). POST only, same-origin, so a link on another site can't log anyone out (O3)."""
        same_origin(request)
        resp = RedirectResponse("/login?msg=logged-out", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=request.url.scheme == "https")
        return resp

    def filters(start: str = "", end: str = "", project: str = "", agent: str = "") -> queries.Filters:
        try:
            return queries.Filters.parse(start, end, project, agent)
        except ValueError:
            raise HTTPException(422, "start/end must be YYYY-MM-DD and project a number") from None

    def trend_filters(start: str = "", end: str = "", project: str = "") -> queries.Filters:
        """The trends page's finish-date range (default the last 12 weeks) and project; no agent filter."""
        try:
            f = queries.Filters.parse(start, end, project, "", days=84)
        except ValueError:
            raise HTTPException(422, "start/end must be YYYY-MM-DD and project a number") from None
        if (f.end - f.start).days > TREND_MAX_DAYS:
            raise HTTPException(422, f"the range can span at most {TREND_MAX_DAYS} days")
        return f

    @app.post("/api/v1/sync", response_model=SyncResponse)
    def sync(req: SyncRequest, key: tuple[str, str] = Depends(client_key), conn=Depends(db)):
        try:
            return ingest(conn, req, key, [key_id(k) for k in settings.api_keys], registry, settings)
        except ClientKeyMismatch:
            raise HTTPException(403, "this client_id is registered with a different API key") from None
        except UnknownSession as exc:
            raise HTTPException(422, f"budget event for unknown session {exc}") from None
        except KeyRevoked:
            raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"}) from None

    @app.get("/api/v1/summary")
    def summary(_: None = Depends(api_viewer), f: queries.Filters = Depends(filters), conn=Depends(db)):
        return {"start": f.start, "end": f.end, "totals": queries.totals(conn, f),
                "tickets": queries.by_ticket(conn, f)}

    @app.get("/api/v1/estimates")
    def estimates_api(repo: str, ticket: str = "", _: None = Depends(api_viewer), conn=Depends(db)):
        """Estimates for a repo's open issues, or for one ticket (`42` / `#42`, normalized by the provider). The
           repo matches case-insensitively; a name under several providers resolves to the GitHub project."""
        if not repo.strip():
            raise HTTPException(422, "repo is required (owner/name)")
        project = queries.project_by_repo(conn, repo)
        if not project:
            raise HTTPException(404, "unknown repo")
        if not ticket.strip():
            return views.api_project(conn, settings, project)
        key = registry.get(project["provider"]).normalize(ticket)
        ticket_id = queries.ticket_id_by_key(conn, project["project_id"], key)
        if ticket_id is None:
            raise HTTPException(404, "unknown ticket")
        return views.api_ticket(conn, settings, project, ticket_id)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, _: None = Depends(viewer), f: queries.Filters = Depends(filters),
                  conn=Depends(db)):
        rows = queries.by_ticket(conn, f)
        groups: dict[int, list[dict]] = {}  # by project id (two providers can share a repo name), in query order
        for r in rows:
            r["estimable"] = estimable(r)  # the group row links estimates only for GitHub projects
            groups.setdefault(r["project_id"], []).append(r)
        top = sorted(rows, key=lambda r: r["cost"], reverse=True)[:15]
        chart = {"labels": [f"{r['repo']} {r['ticket'] or '(no ticket)'}" for r in top],
                 "cost": [round(r["cost"], 4) for r in top],
                 "tokens": [r["tokens"] for r in top]}
        if top:
            chart["summary"] = (f"Estimated cost by ticket, top {len(top)}; highest: {chart['labels'][0]} "
                                f"at {usd(top[0]['cost'])}")
        flow = flow_view(activity.graph(queries.activity(conn, f), f.start, f.end), f) if rows else None
        return templates.TemplateResponse(request, "dashboard.html", {
            "f": f, "totals": queries.totals(conn, f), "rows": rows, "groups": list(groups.values()), "chart": chart,
            "flow": flow, "projects": queries.projects(conn), "agents": queries.agents(conn)})

    @app.get("/trends", response_class=HTMLResponse)
    def trends(request: Request, _: None = Depends(viewer), f: queries.Filters = Depends(trend_filters),
               conn=Depends(db)):
        rows = queries.ticket_trends(conn, f)
        return templates.TemplateResponse(request, "trends.html", {
            "f": f, "rows": rows, "summary": queries.trend_summary(conn, f), "chart": trend_chart(rows, f.start, f.end),
            "projects": queries.projects(conn)})

    def known_ticket(conn, ticket_id: int) -> dict:
        ticket = queries.ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(404, "no such ticket")
        return ticket

    def ticket_context(conn, ticket: dict, f: queries.Filters) -> dict:
        """The ticket page: the summary (`lifetime` spend, all time, and `meters` against the budget in force),
           the usage breakdown for the date range, the estimate and the budget."""
        ticket_id = ticket["ticket_id"]
        budget = queries.ticket_budget(conn, ticket_id)
        lifetime = queries.ticket_lifetime(conn, ticket_id)
        slices, slices_total = queries.slices(conn, ticket_id)
        return {"f": f, "ticket": ticket, "est": views.ticket_estimate(conn, settings, ticket_id),
                "budget": budget, "lifetime": lifetime, "meters": budget_meters(budget["in_force"], lifetime),
                "budget_history": queries.budget_history(conn, ticket_id),
                "slices": slices, "slices_total": slices_total, "moved_away": queries.moved_away(conn, ticket_id),
                **queries.ticket_breakdown(conn, ticket_id, f)}

    def ticket_view(request: Request, context: dict, message: str | None = None, error: str | None = None,
                    status: int = 200, invalid: str | None = None, invalid_field: str | None = None):
        """`invalid`: the form a 400 is about ("budget", "effort" or "slice"), `invalid_field` as in
           `global_page` (for "slice", the row's `slice_key`)."""
        return templates.TemplateResponse(request, "ticket.html", {
            **context, "message": message, "error": error, "can_edit": bool(settings.dashboard_password),
            "invalid": invalid, "invalid_field": invalid_field}, status_code=status)

    def ticket_done(ticket_id: int, flash: str, f: queries.Filters) -> RedirectResponse:
        """A ticket-page save: back to the page with its flash, keeping the date range the form carried."""
        return RedirectResponse(f"/tickets/{ticket_id}?msg={flash}&{filter_query(f)}", status_code=303)

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_page(request: Request, ticket_id: int, msg: str = "", _: None = Depends(viewer),
                    f: queries.Filters = Depends(filters), conn=Depends(db)):
        message, error = flash(msg)
        return ticket_view(request, ticket_context(conn, known_ticket(conn, ticket_id), f), message=message,
                           error=error)

    @app.post("/tickets/{ticket_id}/effort", response_class=HTMLResponse)
    async def set_effort(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        ticket = await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        f = form_filters(data)
        try:
            review = parse_hours(data.get("review_hours"), "Actual review hours", "review_hours")
            by_hand = parse_hours(data.get("by_hand_hours"), "Hours by hand", "by_hand_hours")
        except FieldError as exc:
            context = await asyncio.to_thread(ticket_context, conn, ticket, f)
            context["effort_form"] = {k: data.get(k, "") for k in ("review_hours", "by_hand_hours")}
            return ticket_view(request, context, error=str(exc), status=400, invalid="effort",
                               invalid_field=exc.field)
        await asyncio.to_thread(queries.set_ticket_effort, conn, ticket_id, review, by_hand)
        await asyncio.to_thread(conn.commit)
        return ticket_done(ticket_id, "effort-saved", f)

    # Admin budgets (stage 5): locked on every client, which picks them up at its next sync.
    @app.post("/tickets/{ticket_id}/budget", response_class=HTMLResponse)
    async def set_admin_budget(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        ticket = await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        f = form_filters(data)
        try:
            usd, tokens = parse_admin_budget(data)
        except FieldError as exc:
            context = await asyncio.to_thread(ticket_context, conn, ticket, f)
            context["budget_form"] = {k: data.get(k, "") for k in ADMIN_BUDGET_FIELDS}
            return ticket_view(request, context, error=str(exc), status=400, invalid="budget",
                               invalid_field=exc.field)
        await asyncio.to_thread(queries.set_admin_budget, conn, ticket_id, usd, tokens, settings.dashboard_user)
        await asyncio.to_thread(conn.commit)
        return ticket_done(ticket_id, "admin-budget-saved", f)

    @app.post("/tickets/{ticket_id}/budget/clear", response_class=HTMLResponse)
    async def clear_admin_budget(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        await asyncio.to_thread(known_ticket, conn, ticket_id)
        f = form_filters(await form(request))
        cleared = await asyncio.to_thread(queries.clear_admin_budget, conn, ticket_id, settings.dashboard_user)
        await asyncio.to_thread(conn.commit)
        return ticket_done(ticket_id, "admin-budget-cleared" if cleared else "admin-budget-none", f)

    # Session corrections (docs/prd/session-corrections.md): reassign a slice, or mark it wasted. Both are
    # reversible, so plain forms; a refusal writes nothing (not even the target ticket) and says why in a flash.
    def slice_form(data: dict[str, str]) -> tuple[str, str, int, int]:
        try:
            return parse_slice_key(data)
        except ValueError:
            raise HTTPException(400, "malformed session key") from None

    def correct(conn, ticket_id: int, f: queries.Filters, key: tuple[str, str, int, int], done: str,
                to_ticket: str | None = None, **change) -> RedirectResponse:
        """Applies one correction (`to_ticket`: the typed target name, resolved in the reported ticket's project
           with its provider's normalization, and created if missing; `change`: correct_slice's fields) and
           redirects to the ticket page with `done` on success, or with the reason nothing changed."""
        client_id, session_id, from_ticket_id, current = key
        # Before ensure_ticket locks the target row: a sync takes this lock first and then upserts tickets, so the
        # other order could deadlock with it (correct_slice takes it again; it's re-entrant).
        queries.lock_client_corrections(conn, client_id)
        reported = queries.ticket(conn, from_ticket_id)
        status = "unknown"
        if reported:
            if to_ticket is not None:
                name = (to_ticket if to_ticket == queries.NO_TICKET
                        else registry.get(reported["provider"]).normalize(to_ticket))
                change["to_ticket_id"] = queries.ensure_ticket(conn, reported["project_id"], name)["ticket_id"]
            status = queries.correct_slice(conn, client_id, session_id, from_ticket_id, **change,
                                           set_by=settings.dashboard_user, current_ticket_id=current)
        if status != "ok":
            conn.rollback()
            return ticket_done(ticket_id, "slice-no-remote" if status == "no-remote" else "slice-unknown", f)
        conn.commit()
        if change.get("to_ticket_id") == from_ticket_id:
            done = "slice-unmoved"
        return ticket_done(ticket_id, done, f)

    @app.post("/tickets/{ticket_id}/slices/reassign", response_class=HTMLResponse)
    async def reassign_slice(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        ticket = await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        f = form_filters(data)
        key = slice_form(data)
        if data.get("undo") == "1":
            return await asyncio.to_thread(correct, conn, ticket_id, f, key, "slice-unmoved", to_ticket_id=key[2])
        raw = (data.get("ticket") or "").strip()
        if not raw or len(raw) > queries.TICKET_MAX:
            context = await asyncio.to_thread(ticket_context, conn, ticket, f)
            context["slice_form"] = {"ticket": data.get("ticket", "")}
            error = (f"Enter the ticket to move the session to (up to {queries.TICKET_MAX} characters)." if raw
                     else "Enter the ticket to move the session to.")
            return ticket_view(request, context, error=error, status=400, invalid="slice",
                               invalid_field=slice_key(*key[:3]))
        return await asyncio.to_thread(correct, conn, ticket_id, f, key, "slice-moved", raw)

    @app.post("/tickets/{ticket_id}/slices/wasted", response_class=HTMLResponse)
    async def waste_slice(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        f = form_filters(data)
        key = slice_form(data)
        if data.get("wasted") not in ("0", "1"):
            raise HTTPException(400, "wasted must be 1 or 0")
        wasted = data["wasted"] == "1"
        return await asyncio.to_thread(correct, conn, ticket_id, f, key,
                                       "slice-wasted" if wasted else "slice-unwasted", wasted=wasted)

    def estimable(project: dict) -> bool:
        return isinstance(registry.get(project["provider"]), GitHub)

    def settings_project(conn, project_id: int) -> dict:
        project = queries.project_settings(conn, project_id)
        if not project:
            raise HTTPException(404, "no such project")
        return project

    def global_budget(conn) -> dict:
        """The global budgeting form: stored values, the models seen in any project, their observed rates (the
           prefill map) and the rate that applies when the rate field is blank."""
        stored = queries.get_app_settings(conn)
        rate, source = estimates.pick_rate(None, None, None, queries.observed_rate(conn),
                                           settings.default_usd_per_mtok)
        values = form_values({k: stored.get(k) if k == "budget_model" else views.stored_number(stored.get(k))
                              for k in BUDGET_FIELDS})
        return {"action": "/settings", "models": queries.models_seen(conn),
                "rates": queries.observed_rates_by_model(conn), "values": values,
                "placeholders": {"budget_model": "none", "usd_per_mtok": f"{rate:.2f} ({source})",
                                 "hourly_rate": "not set"}}

    def project_budget(conn, project_id: int) -> dict:
        """A project's budgeting form. Blank fields inherit, so the placeholders show what applies instead."""
        own = queries.project_budgeting(conn, project_id) or {}
        glob = queries.get_app_settings(conn)
        inherited = views.rates_for(conn, settings, project_id, own=False)
        rate, rate_source = inherited["rate"], inherited["rate_source"]
        hourly, hourly_source = inherited["hourly"], inherited["hourly_source"]
        values = form_values(own)
        return {"action": f"/projects/{project_id}/settings/budget", "models": queries.models_seen(conn, project_id),
                "rates": queries.observed_rates_by_model(conn, project_id), "values": values,
                "placeholders": {
                    "budget_model": f"{glob['budget_model']} (global setting)" if glob.get("budget_model") else "none",
                    "usd_per_mtok": f"{rate:.2f} ({rate_source})",
                    "hourly_rate": f"{fmt_number(hourly)} ({hourly_source})" if hourly is not None else "not set"}}

    def models_view(conn, project_id: int | None) -> dict:
        """The model list of a project's settings page (its repo × model scopes and retired rows), or of /settings
           (project_id None: the pooled scope), as `model_groups`."""
        main_model = queries.main_model(conn, project_id) if project_id is not None else None
        return model_groups(queries.project_models(conn, project_id), queries.project_model_scopes(conn, project_id),
                            settings.shadow_window, main_model, pooled=project_id is None)

    def global_view(conn) -> dict:
        """What /settings shows besides its flash, for the GET and a 400 alike: the budgeting form, the pooled
           models and every project."""
        return {"budget": global_budget(conn), "models": models_view(conn, None),
                "retrain_outcome": queries.retrain_outcome(conn, None), "projects": project_links(conn)}

    def project_view(conn, project_id: int) -> dict:
        """What a project's settings page shows besides the project and its flash, for the GET and a 400 alike."""
        return {"budget": project_budget(conn, project_id), "models": models_view(conn, project_id),
                "retrain_outcome": queries.retrain_outcome(conn, project_id)}

    def global_page(request: Request, budget: dict, message: str | None = None, error: str | None = None,
                    status: int = 200, models: dict | None = None, invalid: str | None = None,
                    invalid_field: str | None = None, projects: list | None = None,
                    retrain_outcome: dict | None = None):
        """`invalid`: the form a 400 is about (its inputs get aria-invalid), `invalid_field` narrows it to one.
           `projects`: every project, with `estimable`, so idle ones still have a way to their settings.
           `retrain_outcome`: the pooled scope's `queries.retrain_outcome`."""
        return templates.TemplateResponse(request, "settings.html", {
            "budget": budget, "projects": projects or [], "message": message, "error": error, "can_edit": bool(settings.dashboard_password),
            "models": models, "retrain_action": "/settings/retrain", "retrain_outcome": retrain_outcome,
            "invalid": invalid, "invalid_field": invalid_field, "tab": "general"}, status_code=status)

    def flash(msg: str) -> tuple[str | None, str | None]:
        """(message, error) for a settings or ticket page's `msg`: fixed texts, so a URL can't put arbitrary text on the page."""
        return FLASH.get(msg), FLASH_ERRORS.get(msg)

    @app.get("/settings", response_class=HTMLResponse)
    def global_settings(request: Request, msg: str = "", _: None = Depends(viewer), conn=Depends(db)):
        message, error = flash(msg)
        return global_page(request, **global_view(conn), message=message, error=error)

    def credentials_view(conn) -> dict:
        """The credentials tab's tables: `keys` (API_KEYS keys, then dashboard keys; active ones first) with their
           `source`, client count and last use, and `clients` with `key_status`: active (an API_KEYS key or an active
           dashboard key), revoked (a revoked dashboard key), removed (neither) or None (never bound)."""
        clients = queries.clients(conn)
        counts: dict[str, int] = {}
        last: dict = {}
        for c in clients:
            kid = c["api_key_id"]
            counts[kid] = counts.get(kid, 0) + 1
            last[kid] = max(last[kid], c["last_seen"]) if kid in last else c["last_seen"]
        env = [{"key_id": key_id(key), "name": name, "source": "API_KEYS", "created_at": None, "created_by": None,
                "revoked_at": None, "clients": counts.get(key_id(key), 0), "last_used": last.get(key_id(key))}
               for key, name in sorted(settings.api_keys.items(), key=lambda kv: kv[1].casefold())]
        dashboard = [{**r, "source": "dashboard", "clients": counts.get(r["key_id"], 0), "last_used": last.get(r["key_id"])}
                     for r in queries.api_keys(conn)]
        keys = sorted(env + dashboard, key=lambda k: k["revoked_at"] is not None)
        active = {k["key_id"] for k in keys if k["revoked_at"] is None}
        known = {k["key_id"] for k in keys}

        def status(kid):
            if kid is None:
                return None
            return "active" if kid in active else "revoked" if kid in known else "removed"

        return {"keys": keys, "clients": [{**c, "key_status": status(c["api_key_id"])} for c in clients]}

    def credentials_page(request: Request, view: dict, message: str | None = None, error: str | None = None,
                         status: int = 200, new_key: str | None = None, new_name: str | None = None, name: str = "",
                         invalid: bool = False):
        """The credentials tab. `new_key`: the key just created, shown this once with its client setup; `name` and
           `invalid`: the create form's value and whether the 400 is about it."""
        return templates.TemplateResponse(request, "credentials.html", {
            **view, "message": message, "error": error, "can_edit": bool(settings.dashboard_password),
            "new_key": new_key, "new_name": new_name, "name": name, "invalid": invalid, "tab": "credentials",
            "sync_url": str(request.base_url).rstrip("/"),
            "sync_url_insecure": request.url.scheme == "http" and request.url.hostname not in LOCAL_HOSTS},
            status_code=status)

    @app.get("/settings/credentials", response_class=HTMLResponse)
    def credentials(request: Request, msg: str = "", _: None = Depends(viewer), conn=Depends(db)):
        message, error = flash(msg)
        return credentials_page(request, credentials_view(conn), message=message, error=error)

    @app.post("/settings/credentials", response_class=HTMLResponse)
    async def create_credential(request: Request, _: None = Depends(editor), conn=Depends(db)):
        """K2/K3: a 200 page showing the new key once (not a redirect, so it is in no URL or history), never cached."""
        name = (await form(request)).get("name", "").strip()

        def create() -> tuple[str | None, str | None]:
            taken = {n.casefold() for n in settings.api_keys.values()}
            taken |= {n.casefold() for n in queries.active_api_key_names(conn)}
            error = key_name_error(name, taken)
            if error:
                return None, error
            key = new_api_key()
            try:
                queries.create_api_key(conn, name, key, settings.dashboard_user)
                conn.commit()
            except psycopg.errors.UniqueViolation as exc:  # created meanwhile: the unique index on active names
                conn.rollback()
                if exc.diag.constraint_name != "api_keys_active_name":
                    raise
                return None, "That name is already used by an active key."
            return key, None

        key, error = await asyncio.to_thread(create)
        view = await asyncio.to_thread(credentials_view, conn)
        if error:
            return credentials_page(request, view, error=error, status=400, name=name, invalid=True)
        resp = credentials_page(request, view, message=f"Key {name} created.", new_key=key, new_name=name)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/settings/credentials/{kid}/revoke", response_class=HTMLResponse)
    async def revoke_credential(kid: str, _: None = Depends(editor), conn=Depends(db)):
        def revoke() -> bool:
            done = queries.revoke_api_key(conn, kid)
            conn.commit()
            return done

        msg = "key-revoked" if await asyncio.to_thread(revoke) else "key-unknown"
        return RedirectResponse(f"/settings/credentials?msg={msg}", status_code=303)

    def project_links(conn) -> list[dict]:
        return [{**p, "estimable": estimable(p)} for p in queries.projects(conn)]

    async def retrain(project_id: int | None) -> str:
        """"Retrain now" for one scope (None = pooled): marks it queued (committed), then runs the `retrain` job in
           the background. Returns the settings page's `msg`: `retrain-queued`, or `retrain-failed` when the job
           couldn't be queued (the mark is undone, so the page doesn't say "queued")."""
        queued = await asyncio.to_thread(with_conn, queries.queue_retrain, project_id)
        try:
            await asyncio.to_thread(app.state.dispatch, "retrain", project_id)
        except Exception:  # kombu's OperationalError: the broker is unreachable
            log.exception("could not queue the retrain of the %s models", trainer.scope_name(project_id))
            await asyncio.to_thread(with_conn, queries.unqueue_retrain, project_id, queued)
            return "retrain-failed"
        return "retrain-queued"

    # No `db` dependency: publishing to an unreachable broker takes seconds. The job stores its outcome, which the
    # settings page shows, so reloading it doesn't train again.
    @app.post("/settings/retrain", response_class=HTMLResponse)
    async def retrain_pooled(_: None = Depends(editor)):
        return RedirectResponse(f"/settings?msg={await retrain(None)}", status_code=303)

    @app.post("/settings", response_class=HTMLResponse)
    async def save_global_settings(request: Request, _: None = Depends(editor), conn=Depends(db)):
        try:
            values = parse_budget(await form(request))
        except FieldError as exc:
            return global_page(request, **await asyncio.to_thread(global_view, conn), error=str(exc), status=400,
                               invalid="budget", invalid_field=exc.field)

        def save():
            for key, value in zip(BUDGET_FIELDS, values):
                text = value if value is None or key == "budget_model" else fmt_number(value)
                queries.set_app_setting(conn, key, text)
            conn.commit()

        await asyncio.to_thread(save)
        return RedirectResponse("/settings?msg=budget-saved", status_code=303)

    def settings_page(request: Request, project: dict, budget: dict, message: str | None = None,
                      error: str | None = None, status: int = 200, models: dict | None = None,
                      invalid: str | None = None, invalid_field: str | None = None,
                      retrain_outcome: dict | None = None):
        """`invalid` / `invalid_field` as in `global_page`; `retrain_outcome`: the project's
           `queries.retrain_outcome`."""
        return templates.TemplateResponse(request, "project.html", {
            "project": project, "budget": budget, "message": message, "error": error, "models": models,
            "invalid": invalid, "invalid_field": invalid_field,
            "retrain_action": f"/projects/{project['project_id']}/settings/retrain",
            "retrain_outcome": retrain_outcome,
            "scan": project["scan_status"] or {},
            "can_edit": bool(settings.dashboard_password), "can_save_token": bool(settings.secret_key),
            "estimable": estimable(project),
            "missing": [TOKEN_PARTS.get(m, m) for m in project["token_missing"] or []]}, status_code=status)

    def done(project_id: int, flash: str) -> RedirectResponse:
        return RedirectResponse(f"/projects/{project_id}/settings?msg={flash}", status_code=303)

    @app.get("/projects/{project_id}/estimates", response_class=HTMLResponse)
    def project_estimates(request: Request, project_id: int, sort: str = "saving", _: None = Depends(viewer),
                          conn=Depends(db)):
        project = settings_project(conn, project_id)
        return templates.TemplateResponse(request, "estimates.html", {
            "project": project, **views.estimates_for_project(conn, settings, project_id, sort)})

    @app.get("/projects/{project_id}/settings", response_class=HTMLResponse)
    def project_settings(request: Request, project_id: int, msg: str = "", _: None = Depends(viewer),
                         conn=Depends(db)):
        project = settings_project(conn, project_id)
        message, error = flash(msg)
        return settings_page(request, project, **project_view(conn, project_id), message=message, error=error)

    @app.post("/projects/{project_id}/settings/retrain", response_class=HTMLResponse)
    async def retrain_project(project_id: int, _: None = Depends(editor)):
        await asyncio.to_thread(with_conn, settings_project, project_id)
        return done(project_id, await retrain(project_id))

    # The POST handlers are async to read the form body; their database calls go through to_thread.
    # No `db` dependency: in worker mode, publishing the clone's removal can take seconds (an unreachable broker),
    # so the change is committed on a connection held only for it, and the publish holds none.
    @app.post("/projects/{project_id}/settings/estimates", response_class=HTMLResponse)
    async def set_estimates(request: Request, project_id: int, _: None = Depends(editor)):
        enabled = (await form(request)).get("enabled")

        def apply(conn) -> str | tuple[dict, dict, str]:
            """Stores the change and returns "ok", or (project, its view, error) for the 400 page."""
            project = settings_project(conn, project_id)
            error = ("enabled must be 0 or 1" if enabled not in ("0", "1") else
                     "Estimates are only available for GitHub projects." if enabled == "1" and not estimable(project)
                     else None)
            if error:
                return project, project_view(conn, project_id), error
            queries.set_estimates(conn, project_id, enabled == "1")
            return "ok"

        result = await asyncio.to_thread(with_conn, apply)
        if result != "ok":
            project, view, error = result
            return settings_page(request, project, **view, error=error, status=400)
        if enabled == "1":
            return done(project_id, "enabled")
        if settings.worker_mode:  # the clone is on the worker
            try:
                await asyncio.to_thread(app.state.dispatch, "remove_clone", project_id)
            except Exception:  # the broker is unreachable: the scorer's sweep deletes the clone later
                log.exception("could not queue the removal of project %s's clone", project_id)
            return done(project_id, "disabled-clone-queued")
        try:
            await asyncio.to_thread(repos.remove, project_id, settings.score_data_dir)
        except OSError:
            log.exception("could not delete the clone of project %s", project_id)
            return done(project_id, "disabled-clone-kept")
        return done(project_id, "disabled")

    # No `db` dependency: the GitHub check can take seconds, so a connection is taken only around each query.
    @app.post("/projects/{project_id}/settings/token", response_class=HTMLResponse)
    async def set_token(request: Request, project_id: int, _: None = Depends(editor)):
        project = await asyncio.to_thread(with_conn, settings_project, project_id)
        token = (await form(request)).get("token", "").strip()
        provider = registry.get(project["provider"])

        async def reject(error: str):
            view = await asyncio.to_thread(with_conn, project_view, project_id)
            return settings_page(request, project, **view, error=error, status=400, invalid="token")

        if not settings.secret_key:
            return await reject("Tokens can't be saved: SECRET_KEY is not set on the server.")
        if not isinstance(provider, GitHub):
            return await reject("Tokens are only used for GitHub projects.")
        if not token:
            return await reject("Enter a token.")
        async with httpx.AsyncClient(transport=request.app.state.http_transport, timeout=20) as http:
            access = await provider.check_token(project["repo"], token, http)
        if not access.readable:
            return await reject(f"Token rejected: {access.error}")
        missing = [part for part in TOKEN_PARTS if not getattr(access, part)]
        await asyncio.to_thread(with_conn, queries.set_token, project_id, secrets.encrypt(settings.secret_key, token),
                                secrets.hint(token), missing)
        return done(project_id, "token-saved")

    @app.post("/projects/{project_id}/settings/budget", response_class=HTMLResponse)
    async def set_budget(request: Request, project_id: int, _: None = Depends(editor), conn=Depends(db)):
        project = await asyncio.to_thread(settings_project, conn, project_id)
        try:
            values = parse_budget(await form(request))
        except FieldError as exc:
            view = await asyncio.to_thread(project_view, conn, project_id)
            return settings_page(request, project, **view, error=str(exc), status=400, invalid="budget",
                                 invalid_field=exc.field)
        await asyncio.to_thread(queries.set_project_budgeting, conn, project_id, *values)
        await asyncio.to_thread(conn.commit)
        return done(project_id, "budget-saved")

    @app.post("/projects/{project_id}/settings/token/delete", response_class=HTMLResponse)
    async def delete_token(project_id: int, _: None = Depends(editor), conn=Depends(db)):
        await asyncio.to_thread(settings_project, conn, project_id)
        await asyncio.to_thread(queries.set_token, conn, project_id, None, None, None)
        await asyncio.to_thread(conn.commit)
        return done(project_id, "token-removed")

    @app.get("/healthz")
    def healthz(conn=Depends(db)):
        conn.execute("SELECT 1")
        return {"ok": True}

    return app


app = create_app()
