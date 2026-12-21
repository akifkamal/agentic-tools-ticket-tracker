"""Ingest of one sync request: everything is upserted, so a client resending rows is harmless."""
from __future__ import annotations

import logging

import psycopg

from . import queries, views
from .config import Settings
from .models import AdminBudgetOut, EstimateOut, RemoteOut, SyncRequest, SyncResponse, TicketOut
from .providers import Project, Registry

log = logging.getLogger("ticket_tracker.sync")

NO_TICKET = queries.NO_TICKET  # the client's "work without a ticket" marker
SYNC_ESTIMATES_MAX = 2000  # estimates per project in one sync response


class ClientKeyMismatch(Exception):
    """The client_id is bound to a different API key that is still configured."""


class KeyRevoked(Exception):
    """The request's dashboard key was revoked after `main.client_key` accepted it."""


class UnknownSession(Exception):
    """A budget event names a session that is neither in the request nor stored for this client."""


class _Resolver:
    """Caches project and ticket ids for the duration of one request."""

    def __init__(self, conn: psycopg.Connection, registry: Registry, owner: str):
        self.conn, self.registry, self.owner = conn, registry, owner
        self.projects: dict[tuple[str, str], int] = {}
        self.project_info: dict[int, tuple[str, str]] = {}    # project_id -> (provider, repo)
        self.tickets: dict[tuple[int, str], dict] = {}        # (project_id, ticket as sent) -> row

    def project(self, proj: Project, remote: str | None = None) -> int:
        key = (proj.provider, proj.repo)
        if key not in self.projects:
            row = self.conn.execute(
                """INSERT INTO projects (provider, repo, remote_url, web_url) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (provider, repo) DO UPDATE SET
                       remote_url = COALESCE(EXCLUDED.remote_url, projects.remote_url),
                       web_url = COALESCE(EXCLUDED.web_url, projects.web_url)
                   RETURNING project_id""",
                (proj.provider, proj.repo, remote, proj.web_url)).fetchone()
            self.projects[key] = row["project_id"]
            self.project_info[row["project_id"]] = key
        return self.projects[key]

    def ticket_name(self, project_id: int, raw: str) -> str:
        if raw == NO_TICKET:
            return NO_TICKET
        return self.registry.get(self._project_provider(project_id)).normalize(raw)

    def ticket(self, project_id: int, raw: str | None) -> int | None:
        if not raw or not raw.strip():
            return None
        key = (project_id, raw)
        if key not in self.tickets:
            self.tickets[key] = queries.ensure_ticket(self.conn, project_id, self.ticket_name(project_id, raw))
        return self.tickets[key]["ticket_id"]

    def repo(self, project_id: int) -> str:
        self._project_provider(project_id)
        return self.project_info[project_id][1]

    def _project_provider(self, project_id: int) -> str:
        if project_id not in self.project_info:
            row = self.conn.execute("SELECT provider, repo FROM projects WHERE project_id = %s",
                                    (project_id,)).fetchone()
            self.project_info[project_id] = (row["provider"], row["repo"])
        return self.project_info[project_id][0]

    def ticket_summaries(self) -> list[TicketOut]:
        out = []
        for (project_id, raw), row in self.tickets.items():
            self._project_provider(project_id)
            provider, repo = self.project_info[project_id]
            out.append(TicketOut(ticket=raw, provider=provider, repo=repo,
                                 validation_status=row["validation_status"], title=row["title"]))
        return out


