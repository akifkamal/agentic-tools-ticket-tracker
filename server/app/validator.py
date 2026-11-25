"""Background ticket validation. Runs apart from the sync API, so a slow or rate-limited provider
never holds up a client's sync."""
from __future__ import annotations

import asyncio
import logging

import httpx
from psycopg_pool import ConnectionPool

from . import queries, secrets
from .providers import ProviderError, PullSignals, PullsUnreadable, Registry, TicketInfo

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

MARK_PRS_FETCHED = "UPDATE tickets SET prs_fetched_at = now() WHERE ticket_id = %s"

# `token_missing` describes the project's own token, so both only touch it while that token is the one the PR
# fetch used (not replaced or removed since it was read).
ADD_PULLS_MISSING = """
UPDATE projects SET token_missing = array_append(COALESCE(token_missing, '{}'), 'pulls')
WHERE project_id = %s AND token_enc = %s AND NOT ('pulls' = ANY(COALESCE(token_missing, '{}')))
"""
CLEAR_PULLS_MISSING = """
UPDATE projects SET token_missing = array_remove(token_missing, 'pulls')
WHERE project_id = %s AND token_enc = %s AND 'pulls' = ANY(token_missing)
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


def _prs_due(pool: ConnectionPool, limit: int) -> list[dict]:
    with pool.connection() as conn:
        return queries.finished_tickets(conn, prs_due_limit=limit)


def _save_prs(pool: ConnectionPool, row: dict, prs: list[PullSignals], own_token: bool) -> None:
    """Replaces the ticket's PR set and marks it fetched, in one transaction. A fetch with the project's own token
       shows that token can read pull requests, so a stale `pulls` flag is cleared."""
    ticket_id = row["ticket_id"]
    with pool.connection() as conn, conn.transaction():
        conn.execute("DELETE FROM ticket_prs WHERE ticket_id = %s", (ticket_id,))
        for pr in prs:
            conn.execute(
                "INSERT INTO ticket_prs (ticket_id, pr_number, merged_at, opened_at, first_approved_at, review_rounds, "
                "review_comments, additions, deletions) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (ticket_id, pr.number, pr.merged_at, pr.opened_at, pr.first_approved_at, pr.review_rounds,
                 pr.review_comments, pr.additions, pr.deletions))
        conn.execute(MARK_PRS_FETCHED, (ticket_id,))
        if own_token:
            conn.execute(CLEAR_PULLS_MISSING, (row["project_id"], row["token_enc"]))


def _mark_prs_failed(pool: ConnectionPool, row: dict, pulls_unreadable: bool) -> None:
    """Marks the ticket fetched so it isn't retried every pass; with `pulls_unreadable`, records that the project's
       own token (still the one read with `row`) lacks Pull requests read."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(MARK_PRS_FETCHED, (row["ticket_id"],))
        if pulls_unreadable:
            conn.execute(ADD_PULLS_MISSING, (row["project_id"], row["token_enc"]))


async def collect_pr_signals(pool: ConnectionPool, registry: Registry, http: httpx.AsyncClient,
                             secret_key: str | None = None, limit: int = 5) -> int:
    """Collects the linked merged PRs of up to `limit` finished tickets due a (re)fetch. Returns how many tickets
       were handled. Stops at a rate limit (the tickets stay due); any other failure marks the ticket fetched."""
    handled = 0
    for row in await asyncio.to_thread(_prs_due, pool, limit):
        number = row["ticket"].lstrip("#")
        token = None
        try:
            if not number.isdigit():
                raise ProviderError("not an issue number")
            token = project_token(row, secret_key)
            prs = await registry.get(row["provider"]).linked_prs(row["repo"], int(number), http, token=token)
        except PullsUnreadable:
            if token is None:  # the project page reports its own token only; the server's is the admin's to fix
                log.warning("the global token can't read pull requests in %s; skipping PR signals", row["repo"])
            else:
                log.warning("the token for %s can't read pull requests; skipping PR signals", row["repo"])
            await asyncio.to_thread(_mark_prs_failed, pool, row, token is not None)
        except ProviderError as exc:
            if exc.rate_limited:
                log.warning("%s is rate limiting PR lookups; retrying next pass", row["provider"])
                break
            log.warning("collecting PRs of %s %s failed: %s", row["repo"], row["ticket"], exc)
            await asyncio.to_thread(_mark_prs_failed, pool, row, False)
        except Exception as exc:  # e.g. a non-JSON 200; marked so it can't block the queue
            log.warning("collecting PRs of %s %s failed (%s)", row["repo"], row["ticket"], type(exc).__name__)
            await asyncio.to_thread(_mark_prs_failed, pool, row, False)
        else:
            await asyncio.to_thread(_save_prs, pool, row, prs, token is not None)
        handled += 1
    return handled


def http_client() -> httpx.AsyncClient:
    """The client of a validation run (the loop, or one worker pass)."""
    return httpx.AsyncClient(timeout=10, follow_redirects=True)


async def run_validator(pool: ConnectionPool, registry: Registry, interval: int,
                        secret_key: str | None = None) -> None:
    """The validation loop: `jobs.validate_pass` (the job lock, `validate_due`, then `collect_pr_signals`, each
       logged when it fails) every `interval` seconds."""
    from . import jobs  # jobs imports this module
    async with http_client() as http:
        while True:
            await jobs.validate_pass(pool, registry, http, secret_key)
            await asyncio.sleep(interval)
