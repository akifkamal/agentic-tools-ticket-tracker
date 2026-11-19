"""Central Ticket Tracker service: the sync API clients push to, and the usage dashboard.

Run with `uvicorn app.main:app` from the server/ folder (see the README for the environment variables)."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates

from . import queries
from .config import Settings, key_id
from .db import init_schema, make_pool
from .models import SyncRequest, SyncResponse
from .providers import Registry, default_registry
from .sync import ClientKeyMismatch, ingest
from .validator import run_validator

log = logging.getLogger("ticket_tracker")


def fmt_tokens(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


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
        task = None
        if settings.validate_interval > 0:
            task = asyncio.create_task(run_validator(pool, registry, settings.validate_interval))
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(pool.close)

    app = FastAPI(title="Ticket Tracker", lifespan=lifespan)
    app.state.pool, app.state.registry, app.state.settings = pool, registry, settings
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
        return templates.TemplateResponse(request, "dashboard.html", {
            "f": f, "totals": queries.totals(conn, f), "rows": rows, "chart": chart,
            "projects": queries.projects(conn), "agents": queries.agents(conn)})

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_page(request: Request, ticket_id: int, _: None = Depends(viewer),
                    f: queries.Filters = Depends(filters), conn=Depends(db)):
        ticket = queries.ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(404, "no such ticket")
        return templates.TemplateResponse(request, "ticket.html", {
            "f": f, "ticket": ticket, **queries.ticket_breakdown(conn, ticket_id, f)})

    @app.get("/healthz")
    def healthz(conn=Depends(db)):
        conn.execute("SELECT 1")
        return {"ok": True}

    return app


app = create_app()
