"""Aggregates for the dashboard and the summary API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import psycopg

from . import estimates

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


def project_by_repo(conn: psycopg.Connection, repo: str) -> dict | None:
    """The project whose repo name matches `repo` case-insensitively; when several providers have that name, the
    GitHub one wins, then the oldest project."""
    return conn.execute(
        """SELECT project_id, provider, repo FROM projects WHERE lower(repo) = lower(%s)
           ORDER BY provider = 'github' DESC, project_id LIMIT 1""", (repo.strip(),)).fetchone()


def ticket_id_by_key(conn: psycopg.Connection, project_id: int, key: str) -> int | None:
    """A ticket's id by its stored (provider-normalized) key."""
    row = conn.execute("SELECT ticket_id FROM tickets WHERE project_id = %s AND ticket = %s",
                       (project_id, key)).fetchone()
    return row["ticket_id"] if row else None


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
    (the latest successful score while it has none). Late scores never count."""
    return conn.execute(
        """SELECT s.* FROM ticket_scores s
           WHERE s.ticket_id = %(ticket)s AND s.error IS NULL AND NOT s.late
             AND s.scored_at < COALESCE((SELECT MIN(recorded_at) FROM usage WHERE ticket_id = %(ticket)s),
                                        'infinity')
           ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1""", {"ticket": ticket_id}).fetchone()


LATEST_SCORE = """SELECT t.ticket_id, t.project_id, t.ticket, t.title, t.url, t.state, ok.score_id, ok.answers,
                  ok.late, ok.scored_at, CASE WHEN ok.score_id IS NULL THEN err.error END AS error
           FROM tickets t
           LEFT JOIN LATERAL (SELECT s.score_id, s.answers, s.late, s.scored_at FROM ticket_scores s
                              WHERE s.ticket_id = t.ticket_id AND s.error IS NULL
                              ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) ok ON true
           LEFT JOIN LATERAL (SELECT s.error FROM ticket_scores s
                              WHERE s.ticket_id = t.ticket_id AND s.error IS NOT NULL
                              ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) err ON true"""


def latest_scores(conn: psycopg.Connection, project_id: int) -> list[dict]:
    """Every open ticket of the project with its latest successful score (answers, late, scored_at; error NULL),
    or, without one, its latest error (answers NULL); tickets never scored have both NULL."""
    return conn.execute(f"{LATEST_SCORE} WHERE t.project_id = %s AND t.state = 'open' ORDER BY t.ticket_id",
                        (project_id,)).fetchall()


def latest_score(conn: psycopg.Connection, ticket_id: int) -> dict | None:
    """`latest_scores`' row for one ticket, open or closed; None for an unknown ticket."""
    return conn.execute(f"{LATEST_SCORE} WHERE t.ticket_id = %s", (ticket_id,)).fetchone()


FINISHED_DAYS = 7          # no usage for this long (and closed) = finished
FINISHED_MIN_TOKENS = 10_000
OBSERVED_MIN_TOKENS = 1_000_000


PRS_REFETCH_DAYS = 7       # a finished ticket's PR signals are refreshed after this long


FINISHED = f"""SELECT {{columns}}
            FROM tickets t
            JOIN projects p USING (project_id)
            JOIN (SELECT u.ticket_id, MIN(u.recorded_at) AS first_used, MAX(u.recorded_at) AS last_used,
                         SUM({TOKENS})::bigint AS tokens, SUM(u.cost_usd)::double precision AS cost,
                         COUNT(*) FILTER (WHERE u.cost_usd IS NULL) AS unpriced
                  FROM usage u JOIN tickets ct ON ct.ticket_id = u.ticket_id AND ct.state = 'closed'
                  WHERE (%(project)s::integer IS NULL OR ct.project_id = %(project)s)
                  GROUP BY u.ticket_id) u USING (ticket_id)
            JOIN LATERAL (SELECT s.answers FROM ticket_scores s
                          WHERE s.ticket_id = t.ticket_id AND s.error IS NULL AND NOT s.late
                            AND s.scored_at < u.first_used
                          ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) b ON true
            WHERE t.state = 'closed'
              AND u.last_used <= now() - make_interval(days => %(days)s)
              AND u.tokens >= %(min_tokens)s
              AND (%(project)s::integer IS NULL OR t.project_id = %(project)s)"""


