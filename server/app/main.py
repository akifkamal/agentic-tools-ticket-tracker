"""Central Ticket Tracker service: the sync API clients push to, and the usage dashboard.

Run with `uvicorn app.main:app` from the server/ folder (see the README for the environment variables)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates

from . import queries, repos, secrets
from .config import Settings, key_id
from .db import init_schema, make_pool
from .models import SyncRequest, SyncResponse
from .providers import Registry, default_registry
from .providers.github import GitHub
from .sync import ClientKeyMismatch, ingest
from .scorer import run_scorer
from .validator import run_validator

log = logging.getLogger("ticket_tracker")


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
}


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
            return ingest(conn, req, key, [key_id(k) for k in settings.api_keys], registry)
        except ClientKeyMismatch:
            raise HTTPException(403, "this client_id is registered with a different API key") from None

    @app.get("/api/v1/summary")
    def summary(_: None = Depends(viewer), f: queries.Filters = Depends(filters), conn=Depends(db)):
        return {"start": f.start, "end": f.end, "totals": queries.totals(conn, f),
                "tickets": queries.by_ticket(conn, f)}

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

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_page(request: Request, ticket_id: int, _: None = Depends(viewer),
                    f: queries.Filters = Depends(filters), conn=Depends(db)):
        ticket = queries.ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(404, "no such ticket")
        return templates.TemplateResponse(request, "ticket.html", {
            "f": f, "ticket": ticket, **queries.ticket_breakdown(conn, ticket_id, f)})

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

    def settings_page(request: Request, project: dict, message: str | None = None, error: str | None = None,
                      status: int = 200):
        return templates.TemplateResponse(request, "project.html", {
            "project": project, "message": message, "error": error, "scan": project["scan_status"] or {},
            "can_edit": bool(settings.dashboard_password), "can_save_token": bool(settings.secret_key),
            "estimable": estimable(project),
            "missing": [TOKEN_PARTS.get(m, m) for m in project["token_missing"] or []]}, status_code=status)

    def done(project_id: int, flash: str) -> RedirectResponse:
        return RedirectResponse(f"/projects/{project_id}/settings?msg={flash}", status_code=303)

    @app.get("/projects/{project_id}/settings", response_class=HTMLResponse)
    def project_settings(request: Request, project_id: int, msg: str = "", _: None = Depends(viewer),
                         conn=Depends(db)):
        return settings_page(request, settings_project(conn, project_id), message=FLASH.get(msg))

    # The POST handlers are async to read the form body; their database calls go through to_thread.
    @app.post("/projects/{project_id}/settings/estimates", response_class=HTMLResponse)
    async def set_estimates(request: Request, project_id: int, _: None = Depends(editor), conn=Depends(db)):
        project = await asyncio.to_thread(settings_project, conn, project_id)
        enabled = (await form(request)).get("enabled")
        if enabled not in ("0", "1"):
            return settings_page(request, project, error="enabled must be 0 or 1", status=400)
        if enabled == "1" and not estimable(project):
            return settings_page(request, project, error="Estimates are only available for GitHub projects.",
                                 status=400)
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

        def reject(error: str):
            return settings_page(request, project, error=error, status=400)

        if not settings.secret_key:
            return reject("Tokens can't be saved: SECRET_KEY is not set on the server.")
        if not isinstance(provider, GitHub):
            return reject("Tokens are only used for GitHub projects.")
        if not token:
            return reject("Enter a token.")
        async with httpx.AsyncClient(transport=request.app.state.http_transport, timeout=20) as http:
            access = await provider.check_token(project["repo"], token, http)
        if not access.readable:
            return reject(f"Token rejected: {access.error}")
        missing = [part for part in TOKEN_PARTS if not getattr(access, part)]
        await asyncio.to_thread(with_conn, queries.set_token, project_id, secrets.encrypt(settings.secret_key, token),
                                secrets.hint(token), missing)
        return done(project_id, "token-saved")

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
