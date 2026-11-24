"""Central Ticket Tracker service: the sync API clients push to, and the usage dashboard.

Run with `uvicorn app.main:app` from the server/ folder (see the README for the environment variables)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import math
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates

from . import estimates, queries, repos, secrets, trainer, views
from .config import Settings, key_id
from .db import init_schema, make_pool
from .models import SyncRequest, SyncResponse
from .providers import Registry, default_registry
from .providers.github import GitHub
from .sync import ClientKeyMismatch, UnknownSession, ingest
from .scorer import run_scorer
from .trainer import run_trainer
from .validator import run_validator

log = logging.getLogger("ticket_tracker")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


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


# What each token check covers, as the settings page names it.
TOKEN_PARTS = {"contents": "code (commits)", "issues": "issues", "pulls": "pull requests"}
# Messages a settings redirect can show, by key, so a URL can't put arbitrary text on the page.
FLASH = {
    "enabled": "Estimates enabled.",
    "disabled": "Estimates disabled; the clone was deleted, scores are kept.",
    "disabled-clone-kept": "Estimates disabled, but the clone couldn't be deleted (see the server log).",
    "token-saved": "Token saved.",
    "token-removed": "Token removed.",
    "budget-saved": "Budgeting saved.",
    "effort-saved": "Hours saved.",
    "admin-budget-saved": "Admin budget saved.",
    "admin-budget-cleared": "Admin budget cleared.",
    "admin-budget-none": "No admin budget to clear.",
    "retrain-running": "Training is already running for these models; reload this page later to see them.",
}
BUDGET_FIELDS = ("budget_model", "usd_per_mtok", "hourly_rate")
BUDGET_MAX = 10_000.0      # upper bound for the rate (USD per 1M tokens) and the hourly rate (USD)
BUDGET_MODEL_MAX = 200
HOURS_MAX = 1000.0         # upper bound for hand-entered hours
HOURS_TEXT = re.compile(r"-?\d+(\.\d+)?", re.ASCII)  # plain decimal; "-0" passes and is stored as 0
ADMIN_USD_MAX = 1e6        # upper bounds for an admin budget
ADMIN_TOKENS_MAX = 10**10
TOKENS_TEXT = re.compile(r"(\d+(?:\.\d+)?)([kKmM]?)", re.ASCII)  # 2000000, 2M, 1.5M, 500k
TOKEN_UNITS = {"": 1, "k": 1_000, "m": 1_000_000}
ADMIN_BUDGET_FIELDS = ("budget_usd", "budget_tokens")


def fmt_number(v) -> str:
    """A stored number as it was typed: 90.0 -> "90", 4.5 -> "4.5"."""
    text = repr(float(v))
    return text[:-2] if text.endswith(".0") else text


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


def parse_hours(raw: str | None, label: str) -> float | None:
    """Hand-entered hours from a form field: None when blank, else a plain ASCII decimal (no exponent, underscore
       or other digits) from 0 to HOURS_MAX; -0 becomes 0."""
    raw = (raw or "").strip()
    if not raw:
        return None
    value = float(raw) if HOURS_TEXT.fullmatch(raw) else math.nan
    if not 0 <= value <= HOURS_MAX:  # also false for NaN
        raise ValueError(f"{label} must be a number from 0 to {HOURS_MAX:,.0f}.")
    return value + 0.0  # -0.0 + 0.0 == 0.0


def parse_admin_budget(data: dict[str, str]) -> tuple[float | None, int | None]:
    """(USD, tokens) from the ticket page's budget form; a blank field is None (no limit of that kind), but not
       both. USD: finite, > 0 and <= ADMIN_USD_MAX. Tokens: a whole number, optionally with a k/M suffix, > 0 and
       <= ADMIN_TOKENS_MAX."""
    usd_raw, tokens_raw = ((data.get(k) or "").strip() for k in ADMIN_BUDGET_FIELDS)
    if not usd_raw and not tokens_raw:
        raise ValueError("Enter a USD budget, a token budget or both.")
    usd = tokens = None
    if usd_raw:
        try:
            usd = float(usd_raw)
        except ValueError:
            usd = math.nan
        if not math.isfinite(usd) or not 0 < usd <= ADMIN_USD_MAX:
            raise ValueError(f"The USD budget must be more than 0 and at most {ADMIN_USD_MAX:,.0f}.")
    if tokens_raw:
        found = TOKENS_TEXT.fullmatch(tokens_raw)  # Decimal: 1.1M is exactly 1,100,000
        value = Decimal(found.group(1)) * TOKEN_UNITS[found.group(2).lower()] if found else None
        if value is None or value != value.to_integral_value() or not 0 < value <= ADMIN_TOKENS_MAX:
            raise ValueError(f"The token budget must be a whole number (2000000, 500k or 2M) more than 0 and at "
                             f"most {ADMIN_TOKENS_MAX:,}.")
        tokens = int(value)
    return usd, tokens


def form_values(stored: dict) -> dict[str, str]:
    """A budgeting form's field values: the model as stored, numbers as typed (`fmt_number`), unset as ""."""
    return {k: "" if stored.get(k) in (None, "") else stored[k] if k == "budget_model" else fmt_number(stored[k])
            for k in BUDGET_FIELDS}