def _finished_params(project_id: int | None, **extra) -> dict:
    return {"days": FINISHED_DAYS, "min_tokens": FINISHED_MIN_TOKENS, "project": project_id, **extra}


def finished_tickets(conn: psycopg.Connection, project_id: int | None = None,
                     prs_due_limit: int | None = None) -> list[dict]:
    """Finished tickets (closed, no usage for 7 days, >= 10K tokens incl. subagents) with a baseline score, as
    `baseline_score` picks it: the last successful non-late score before the first usage. Rows carry the ticket
    name, the project's provider and repo, the baseline answers, actual tokens, cost and `unpriced` (usage rows
    without a cost, so the cost is a lower bound). Only closed tickets' usage is aggregated, and with `project_id`
    only that project's.

    With `prs_due_limit`, only GitHub tickets whose PR signals were never fetched or are older than 7 days, at
    most that many, least recently fetched first (the PR signals collector's queue); those rows also carry the
    project's encrypted token."""
    columns = "t.ticket_id, t.ticket, t.project_id, p.provider, p.repo, b.answers, u.tokens, u.cost, u.unpriced"
    if prs_due_limit is None:
        return conn.execute(FINISHED.format(columns=columns) + " ORDER BY t.ticket_id",
                            _finished_params(project_id)).fetchall()
    return conn.execute(
        FINISHED.format(columns=columns + ", p.token_enc")
        + """ AND p.provider = 'github'
              AND (t.prs_fetched_at IS NULL OR t.prs_fetched_at < now() - make_interval(days => %(refetch_days)s))
            ORDER BY t.prs_fetched_at NULLS FIRST, t.ticket_id LIMIT %(limit)s""",
        _finished_params(project_id, refetch_days=PRS_REFETCH_DAYS, limit=prs_due_limit)).fetchall()


def history_by_tier(conn: psycopg.Connection, project_id: int) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """Actual tokens of finished tickets keyed by their baseline's most probable agent tier: (project, all). One
    query over every project's finished tickets that reads only each baseline's agent tier answer and the tokens."""
    project: dict[str, list[int]] = {}
    everywhere: dict[str, list[int]] = {}
    tiers = estimates.options_for("agent_tier")
    rows = conn.execute(FINISHED.format(columns="t.project_id, b.answers -> 'agent_tier' AS agent_tier, u.tokens"),
                        _finished_params(None)).fetchall()
    for row in rows:
        tier, _ = estimates.most_probable(row["agent_tier"], tiers)
        if tier is None:
            continue
        everywhere.setdefault(tier, []).append(row["tokens"])
        if row["project_id"] == project_id:
            project.setdefault(tier, []).append(row["tokens"])
    return project, everywhere


PRICED_RECENT = """u.cost_usd IS NOT NULL AND u.recorded_at >= now() - make_interval(days => %(days)s)
              AND (%(project)s::integer IS NULL OR u.project_id = %(project)s)"""


def observed_rate(conn: psycopg.Connection, project_id: int | None = None, days: int = 90) -> float | None:
    """Blended USD per 1M tokens over priced usage of the last `days` days; None below 1M priced tokens."""
    row = conn.execute(
        f"""SELECT COALESCE(SUM(u.cost_usd), 0)::double precision AS cost, COALESCE(SUM({TOKENS}), 0)::bigint AS tokens
            FROM usage u
            WHERE {PRICED_RECENT}""",
        {"days": days, "project": project_id}).fetchone()
    if row["tokens"] < OBSERVED_MIN_TOKENS:
        return None
    return row["cost"] / row["tokens"] * 1e6


