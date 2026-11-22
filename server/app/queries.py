"""Aggregates for the dashboard and the summary API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import psycopg

TOKENS = "u.input_tokens + u.cache_read_tokens + u.cache_write_tokens + u.output_tokens"


@dataclass
class Filters:
    start: date
    end: date                 # inclusive
    project_id: int | None = None
    agent: str | None = None

    @classmethod
    def parse(cls, start: str = "", end: str = "", project: str = "", agent: str = "", days: int = 30) -> "Filters":
        end_d = date.fromisoformat(end) if end else datetime.now(timezone.utc).date()
        start_d = date.fromisoformat(start) if start else end_d - timedelta(days=days - 1)
        return cls(start_d, end_d, int(project) if project else None, agent or None)

    def params(self) -> dict:
        return {"start": datetime.combine(self.start, time.min, timezone.utc),
                "end": datetime.combine(self.end + timedelta(days=1), time.min, timezone.utc),
                "project": self.project_id, "agent": self.agent}


WHERE = """u.recorded_at >= %(start)s AND u.recorded_at < %(end)s
  AND (%(project)s::integer IS NULL OR u.project_id = %(project)s)
  AND (%(agent)s::text IS NULL OR u.agent = %(agent)s)"""

SUMS = f"""COUNT(*) AS calls,
  COALESCE(SUM(u.input_tokens), 0)::bigint AS input_tokens,
  COALESCE(SUM(u.cache_read_tokens), 0)::bigint AS cache_read_tokens,
  COALESCE(SUM(u.cache_write_tokens), 0)::bigint AS cache_write_tokens,
  COALESCE(SUM(u.output_tokens), 0)::bigint AS output_tokens,
  COALESCE(SUM({TOKENS}), 0)::bigint AS tokens,
  COALESCE(SUM(u.cost_usd), 0)::double precision AS cost,
  COUNT(*) FILTER (WHERE u.cost_usd IS NULL) AS unpriced"""


def totals(conn: psycopg.Connection, f: Filters) -> dict:
    return conn.execute(
        f"""SELECT {SUMS}, COUNT(DISTINCT u.ticket_id) AS tickets, COUNT(DISTINCT u.client_id) AS clients,
                   COUNT(DISTINCT u.project_id) AS projects
            FROM usage u WHERE {WHERE}""", f.params()).fetchone()


def by_ticket(conn: psycopg.Connection, f: Filters) -> list[dict]:
    """One row per project and ticket (ticket fields are NULL for usage recorded without a ticket)."""
    return conn.execute(
        f"""SELECT p.project_id, p.provider, p.repo, p.web_url AS project_url,
                   t.ticket_id, t.ticket, t.title, t.url AS ticket_url, t.state, t.validation_status,
                   t.validation_error, COUNT(DISTINCT (u.client_id, u.session_id)) AS sessions, {SUMS}
            FROM usage u JOIN projects p ON p.project_id = u.project_id
            LEFT JOIN tickets t ON t.ticket_id = u.ticket_id
            WHERE {WHERE}
            GROUP BY p.project_id, t.ticket_id
            ORDER BY p.repo, cost DESC, tokens DESC""", f.params()).fetchall()


def projects(conn: psycopg.Connection) -> list[dict]:
    return conn.execute("SELECT project_id, provider, repo FROM projects ORDER BY repo").fetchall()


def agents(conn: psycopg.Connection) -> list[str]:
    return [r["agent"] for r in conn.execute("SELECT DISTINCT agent FROM usage ORDER BY agent")]


def ticket(conn: psycopg.Connection, ticket_id: int) -> dict | None:
    return conn.execute(
        """SELECT t.*, p.provider, p.repo, p.web_url AS project_url
           FROM tickets t JOIN projects p USING (project_id) WHERE t.ticket_id = %s""", (ticket_id,)).fetchone()


def ticket_breakdown(conn: psycopg.Connection, ticket_id: int, f: Filters) -> dict:
    params = {**f.params(), "ticket": ticket_id}
    where = f"u.ticket_id = %(ticket)s AND {WHERE}"
    return {
        "totals": conn.execute(f"SELECT {SUMS} FROM usage u WHERE {where}", params).fetchone(),
        "models": conn.execute(
            f"""SELECT COALESCE(u.model, '?') AS model, u.agent, {SUMS} FROM usage u WHERE {where}
                GROUP BY 1, 2 ORDER BY cost DESC""", params).fetchall(),
        "users": conn.execute(
            f"""SELECT COALESCE(c.user_name, '?') AS user_name, COALESCE(c.host, '?') AS host, {SUMS}
                FROM usage u JOIN clients c ON c.client_id = u.client_id WHERE {where}
                GROUP BY 1, 2 ORDER BY cost DESC""", params).fetchall(),
        "days": conn.execute(
            f"""SELECT (u.recorded_at AT TIME ZONE 'UTC')::date AS day, {SUMS} FROM usage u WHERE {where}
                GROUP BY 1 ORDER BY 1""", params).fetchall(),
    }


def baseline_score(conn: psycopg.Connection, ticket_id: int) -> dict | None:
    """The prediction comparisons use: the last successful score before the ticket's first usage
    (the latest successful score while it has none)."""
    return conn.execute(
        """SELECT s.* FROM ticket_scores s
           WHERE s.ticket_id = %(ticket)s AND s.error IS NULL
             AND s.scored_at < COALESCE((SELECT MIN(recorded_at) FROM usage WHERE ticket_id = %(ticket)s),
                                        'infinity')
           ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1""", {"ticket": ticket_id}).fetchone()


def project_settings(conn: psycopg.Connection, project_id: int) -> dict | None:
    """A project's settings; the encrypted token itself is left out, only whether one is set."""
    return conn.execute(
        """SELECT project_id, provider, repo, web_url, estimates_enabled, token_enc IS NOT NULL AS has_token,
                  token_hint, token_set_at, token_missing, scan_status
           FROM projects WHERE project_id = %s""", (project_id,)).fetchone()


def set_estimates(conn: psycopg.Connection, project_id: int, enabled: bool) -> None:
    conn.execute("UPDATE projects SET estimates_enabled = %s WHERE project_id = %s", (enabled, project_id))


def set_token(conn: psycopg.Connection, project_id: int, token_enc: bytes | None, hint: str | None,
              missing: list[str] | None) -> None:
    """Store (or, with token_enc None, remove) a project's token."""
    conn.execute(
        """UPDATE projects SET token_enc = %s, token_hint = %s, token_missing = %s,
                  token_set_at = CASE WHEN %s::bytea IS NULL THEN NULL ELSE now() END
           WHERE project_id = %s""", (token_enc, hint, missing, token_enc, project_id))