def ingest(conn: psycopg.Connection, req: SyncRequest, key: tuple[str, str], env_key_ids: list[str],
           registry: Registry, settings: Settings | None = None) -> SyncResponse:
    """`key` is the (name, fingerprint) of the API key the request was made with; `env_key_ids` the fingerprints of
       the API_KEYS keys (active dashboard keys are read from `api_keys` in the same statement). With `settings`, the
       response also carries the estimates of the covered projects (`_estimates`)."""
    client_id = req.client.client_id
    with conn.transaction():
        # The key was checked on another connection; re-checked here, FOR SHARE, so a revoke either lands first
        # (and this request writes nothing) or waits for this commit.
        if key[1] not in env_key_ids and conn.execute(
                "SELECT 1 FROM api_keys WHERE key_id = %s AND revoked_at IS NULL FOR SHARE", (key[1],)).fetchone() is None:
            raise KeyRevoked(key[0])
        # A client_id belongs to the API key that first registered it, so one key can't overwrite the
        # usage of clients that sync with another. Once that key is removed from API_KEYS (rotated or
        # revoked), the client's next key takes it over.
        owned = conn.execute(
            """INSERT INTO clients (client_id, user_name, host, api_key_name, api_key_id)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (client_id) DO UPDATE SET user_name = EXCLUDED.user_name, host = EXCLUDED.host,
                   api_key_name = EXCLUDED.api_key_name, api_key_id = EXCLUDED.api_key_id, last_seen = now()
               WHERE clients.api_key_id = EXCLUDED.api_key_id
                  OR NOT (COALESCE(clients.api_key_id = ANY(%s), false)
                          OR EXISTS (SELECT 1 FROM api_keys a
                                     WHERE a.key_id = clients.api_key_id AND a.revoked_at IS NULL))
               RETURNING client_id""",
            (client_id, req.client.user, req.client.host, key[0], key[1], env_key_ids)).fetchone()
        if owned is None:
            raise ClientKeyMismatch(str(client_id))
        # Before any usage row is written: admin corrections of this client wait for this commit, or this sync
        # waits for theirs, so the re-applied corrections below are never missing one.
        queries.lock_client_corrections(conn, client_id)
        owner = req.client.host or str(client_id)[:8]
        resolve = _Resolver(conn, registry, owner)
        sessions = sorted(req.sessions, key=lambda s: s.session_id)
        usages = sorted(req.usage, key=lambda u: u.usage_id)
        budgets = sorted(req.budgets, key=lambda b: b.event_id)

        # Projects and tickets are shared by every client, so their rows are upserted first and in key
        # order: concurrent syncs then take those locks in the same order and can't deadlock.
        session_proj = {s.session_id: (registry.resolve(s.repo_remote, s.cwd, owner), s.repo_remote)
                        for s in sessions}
        known = {u.session_id: _known_session_project(conn, client_id, u.session_id)
                 for u in usages if u.session_id not in session_proj}
        # A budget event's ticket is found through its session's project, so the session must be known: a budget
        # can't be filed under a guessed project. The client splits a rejected request to isolate the row.
        for b in budgets:
            if b.session_id not in session_proj:
                if b.session_id not in known:
                    known[b.session_id] = _known_session_project(conn, client_id, b.session_id)
                if known[b.session_id] is None:
                    raise UnknownSession(b.session_id)
        wanted = {(p.provider, p.repo): (p, remote) for p, remote in session_proj.values()}
        if any(pid is None for pid in known.values()):  # the client always sends a usage row's session
            fallback = registry.resolve(None, None, owner)
            wanted.setdefault((fallback.provider, fallback.repo), (fallback, None))
        for key in sorted(wanted):
            resolve.project(*wanted[key])
        session_project = {sid: resolve.project(p) for sid, (p, _) in session_proj.items()}
        for sid, pid in known.items():
            session_project[sid] = pid if pid is not None else resolve.project(registry.resolve(None, None, owner))
        ticket_keys = {(session_project[s.session_id], s.ticket) for s in sessions if s.ticket and s.ticket.strip()}
        ticket_keys |= {(session_project[u.session_id], u.ticket) for u in usages if u.ticket and u.ticket.strip()}
        ticket_keys |= {(session_project[b.session_id], b.ticket) for b in budgets if b.ticket.strip()}
        for project_id, raw in sorted(ticket_keys, key=lambda k: (k[0], resolve.ticket_name(*k), k[1])):
            resolve.ticket(project_id, raw)

        session_rows = []
        for s in sessions:
            project_id = session_project[s.session_id]
            session_rows.append((client_id, s.session_id, s.agent, project_id, resolve.ticket(project_id, s.ticket),
                                 s.model, s.cwd, s.repo_remote, s.parent_id, s.started_at, s.last_seen_at,
                                 s.ended_at, s.turns))
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO sessions (client_id, session_id, agent, project_id, ticket_id, model, cwd,
                       repo_remote, parent_id, started_at, last_seen_at, ended_at, turns)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (client_id, session_id) DO UPDATE SET
                       agent = EXCLUDED.agent, project_id = EXCLUDED.project_id, ticket_id = EXCLUDED.ticket_id,
                       model = EXCLUDED.model, cwd = EXCLUDED.cwd, repo_remote = EXCLUDED.repo_remote,
                       parent_id = EXCLUDED.parent_id, started_at = EXCLUDED.started_at,
                       last_seen_at = EXCLUDED.last_seen_at, ended_at = EXCLUDED.ended_at, turns = EXCLUDED.turns""",
                session_rows)

        usage_rows = []
        for u in usages:
            project_id = session_project[u.session_id]
            ticket_id = resolve.ticket(project_id, u.ticket)
            usage_rows.append((client_id, u.usage_id, u.session_id, u.agent, project_id, ticket_id, ticket_id,
                               u.model, u.input_tokens, u.output_tokens,
                               u.cache_read_tokens, u.cache_write_tokens, u.reasoning_tokens, u.cost_usd, u.cost_source,
                               u.is_subagent, u.recorded_at))
        with conn.cursor() as cur:
            # The client is the source of truth: its latest version of a row replaces ours. Its ticket is the
            # reported one; the effective ticket_id starts out the same and is corrected below.
            cur.executemany(
                """INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id,
                       reported_ticket_id, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                       reasoning_tokens, cost_usd, cost_source, is_subagent, recorded_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (client_id, usage_id) DO UPDATE SET
                       session_id = EXCLUDED.session_id, agent = EXCLUDED.agent, project_id = EXCLUDED.project_id,
                       ticket_id = EXCLUDED.ticket_id, reported_ticket_id = EXCLUDED.reported_ticket_id,
                       model = EXCLUDED.model,
                       input_tokens = EXCLUDED.input_tokens, output_tokens = EXCLUDED.output_tokens,
                       cache_read_tokens = EXCLUDED.cache_read_tokens,
                       cache_write_tokens = EXCLUDED.cache_write_tokens,
                       reasoning_tokens = EXCLUDED.reasoning_tokens, cost_usd = EXCLUDED.cost_usd,
                       cost_source = EXCLUDED.cost_source, is_subagent = EXCLUDED.is_subagent,
                       recorded_at = EXCLUDED.recorded_at""",
                usage_rows)
        # Admin corrections of this client's slices (queries.apply_corrections) are re-applied to the request's
        # sessions' trees whose root is corrected, so resent and new rows (and subagents whose parent link just
        # arrived) follow them; the other trees' rows are as reported after the upsert. It only updates this
        # client's usage rows, so it adds no shared lock to the key order above.
        # Statements run under READ COMMITTED, so this sees a correction committed while we waited for the lock.
        if conn.execute("SELECT EXISTS (SELECT 1 FROM slice_corrections WHERE client_id = %s) AS any",
                        (client_id,)).fetchone()["any"]:
            queries.apply_corrections(conn, client_id, sorted({s.session_id for s in sessions}
                                                              | {u.session_id for u in usages}),
                                      corrected_only=True)

        set_by = "@".join(part for part in (req.client.user, req.client.host) if part) or str(client_id)[:8]
        budget_rows = []
        for b in budgets:
            ticket_id = resolve.ticket(session_project[b.session_id], b.ticket)
            if ticket_id is not None:  # a blank ticket name has nothing to attach to
                budget_rows.append((ticket_id, client_id, b.event_id, b.session_id, b.source, b.budget_usd,
                                    b.budget_tokens, b.set_at, set_by))
        with conn.cursor() as cur:
            # Append-only: a resent event is already there.
            cur.executemany(
                """INSERT INTO budget_events (ticket_id, client_id, client_event_id, session_id, source, budget_usd,
                       budget_tokens, set_at, set_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (client_id, client_event_id) DO NOTHING""",
                budget_rows)

        tickets = resolve.ticket_summaries()
        covered = sorted(set(session_project.values()))
        admin = [AdminBudgetOut(**row) for row in queries.admin_budgets_for_projects(conn, covered)]
        remotes = sorted({(s.repo_remote, session_proj[s.session_id][0].repo) for s in sessions if s.repo_remote})
    # After the commit: the request's data is stored whatever happens to the estimates.
    return SyncResponse(accepted_sessions=len(session_rows), accepted_usage=len(usage_rows), tickets=tickets,
                        admin_budgets=admin, projects=sorted({resolve.repo(pid) for pid in covered}),
                        remotes=[RemoteOut(remote=r, repo=repo) for r, repo in remotes],
                        estimates=_estimates(conn, settings, covered))


def _estimates(conn: psycopg.Connection, settings: Settings | None, project_ids) -> list[EstimateOut] | None:
    """The estimates of the covered GitHub projects with estimates enabled (`views.sync_estimates`, at most
       SYNC_ESTIMATES_MAX each). They are an extra: any failure is logged and gives None (the client then keeps
       the estimates it has), never a failed sync."""
    if settings is None or not project_ids:
        return []
    try:
        with conn.transaction():  # its own transaction, so a failed query leaves the connection usable
            return [EstimateOut(**e)
                    for project in queries.sync_estimate_projects(conn, project_ids)
                    for e in views.sync_estimates(conn, settings, project, SYNC_ESTIMATES_MAX)]
    except Exception:
        log.exception("building the estimates for a sync response failed; sending none")
        return None


def _known_session_project(conn, client_id, session_id) -> int | None:
    row = conn.execute("SELECT project_id FROM sessions WHERE client_id = %s AND session_id = %s",
                       (client_id, session_id)).fetchone()
    return row["project_id"] if row else None