def observed_rates_by_model(conn: psycopg.Connection, project_id: int | None = None,
                            days: int = 90) -> dict[str, float]:
    """`observed_rate` of every model that has one (>= 1M priced tokens), in one query."""
    rows = conn.execute(
        f"""SELECT u.model, SUM(u.cost_usd)::double precision AS cost, SUM({TOKENS})::bigint AS tokens
            FROM usage u
            WHERE {PRICED_RECENT} AND u.model IS NOT NULL
            GROUP BY u.model HAVING SUM({TOKENS}) >= %(min_tokens)s""",
        {"days": days, "project": project_id, "min_tokens": OBSERVED_MIN_TOKENS}).fetchall()
    return {r["model"]: r["cost"] / r["tokens"] * 1e6 for r in rows}


def models_seen(conn: psycopg.Connection, project_id: int | None = None) -> list[str]:
    """Models in usage, most calls first."""
    return [r["model"] for r in conn.execute(
        """SELECT model FROM usage
           WHERE model IS NOT NULL AND (%(project)s::integer IS NULL OR project_id = %(project)s)
           GROUP BY model ORDER BY COUNT(*) DESC, model""", {"project": project_id})]


def get_app_settings(conn: psycopg.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_settings")}


def set_app_setting(conn: psycopg.Connection, key: str, value: str | None) -> None:
    """Store a global setting; None or "" removes it."""
    if value is None or value == "":
        conn.execute("DELETE FROM app_settings WHERE key = %s", (key,))
    else:
        conn.execute("""INSERT INTO app_settings (key, value) VALUES (%s, %s)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""", (key, value))


def project_budgeting(conn: psycopg.Connection, project_id: int) -> dict | None:
    """A project's budgeting overrides (NULL = inherit the global setting)."""
    return conn.execute("SELECT budget_model, usd_per_mtok, hourly_rate FROM projects WHERE project_id = %s",
                        (project_id,)).fetchone()


def set_project_budgeting(conn: psycopg.Connection, project_id: int, model: str | None, usd_per_mtok: float | None,
                          hourly_rate: float | None) -> None:
    conn.execute("UPDATE projects SET budget_model = %s, usd_per_mtok = %s, hourly_rate = %s WHERE project_id = %s",
                 (model or None, usd_per_mtok, hourly_rate, project_id))


def ticket_effort(conn: psycopg.Connection, ticket_id: int) -> dict | None:
    return conn.execute("SELECT review_hours, by_hand_hours, entered_at FROM ticket_effort WHERE ticket_id = %s",
                        (ticket_id,)).fetchone()


def count_with_effort(conn: psycopg.Connection, ticket_ids: list[int]) -> int:
    """How many of `ticket_ids` have hand-entered hours (review or by hand), in one query."""
    if not ticket_ids:
        return 0
    return conn.execute(
        """SELECT COUNT(*) AS n FROM ticket_effort WHERE ticket_id = ANY(%s)
           AND (review_hours IS NOT NULL OR by_hand_hours IS NOT NULL)""", (ticket_ids,)).fetchone()["n"]


def set_ticket_effort(conn: psycopg.Connection, ticket_id: int, review_hours: float | None,
                      by_hand_hours: float | None) -> None:
    """Store hand-entered hours; both None removes the entry."""
    if review_hours is None and by_hand_hours is None:
        conn.execute("DELETE FROM ticket_effort WHERE ticket_id = %s", (ticket_id,))
    else:
        conn.execute(
            """INSERT INTO ticket_effort (ticket_id, review_hours, by_hand_hours) VALUES (%s, %s, %s)
               ON CONFLICT (ticket_id) DO UPDATE SET review_hours = EXCLUDED.review_hours,
                   by_hand_hours = EXCLUDED.by_hand_hours, entered_at = now()""",
            (ticket_id, review_hours, by_hand_hours))


def ticket_prs(conn: psycopg.Connection, ticket_id: int) -> list[dict]:
    return conn.execute("SELECT * FROM ticket_prs WHERE ticket_id = %s ORDER BY merged_at NULLS LAST, pr_number",
                        (ticket_id,)).fetchall()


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
