"""Background ticket validation. Runs apart from the sync API, so a slow or rate-limited provider
never holds up a client's sync."""
from __future__ import annotations

import asyncio
import logging

import httpx
from psycopg_pool import ConnectionPool

from . import secrets
from .providers import Registry, TicketInfo

log = logging.getLogger("ticket_tracker.validator")

DUE = """
SELECT t.ticket_id, t.ticket, p.provider, p.repo, p.token_enc
FROM tickets t JOIN projects p USING (project_id)
WHERE t.validation_status = 'pending'
   OR (t.validation_status = 'unverified' AND t.validated_at < now() - interval '15 minutes')
   OR (t.validation_status IN ('valid', 'invalid') AND t.validated_at < now() - interval '24 hours')
ORDER BY t.validated_at NULLS FIRST, t.ticket_id
LIMIT %s
"""

# An "unverified" answer (provider down, rate limit) never downgrades a ticket that was already validated.
SAVE = """
UPDATE tickets SET
    validation_status = CASE WHEN %(status)s = 'unverified' AND validation_status IN ('valid', 'invalid')
                             THEN validation_status ELSE %(status)s END,
    title = COALESCE(%(title)s, title),
    url = COALESCE(%(url)s, url),
    state = COALESCE(%(state)s, state),
    validation_error = %(error)s,
    validated_at = now()
WHERE ticket_id = %(ticket_id)s
"""


def _due(pool: ConnectionPool, limit: int) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(DUE, (limit,)).fetchall()


def _save(pool: ConnectionPool, ticket_id: int, info: TicketInfo) -> None:
    with pool.connection() as conn:
        conn.execute(SAVE, {"ticket_id": ticket_id, "status": info.status, "title": info.title, "url": info.url,
                            "state": info.state, "error": info.error})


def project_token(row: dict, secret_key: str | None) -> str | None:
    """The project's own token, or None to use the provider's global one (also when it can't be decrypted)."""
    if row.get("token_enc") is None:
        return None
    try:
        return secrets.decrypt(secret_key or "", row["token_enc"])
    except Exception as exc:  # wrong or missing SECRET_KEY, corrupt blob; never log the blob or the token
        log.warning("cannot decrypt the token of %s (%s); using the global token", row["repo"], type(exc).__name__)
        return None


async def validate_due(pool: ConnectionPool, registry: Registry, http: httpx.AsyncClient, limit: int = 50,
                       secret_key: str | None = None) -> int:
    """Validates up to `limit` tickets that are new or due a re-check. Returns how many were checked.
       `secret_key` decrypts projects' own tokens, which are used over the provider's global token."""
    checked = 0
    for row in await asyncio.to_thread(_due, pool, limit):
        try:
            token = project_token(row, secret_key)
            info = await registry.get(row["provider"]).lookup(row["repo"], row["ticket"], http, token=token)
        except Exception as exc:  # e.g. a non-JSON 200 from a proxy; saved, so it can't block the queue
            log.exception("looking up %s %s failed", row["repo"], row["ticket"])
            info = TicketInfo("unverified", error=f"lookup failed: {exc!r}"[:500])
        await asyncio.to_thread(_save, pool, row["ticket_id"], info)
        checked += 1
        if info.rate_limited:
            log.warning("%s is rate limiting ticket lookups; retrying next pass", row["provider"])
            break
    return checked


async def run_validator(pool: ConnectionPool, registry: Registry, interval: int,
                        secret_key: str | None = None) -> None:
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as http:
        while True:
            try:
                await validate_due(pool, registry, http, secret_key=secret_key)
            except Exception:  # keep the loop alive; the next pass retries
                log.exception("ticket validation pass failed")
            await asyncio.sleep(interval)