def parse_budget(data: dict[str, str]) -> tuple[str | None, float | None, float | None]:
    """(model, USD per 1M tokens, hourly rate) from a budgeting form; blank fields are None."""
    model = (data.get("budget_model") or "").strip()
    if len(model) > BUDGET_MODEL_MAX:
        raise ValueError(f"The budget model can be at most {BUDGET_MODEL_MAX} characters.")
    return (model or None, parse_rate(data.get("usd_per_mtok"), "The rate"),
            parse_rate(data.get("hourly_rate"), "The hourly rate"))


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
        if not settings.api_keys:
            log.warning("API_KEYS is empty: every sync request will be rejected")
        await asyncio.to_thread(pool.open, True, 30) # type: ignore
        await asyncio.to_thread(init_schema, pool)  # type: ignore[reportUnknownArgumentType]
        tasks = []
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
        await asyncio.to_thread(pool.close)

    app = FastAPI(title="Ticket Tracker", lifespan=lifespan)
    app.state.pool, app.state.registry, app.state.settings = pool, registry, settings
    app.state.http_transport = None  # tests swap in an httpx.MockTransport for provider calls
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    templates.env.filters["tokens"] = fmt_tokens
    templates.env.filters["usd"] = lambda v: f"${float(v or 0):,.2f}"
    templates.env.filters["number"] = fmt_number

    def db():
        if pool is None:
            raise HTTPException(503, "database is not configured")
        with pool.connection() as conn:
            yield conn

    def client_key(creds: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
        """(name, fingerprint) of the API key the request was made with."""
        if creds:
            for key, name in settings.api_keys.items():
                if hmac.compare_digest(creds.credentials.encode(), key.encode()):
                    return name, key_id(key)
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"})

    def viewer(creds: HTTPBasicCredentials | None = Depends(HTTPBasic(auto_error=False))) -> None:
        if not settings.dashboard_password:
            return
        if creds and hmac.compare_digest(creds.username.encode(), (settings.dashboard_user or "").encode()) \
                and hmac.compare_digest(creds.password.encode(), settings.dashboard_password.encode()):
            return
        raise HTTPException(401, "login required", headers={"WWW-Authenticate": 'Basic realm="ticket-tracker"'})

    def editor(request: Request, _: None = Depends(viewer)) -> None:
        """Settings writes: need DASHBOARD_PASSWORD and its login, and a same-origin Origin (or Referer), since
           the browser resends basic auth on cross-site form posts."""
        if not settings.dashboard_password:
            raise HTTPException(403, "settings are read-only: DASHBOARD_PASSWORD is not set")
        sent = request.headers.get("origin") or request.headers.get("referer")
        if origin(sent) != origin(str(request.url)):
            raise HTTPException(403, "cross-origin request refused")

    def filters(start: str = "", end: str = "", project: str = "", agent: str = "") -> queries.Filters:
        try:
            return queries.Filters.parse(start, end, project, agent)
        except ValueError:
            raise HTTPException(422, "start/end must be YYYY-MM-DD and project a number") from None

    @app.post("/api/v1/sync", response_model=SyncResponse)
    def sync(req: SyncRequest, key: tuple[str, str] = Depends(client_key), conn=Depends(db)):
        try:
            return ingest(conn, req, key, [key_id(k) for k in settings.api_keys], registry, settings)
        except ClientKeyMismatch:
            raise HTTPException(403, "this client_id is registered with a different API key") from None
        except UnknownSession as exc:
            raise HTTPException(422, f"budget event for unknown session {exc}") from None

    @app.get("/api/v1/summary")
    def summary(_: None = Depends(viewer), f: queries.Filters = Depends(filters), conn=Depends(db)):
        return {"start": f.start, "end": f.end, "totals": queries.totals(conn, f),
                "tickets": queries.by_ticket(conn, f)}

    @app.get("/api/v1/estimates")
    def estimates_api(repo: str, ticket: str = "", _: None = Depends(viewer), conn=Depends(db)):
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
        top = sorted(rows, key=lambda r: r["cost"], reverse=True)[:15]
        chart = {"labels": [f"{r['repo']} {r['ticket'] or '(no ticket)'}" for r in top],
                 "cost": [round(r["cost"], 4) for r in top],
                 "tokens": [r["tokens"] for r in top]}
        projects = queries.projects(conn)
        return templates.TemplateResponse(request, "dashboard.html", {
            "f": f, "totals": queries.totals(conn, f), "rows": rows, "chart": chart, "projects": projects,
            "settings_projects": [p for p in projects if estimable(p)], "agents": queries.agents(conn)})

    def known_ticket(conn, ticket_id: int) -> dict:
        ticket = queries.ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(404, "no such ticket")
        return ticket

    def ticket_context(conn, ticket: dict, f: queries.Filters) -> dict:
        ticket_id = ticket["ticket_id"]
        return {"f": f, "ticket": ticket, "est": views.ticket_estimate(conn, settings, ticket_id),
                "budget": queries.ticket_budget(conn, ticket_id),
                "budget_history": queries.budget_history(conn, ticket_id),
                **queries.ticket_breakdown(conn, ticket_id, f)}

    def ticket_view(request: Request, context: dict, message: str | None = None, error: str | None = None,
                    status: int = 200):
        return templates.TemplateResponse(request, "ticket.html", {
            **context, "message": message, "error": error, "can_edit": bool(settings.dashboard_password)},
            status_code=status)

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_page(request: Request, ticket_id: int, msg: str = "", _: None = Depends(viewer),
                    f: queries.Filters = Depends(filters), conn=Depends(db)):
        return ticket_view(request, ticket_context(conn, known_ticket(conn, ticket_id), f), message=FLASH.get(msg))

    @app.post("/tickets/{ticket_id}/effort", response_class=HTMLResponse)
    async def set_effort(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        ticket = await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        try:
            review = parse_hours(data.get("review_hours"), "Actual review hours")
            by_hand = parse_hours(data.get("by_hand_hours"), "Hours by hand")
        except ValueError as exc:
            context = await asyncio.to_thread(ticket_context, conn, ticket, queries.Filters.parse())
            context["effort_form"] = {k: data.get(k, "") for k in ("review_hours", "by_hand_hours")}
            return ticket_view(request, context, error=str(exc), status=400)
        await asyncio.to_thread(queries.set_ticket_effort, conn, ticket_id, review, by_hand)
        await asyncio.to_thread(conn.commit)
        return RedirectResponse(f"/tickets/{ticket_id}?msg=effort-saved", status_code=303)

    # Admin budgets (stage 5): locked on every client, which picks them up at its next sync.
    @app.post("/tickets/{ticket_id}/budget", response_class=HTMLResponse)
    async def set_admin_budget(request: Request, ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        ticket = await asyncio.to_thread(known_ticket, conn, ticket_id)
        data = await form(request)
        try:
            usd, tokens = parse_admin_budget(data)
        except ValueError as exc:
            context = await asyncio.to_thread(ticket_context, conn, ticket, queries.Filters.parse())
            context["budget_form"] = {k: data.get(k, "") for k in ADMIN_BUDGET_FIELDS}
            return ticket_view(request, context, error=str(exc), status=400)
        await asyncio.to_thread(queries.set_admin_budget, conn, ticket_id, usd, tokens, settings.dashboard_user)
        await asyncio.to_thread(conn.commit)
        return RedirectResponse(f"/tickets/{ticket_id}?msg=admin-budget-saved", status_code=303)

    @app.post("/tickets/{ticket_id}/budget/clear", response_class=HTMLResponse)
    async def clear_admin_budget(ticket_id: int, _: None = Depends(editor), conn=Depends(db)):
        await asyncio.to_thread(known_ticket, conn, ticket_id)
        cleared = await asyncio.to_thread(queries.clear_admin_budget, conn, ticket_id, settings.dashboard_user)
        await asyncio.to_thread(conn.commit)
        flash = "admin-budget-cleared" if cleared else "admin-budget-none"
        return RedirectResponse(f"/tickets/{ticket_id}?msg={flash}", status_code=303)

    def estimable(project: dict) -> bool:
        return isinstance(registry.get(project["provider"]), GitHub)

    def with_conn(fn, *args):
        """`fn(conn, *args)` on a pooled connection held only for the call (committed on success)."""
        if pool is None:
            raise HTTPException(503, "database is not configured")
        with pool.connection() as conn:
            return fn(conn, *args)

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

    def global_page(request: Request, budget: dict, message: str | None = None, error: str | None = None,
                    status: int = 200, models: list | None = None):
        return templates.TemplateResponse(request, "settings.html", {
            "budget": budget, "message": message, "error": error, "can_edit": bool(settings.dashboard_password),
            "models": models, "retrain_action": "/settings/retrain"}, status_code=status)

    def flash(conn, msg: str, project_id: int | None) -> tuple[str | None, str | None]:
        """(message, error) for a settings page's `msg`: a fixed FLASH text, or with `retrained` the scope's stored
           "retrain now" outcome (free text, which Jinja escapes)."""
        if msg == "retrained":
            outcome = queries.retrain_outcome(conn, project_id)
            return (outcome["message"], outcome["error"]) if outcome else (None, None)
        return FLASH.get(msg), None

    @app.get("/settings", response_class=HTMLResponse)
    def global_settings(request: Request, msg: str = "", _: None = Depends(viewer), conn=Depends(db)):
        message, error = flash(conn, msg, None)
        return global_page(request, global_budget(conn), message=message, error=error,
                           models=queries.models_for(conn, None))

    def retrain(conn, project_id: int | None) -> str:
        """"Retrain now" for one scope (None = pooled): both kinds, forced (the minimum still applies), under the
           scope's training lock (`trainer.train_scope`). Stores the outcome lines for the settings page and returns
           its `msg`: `retrained`, or `retrain-running` when the scope is being trained elsewhere."""
        outcomes = trainer.train_scope(conn, settings, project_id, force=True)
        if outcomes is None:
            return "retrain-running"
        lines, failed = [], []
        for kind, outcome in outcomes.items():
            (failed if outcome.status == trainer.ERROR else lines).append(f"{kind} model: {outcome.message}.")
        queries.save_retrain_outcome(conn, project_id, " ".join(lines) or None, " ".join(failed) or None)
        conn.commit()
        return "retrained"

    # Train in a thread (seconds), on a pooled connection held only for the training (no `db` dependency), then
    # redirect: the outcome is stored, so reloading the page shows it again without training again.
    @app.post("/settings/retrain", response_class=HTMLResponse)
    async def retrain_pooled(_: None = Depends(editor)):
        msg = await asyncio.to_thread(with_conn, retrain, None)
        return RedirectResponse(f"/settings?msg={msg}", status_code=303)

    @app.post("/settings", response_class=HTMLResponse)
    async def save_global_settings(request: Request, _: None = Depends(editor), conn=Depends(db)):
        try:
            values = parse_budget(await form(request))
        except ValueError as exc:
            return global_page(request, await asyncio.to_thread(global_budget, conn), error=str(exc), status=400)

        def save():
            for key, value in zip(BUDGET_FIELDS, values):
                text = value if value is None or key == "budget_model" else fmt_number(value)
                queries.set_app_setting(conn, key, text)
            conn.commit()

        await asyncio.to_thread(save)
        return RedirectResponse("/settings?msg=budget-saved", status_code=303)

    def settings_page(request: Request, project: dict, budget: dict, message: str | None = None,
                      error: str | None = None, status: int = 200, models: list | None = None):
        return templates.TemplateResponse(request, "project.html", {
            "project": project, "budget": budget, "message": message, "error": error, "models": models,
            "retrain_action": f"/projects/{project['project_id']}/settings/retrain",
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
        message, error = flash(conn, msg, project_id)
        return settings_page(request, project, project_budget(conn, project_id), message=message, error=error,
                             models=queries.models_for(conn, project_id))

    @app.post("/projects/{project_id}/settings/retrain", response_class=HTMLResponse)
    async def retrain_project(project_id: int, _: None = Depends(editor)):
        await asyncio.to_thread(with_conn, settings_project, project_id)
        msg = await asyncio.to_thread(with_conn, retrain, project_id)
        return done(project_id, msg)

    # The POST handlers are async to read the form body; their database calls go through to_thread.
    @app.post("/projects/{project_id}/settings/estimates", response_class=HTMLResponse)
    async def set_estimates(request: Request, project_id: int, _: None = Depends(editor), conn=Depends(db)):
        project = await asyncio.to_thread(settings_project, conn, project_id)
        enabled = (await form(request)).get("enabled")

        async def reject(error: str):
            budget = await asyncio.to_thread(project_budget, conn, project_id)
            return settings_page(request, project, budget, error=error, status=400)

        if enabled not in ("0", "1"):
            return await reject("enabled must be 0 or 1")
        if enabled == "1" and not estimable(project):
            return await reject("Estimates are only available for GitHub projects.")
        await asyncio.to_thread(queries.set_estimates, conn, project_id, enabled == "1")
        await asyncio.to_thread(conn.commit)
        if enabled == "1":
            return done(project_id, "enabled")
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
            budget = await asyncio.to_thread(with_conn, project_budget, project_id)
            return settings_page(request, project, budget, error=error, status=400)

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
        except ValueError as exc:
            budget = await asyncio.to_thread(project_budget, conn, project_id)
            return settings_page(request, project, budget, error=str(exc), status=400)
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
