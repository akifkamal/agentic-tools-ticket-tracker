"""Aggregates for the dashboard and the summary API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import psycopg
from psycopg.types.json import Jsonb

from . import agent_models, auth, estimates
from .config import key_hash, key_id
from .activity import ACTIVITY_BUCKETS

TOKENS = "u.input_tokens + u.cache_read_tokens + u.cache_write_tokens + u.output_tokens"
AGENT_MODEL = agent_models.sql("u.model")   # the normalized model id of a usage row u (NULL = none)


PG_INT_MAX = 2**31 - 1  # projects.project_id is a Postgres integer


@dataclass
class Filters:
    start: date
    end: date                 # inclusive
    project_id: int | None = None
    agent: str | None = None

    @classmethod
    def parse(cls, start: str = "", end: str = "", project: str = "", agent: str = "", days: int = 30) -> "Filters":
        """ValueError for a bad date or project id, including ones `params()` or Postgres can't take: a date of
           date.max (the day after overflows) or before the default range fits, a project id outside 1..2**31-1."""
        end_d = date.fromisoformat(end) if end else datetime.now(timezone.utc).date()
        try:
            start_d = date.fromisoformat(start) if start else end_d - timedelta(days=days - 1)
        except OverflowError:
            raise ValueError("end is too early") from None
        if date.max in (start_d, end_d):
            raise ValueError("start/end is out of range")
        project_id = int(project) if project else None
        if project_id is not None and not 1 <= project_id <= PG_INT_MAX:
            raise ValueError("project is out of range")
        return cls(start_d, end_d, project_id, agent or None)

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
  COUNT(*) FILTER (WHERE u.cost_usd IS NULL) AS unpriced,
  COALESCE(SUM({TOKENS}) FILTER (WHERE u.wasted), 0)::bigint AS wasted_tokens,
  COALESCE(SUM(u.cost_usd) FILTER (WHERE u.wasted), 0)::double precision AS wasted_cost"""


def session_sums(rows: str, keys: tuple[str, ...] = ()) -> str:
    """A query giving `sessions`, `turns` and `session_seconds` per `keys` (no keys: exactly one row, over all of
       `rows`) from `rows`, a CTE of usage rows with `client_id`, `session_id` and the `keys` columns. Each distinct
       session counts once, and only top-level ones (`parent_id IS NULL`): subagent turns and time are not counted
       twice. Usage whose session row never synced adds nothing, and a session whose
       `last_seen_at` is before its `started_at` (client clock skew) adds no time. `session_seconds` is NULL without
       a session."""
    picked = "".join(f"k.{c}, " for c in keys)
    return f"""SELECT {picked}COUNT(s.session_id) AS sessions, COALESCE(SUM(s.turns), 0)::bigint AS turns,
                  EXTRACT(EPOCH FROM SUM(GREATEST(s.last_seen_at - s.started_at, interval '0')))::double precision
                    AS session_seconds
           FROM (SELECT DISTINCT {"".join(f"{c}, " for c in keys)}client_id, session_id FROM {rows}) k
           JOIN sessions s ON s.client_id = k.client_id AND s.session_id = k.session_id AND s.parent_id IS NULL
           GROUP BY {", ".join(f"k.{c}" for c in keys) or "()"}"""


def totals(conn: psycopg.Connection, f: Filters) -> dict:
    return conn.execute(
        f"""WITH f AS (SELECT u.* FROM usage u WHERE {WHERE}), ss AS ({session_sums("f")})
            SELECT {SUMS}, COUNT(DISTINCT u.ticket_id) AS tickets, COUNT(DISTINCT u.client_id) AS clients,
                   COUNT(DISTINCT u.project_id) AS projects, (SELECT turns FROM ss) AS turns
            FROM f u""", f.params()).fetchone()


def by_ticket(conn: psycopg.Connection, f: Filters) -> list[dict]:
    """One row per project and ticket (ticket fields are NULL for usage recorded without a ticket). `sessions`
       counts every session, subagents included; `turns` only top-level ones (`session_sums`)."""
    return conn.execute(
        f"""WITH f AS (SELECT u.* FROM usage u WHERE {WHERE}),
                 ss AS ({session_sums("f", ("project_id", "ticket_id"))})
            SELECT p.project_id, p.provider, p.repo, p.web_url AS project_url,
                   t.ticket_id, t.ticket, t.title, t.url AS ticket_url, t.state, t.validation_status,
                   t.validation_error, COUNT(DISTINCT (u.client_id, u.session_id)) AS sessions,
                   COALESCE(ss.turns, 0) AS turns, {SUMS}
            FROM f u JOIN projects p ON p.project_id = u.project_id
            LEFT JOIN tickets t ON t.ticket_id = u.ticket_id
            LEFT JOIN ss ON ss.project_id = u.project_id AND ss.ticket_id IS NOT DISTINCT FROM u.ticket_id
            GROUP BY p.project_id, t.ticket_id, ss.turns
            ORDER BY p.repo, cost DESC, tokens DESC""", f.params()).fetchall()


def activity(conn: psycopg.Connection, f: Filters) -> list[dict]:
    """The filtered usage summed per time bucket, person, agent, model and ticket (docs/prd/activity-flow.md, D1):
       `bucket` (0..ACTIVITY_BUCKETS-1, equal slices of `f`'s range), `user_name`, `host`, `agent`, `model`,
       `ticket_id`, `ticket`, `repo`, `calls`, `tokens`, `cost`. Ticket-less usage keeps its project's `repo`;
       `activity.graph` merges it into one node."""
    params = f.params()
    step = (params["end"] - params["start"]).total_seconds() / ACTIVITY_BUCKETS  # > 0: the range is >= 1 day
    return conn.execute(
        f"""SELECT LEAST(%(last)s, floor(extract(epoch FROM u.recorded_at - %(start)s) / %(step)s))::int AS bucket,
                   c.user_name, c.host, u.agent, u.model, u.ticket_id, t.ticket, p.repo,
                   COUNT(*) AS calls, COALESCE(SUM({TOKENS}), 0)::bigint AS tokens,
                   COALESCE(SUM(u.cost_usd), 0)::double precision AS cost
            FROM usage u
            JOIN clients c ON c.client_id = u.client_id
            JOIN projects p ON p.project_id = u.project_id
            LEFT JOIN tickets t ON t.ticket_id = u.ticket_id
            WHERE {WHERE}
            GROUP BY 1, c.user_name, c.host, u.agent, u.model, u.ticket_id, t.ticket, p.repo
            ORDER BY 1""", {**params, "step": step, "last": ACTIVITY_BUCKETS - 1}).fetchall()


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


NO_TICKET = "UNTRACKED"  # the client's "work without a ticket" marker; never validated
TICKET_MAX = 256  # a ticket name's length, as the sync API caps it


def ensure_ticket(conn: psycopg.Connection, project_id: int, name: str) -> dict:
    """The ticket `name` (already provider-normalized) of the project, created if missing ('pending' validation,
       'none' for NO_TICKET): ticket_id, title, validation_status."""
    return conn.execute(
        """INSERT INTO tickets (project_id, ticket, validation_status) VALUES (%s, %s, %s)
           ON CONFLICT (project_id, ticket) DO UPDATE SET ticket = EXCLUDED.ticket
           RETURNING ticket_id, title, validation_status""",
        (project_id, name, "none" if name == NO_TICKET else "pending")).fetchone()


def ticket_breakdown(conn: psycopg.Connection, ticket_id: int, f: Filters) -> dict:
    params = {**f.params(), "ticket": ticket_id}
    where = f"u.ticket_id = %(ticket)s AND {WHERE}"
    return {
        "totals": conn.execute(
            f"""WITH f AS (SELECT u.* FROM usage u WHERE {where}), ss AS ({session_sums("f")})
                SELECT {SUMS}, (SELECT turns FROM ss) AS turns FROM f u""", params).fetchone(),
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


def ticket_lifetime(conn: psycopg.Connection, ticket_id: int) -> dict:
    """`SUMS` and `session_sums` over all of the ticket's usage: no date, project or agent filter (the ticket
       page's summary)."""
    return conn.execute(
        f"""WITH f AS (SELECT u.* FROM usage u WHERE u.ticket_id = %s), ss AS ({session_sums("f")})
            SELECT sums.*, ss.* FROM (SELECT {SUMS} FROM f u) sums, ss""",
        (ticket_id,)).fetchone()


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
                  ok.features, ok.scorer_version, ok.late, ok.scored_at,
                  CASE WHEN ok.score_id IS NULL THEN err.error END AS error
           FROM tickets t
           LEFT JOIN LATERAL (SELECT s.score_id, s.answers, s.features, s.scorer_version, s.late, s.scored_at
                              FROM ticket_scores s
                              WHERE s.ticket_id = t.ticket_id AND s.error IS NULL
                              ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) ok ON true
           LEFT JOIN LATERAL (SELECT s.error FROM ticket_scores s
                              WHERE s.ticket_id = t.ticket_id AND s.error IS NOT NULL
                              ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) err ON true"""


def latest_scores(conn: psycopg.Connection, project_id: int) -> list[dict]:
    """Every open ticket of the project with its latest successful score (answers, features, scorer_version, late,
    scored_at; error NULL), or, without one, its latest error (answers NULL); tickets never scored have both NULL."""
    return conn.execute(f"{LATEST_SCORE} WHERE t.project_id = %s AND t.state = 'open' ORDER BY t.ticket_id",
                        (project_id,)).fetchall()


def open_scored_issues(conn: psycopg.Connection, project_id: int, limit: int) -> list[dict]:
    """`latest_scores`' rows of the project's open tickets that have a successful score, newest tickets first, at
    most `limit` (the sync response's estimates)."""
    return conn.execute(f"{LATEST_SCORE} WHERE t.project_id = %s AND t.state = 'open' AND ok.score_id IS NOT NULL "
                        "ORDER BY t.ticket_id DESC LIMIT %s", (project_id, limit)).fetchall()


def sync_estimate_projects(conn: psycopg.Connection, project_ids) -> list[dict]:
    """Of these projects, the GitHub ones with estimates enabled (project_id, repo), by repo."""
    if not project_ids:
        return []
    return conn.execute("SELECT project_id, repo FROM projects WHERE project_id = ANY(%s) AND provider = 'github' "
                        "AND estimates_enabled ORDER BY repo", (list(project_ids),)).fetchall()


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
                         SUM({TOKENS})::bigint AS tokens,
                         COALESCE(SUM({TOKENS}) FILTER (WHERE NOT u.wasted), 0)::bigint AS useful_tokens,
                         SUM(u.cost_usd)::double precision AS cost,
                         COUNT(*) FILTER (WHERE u.cost_usd IS NULL) AS unpriced
                  FROM usage u JOIN tickets ct ON ct.ticket_id = u.ticket_id AND ct.state = 'closed'
                  WHERE (%(project)s::integer IS NULL OR ct.project_id = %(project)s)
                  GROUP BY u.ticket_id) u USING (ticket_id)
            JOIN LATERAL (SELECT s.score_id, s.answers, s.features, s.scorer_version FROM ticket_scores s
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
    name, the project's provider and repo, the baseline answers, features and scorer_version, actual tokens, cost and `unpriced` (usage rows
    without a cost, so the cost is a lower bound). Only closed tickets' usage is aggregated, and with `project_id`
    only that project's.

    With `prs_due_limit`, only GitHub tickets whose PR signals were never fetched or are older than 7 days, at
    most that many, least recently fetched first (the PR signals collector's queue); those rows also carry the
    project's encrypted token."""
    columns = ("t.ticket_id, t.ticket, t.project_id, p.provider, p.repo, b.answers, b.features, b.scorer_version, "
               "u.tokens, u.cost, u.unpriced")
    if prs_due_limit is None:
        return conn.execute(FINISHED.format(columns=columns) + " ORDER BY t.ticket_id",
                            _finished_params(project_id)).fetchall()
    return conn.execute(
        FINISHED.format(columns=columns + ", p.token_enc")
        + """ AND p.provider = 'github'
              AND (t.prs_fetched_at IS NULL OR t.prs_fetched_at < now() - make_interval(days => %(refetch_days)s))
            ORDER BY t.prs_fetched_at NULLS FIRST, t.ticket_id LIMIT %(limit)s""",
        _finished_params(project_id, refetch_days=PRS_REFETCH_DAYS, limit=prs_due_limit)).fetchall()


TRENDS = f"""WITH per_ticket AS (
                SELECT u.ticket_id, MAX(u.recorded_at) AS finished_at, SUM({TOKENS})::bigint AS tokens
                FROM usage u JOIN tickets t ON t.ticket_id = u.ticket_id
                WHERE t.validation_status <> 'none' AND (%(project)s::integer IS NULL OR t.project_id = %(project)s)
                GROUP BY u.ticket_id
                HAVING MAX(u.recorded_at) >= %(start)s AND MAX(u.recorded_at) < %(end)s
                   AND MAX(u.recorded_at) <= now() - make_interval(days => %(days)s)),
            tu AS (SELECT u.* FROM usage u JOIN per_ticket USING (ticket_id)),
            ss AS ({session_sums("tu", ("ticket_id",))}),
            finished AS (
                SELECT p.finished_at, p.tokens, COALESCE(ss.sessions, 0) AS sessions, COALESCE(ss.turns, 0) AS turns,
                       COALESCE(ss.session_seconds, 0) / 3600 AS hours
                FROM per_ticket p LEFT JOIN ss USING (ticket_id))"""


def _percentiles(*fractions: float) -> str:
    return ", ".join(f"percentile_cont({q}) WITHIN GROUP (ORDER BY {c})::double precision AS {c}_p{round(q * 100)}"
                     for c in ("turns", "tokens", "sessions", "hours") for q in fractions)


def ticket_trends(conn: psycopg.Connection, f: Filters) -> list[dict]:
    """Per-ticket effort by finish week (Monday, UTC), for weeks with a finished ticket: `week` (a date),
       `tickets`, and `<turns|tokens|sessions|hours>_<p50|p75>`. A ticket is finished after FINISHED_DAYS without
       usage and its finish date (its last usage) must fall in `f`'s range; its effort is over all of its usage,
       whatever the range. UNTRACKED tickets and ticket-less usage are left out; `f.agent` is ignored.
       Sessions, turns and hours follow `session_sums` (top-level sessions only; none counts as 0)."""
    return conn.execute(
        f"""{TRENDS}
            SELECT date_trunc('week', finished_at AT TIME ZONE 'UTC')::date AS week, COUNT(*) AS tickets,
                   {_percentiles(0.5, 0.75)}
            FROM finished GROUP BY 1 ORDER BY 1""", {**f.params(), "days": FINISHED_DAYS}).fetchall()


def trend_summary(conn: psycopg.Connection, f: Filters) -> dict:
    """`ticket_trends`' tickets over the whole range: `tickets` and the `_p50` medians (None without tickets)."""
    return conn.execute(f"{TRENDS} SELECT COUNT(*) AS tickets, {_percentiles(0.5)} FROM finished",
                        {**f.params(), "days": FINISHED_DAYS}).fetchone()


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


def _top_model(where: str) -> str:
    """A query for the normalized model with the most tokens in the usage rows u matching `where` (usage without a
    model ignored, ties by name). Tokens are summed per raw model first, so only the few distinct ids get
    normalized, not every row."""
    model = agent_models.sql("x.model")
    return f"""SELECT {model} AS model
               FROM (SELECT u.model, SUM({TOKENS}) AS tokens FROM usage u
                     WHERE {where} AND u.model IS NOT NULL GROUP BY u.model) x
               WHERE {model} IS NOT NULL
               GROUP BY 1 ORDER BY SUM(x.tokens) DESC, 1 LIMIT 1"""


def dominant_model(ticket: str) -> str:
    """A scalar subquery: the agent model of the ticket whose id is the SQL expression `ticket`, i.e. the normalized
    model with the most tokens in its usage (subagents included, usage without a model ignored, ties by name)."""
    return f"({_top_model(f'u.ticket_id = {ticket}')})"


def ticket_agent_models(conn: psycopg.Connection, ticket_ids) -> dict[int, str]:
    """{ticket_id: agent model} (`dominant_model`); tickets without modelled usage are left out."""
    ids = list(ticket_ids)
    if not ids:
        return {}
    rows = conn.execute(f"""SELECT t.ticket_id, {dominant_model("t.ticket_id")} AS model
                            FROM unnest(%s::integer[]) AS t(ticket_id)""", (ids,)).fetchall()
    return {r["ticket_id"]: r["model"] for r in rows if r["model"] is not None}


def main_model(conn: psycopg.Connection, project_id: int, days: int = 90) -> str | None:
    """A repo's main model: the normalized model with the most tokens in its usage of the last `days` days (ties by
    name), or None."""
    row = conn.execute(
        _top_model("u.project_id = %(project)s AND u.recorded_at >= now() - make_interval(days => %(days)s)"),
        {"project": project_id, "days": days}).fetchone()
    return row["model"] if row else None


def training_rows(conn: psycopg.Connection, project_id: int | None, kind: str,
                  scorer_version: str | None, agent_model: str | None = None) -> list[dict]:
    """The classifier's training rows (shape in `classifier`'s docstring, plus ticket_id, project_id and
    agent_model): the finished tickets of a project (None = every project, the pooled model) whose baseline score, as
    `finished_tickets` picks it, has `scorer_version`; with `agent_model`, only the tickets of that agent model.
    `tokens` (the label) is the ticket's useful tokens: its usage not marked wasted by an admin correction; the
    finished definition and history still count all of them (`total_tokens`). A ticket with no useful tokens is left
    out. Kind "review" keeps only tickets with
    hand-entered review hours above 0. Oldest finish first."""
    if scorer_version is None:
        return []
    columns = f"""t.ticket_id, t.project_id, b.answers, b.features, b.scorer_version,
                  u.useful_tokens AS tokens, u.tokens AS total_tokens, u.last_used AS finished_at,
                  (SELECT e.review_hours FROM ticket_effort e WHERE e.ticket_id = t.ticket_id) AS review_hours,
                  {dominant_model("t.ticket_id")} AS agent_model"""
    review = (" AND EXISTS (SELECT 1 FROM ticket_effort e WHERE e.ticket_id = t.ticket_id AND e.review_hours > 0)"
              if kind == "review" else "")
    query = FINISHED.format(columns=columns) + " AND b.scorer_version = %(version)s AND u.useful_tokens > 0" + review
    if agent_model is not None:
        query = f"SELECT * FROM ({query}) r WHERE r.agent_model = %(agent_model)s"
    return conn.execute(query + " ORDER BY finished_at, ticket_id",
                        _finished_params(project_id, version=scorer_version, agent_model=agent_model)).fetchall()


def model_scopes_with_finished(conn: psycopg.Connection, project_id: int | None = None) -> list[tuple[int, str]]:
    """(project_id, agent model) of every repo × model scope (with `project_id`, of that project only) with at least
    one finished ticket (any baseline version); tickets without an agent model belong to none."""
    query = FINISHED.format(columns=f"t.project_id, {dominant_model('t.ticket_id')} AS agent_model")
    return [(r["project_id"], r["agent_model"]) for r in conn.execute(
        f"""SELECT DISTINCT project_id, agent_model FROM ({query}) r
            WHERE agent_model IS NOT NULL ORDER BY 1, 2""", _finished_params(project_id))]


def predictable_scores(conn: psycopg.Connection) -> list[dict]:
    """The scores predictions are recorded for (stage 6): of every open ticket without usage in a project with
    estimates enabled, its latest successful score, unless that one is late (project_id, ticket_id, score_id, answers,
    features, scorer_version). By project, then ticket."""
    return conn.execute(
        """SELECT t.project_id, t.ticket_id, s.score_id, s.answers, s.features, s.scorer_version
           FROM tickets t
           JOIN projects p USING (project_id)
           JOIN LATERAL (SELECT s.score_id, s.answers, s.features, s.scorer_version, s.late FROM ticket_scores s
                         WHERE s.ticket_id = t.ticket_id AND s.error IS NULL
                         ORDER BY s.scored_at DESC, s.score_id DESC LIMIT 1) s ON true
           WHERE t.state = 'open' AND p.estimates_enabled AND NOT s.late
             AND NOT EXISTS (SELECT 1 FROM usage u WHERE u.ticket_id = t.ticket_id)
           ORDER BY t.project_id, t.ticket_id""").fetchall()


def record_prediction(conn: psycopg.Connection, ticket_id: int, score_id: int, kind: str, source: str,
                      value: float, model_id: int | None = None) -> bool:
    """Store one recorded prediction, once per score, kind, source and model; True when it was new. An existing one
    is skipped before the insert, so passes that find nothing new draw no ids from the sequence (ON CONFLICT alone
    would draw one per attempt); ON CONFLICT still covers a concurrent insert."""
    return conn.execute(
        """INSERT INTO ticket_predictions (ticket_id, score_id, kind, source, model_id, value)
           SELECT %(ticket)s, %(score)s, %(kind)s, %(source)s, %(model)s, %(value)s
           WHERE NOT EXISTS (SELECT 1 FROM ticket_predictions
                             WHERE score_id = %(score)s AND kind = %(kind)s AND source = %(source)s
                               AND coalesce(model_id, 0) = coalesce(%(model)s::integer, 0))
           ON CONFLICT (score_id, kind, source, coalesce(model_id, 0)) DO NOTHING""",
        {"ticket": ticket_id, "score": score_id, "kind": kind, "source": source, "model": model_id,
         "value": value}).rowcount == 1


def _prediction(source: str, scope: bool = False) -> str:
    """A scalar subquery: the latest `source` prediction of kind %(kind)s of a finished row `f`'s baseline score
    recorded before the ticket's first usage; with `scope`, only one made by a model of the scope (any version)."""
    models = ("""AND p.model_id IN (SELECT m.model_id FROM ticket_models m
                                    WHERE m.kind = %(kind)s AND m.project_id IS NOT DISTINCT FROM %(project)s
                                      AND m.agent_model IS NOT DISTINCT FROM %(agent_model)s::text)"""
              if scope else "")
    return f"""(SELECT p.value FROM ticket_predictions p
                WHERE p.score_id = f.score_id AND p.kind = %(kind)s AND p.source = '{source}'
                  -- the server's recorded_at against the client's usage time; predictable_scores already made
                  -- sure no usage of the ticket was on the server when the prediction was recorded
                  AND p.recorded_at < f.first_used {models}
                ORDER BY p.recorded_at DESC, p.prediction_id DESC LIMIT 1)"""


def shadow_rows(conn: psycopg.Connection, kind: str, project_id: int | None, agent_model: str | None,
                window: int) -> list[dict]:
    """The rows of a scope's shadow check (stage 6; project_id and agent_model None = pooled): finished tickets (as
    `finished_tickets` defines them; kind "review": with hand-entered review hours above 0) of the scope (repo × model:
    that project's tickets whose agent model is `agent_model`; pooled: all) whose baseline score has, recorded before
    the ticket's first usage, a prediction from a model of the scope (any version) and a baseline estimate (history,
    else the decider guess; review: the decider). Each row: ticket_id, finished_at, `classifier` and `baseline` (the
    latest of each) and `actual` (useful tokens, i.e. not marked wasted, as `training_rows` labels them; or review
    hours). The newest `window` by finish time, oldest first."""
    columns = f"""t.ticket_id, b.score_id, u.first_used, u.last_used AS finished_at, u.useful_tokens AS tokens,
                  (SELECT e.review_hours FROM ticket_effort e WHERE e.ticket_id = t.ticket_id) AS review_hours,
                  {dominant_model("t.ticket_id")} AS agent_model"""
    actual = "f.review_hours" if kind == "review" else "f.tokens"
    model = "" if agent_model is None else "AND f.agent_model = %(agent_model)s"
    if kind == "review":
        baseline = _prediction("decider")
    else:
        baseline = f"COALESCE({_prediction('history')}, {_prediction('decider')})"
    rows = conn.execute(
        f"""SELECT * FROM (
                SELECT f.ticket_id, f.finished_at, {actual}::double precision AS actual,
                       {_prediction("classifier", scope=True)} AS classifier, {baseline} AS baseline
                FROM ({FINISHED.format(columns=columns)}) f
                WHERE {actual} > 0 {model}) r
            WHERE classifier IS NOT NULL AND baseline IS NOT NULL
            ORDER BY finished_at DESC, ticket_id DESC LIMIT %(window)s""",
        _finished_params(project_id, kind=kind, agent_model=agent_model, window=window)).fetchall()
    return rows[::-1]


MODEL_SCOPE_COLUMNS = ("kind, project_id, agent_model, n, error_classifier, error_baseline, win_share, live, "
                       "live_since, checked_at")


def model_scope(conn: psycopg.Connection, kind: str, project_id: int | None,
                agent_model: str | None = None) -> dict | None:
    """A scope's stored shadow check of `kind` (project_id and agent_model None = pooled); None before its first."""
    return conn.execute(f"SELECT {MODEL_SCOPE_COLUMNS} FROM model_scopes WHERE {SCOPE}",
                        {"kind": kind, "project": project_id, "agent_model": agent_model}).fetchone()


def save_model_scope(conn: psycopg.Connection, kind: str, project_id: int | None, agent_model: str | None, *,
                     n: int, error_classifier: float | None, error_baseline: float | None, win_share: float | None,
                     live: bool) -> dict:
    """Store a scope's shadow check (checked now); `live_since` is set when it turns live, kept while it stays live
    and cleared when it goes back. Returns the stored row."""
    return conn.execute(
        f"""INSERT INTO model_scopes AS ms (kind, project_id, agent_model, n, error_classifier, error_baseline,
                                            win_share, live, live_since, checked_at)
            VALUES (%(kind)s, %(project)s, %(agent_model)s, %(n)s, %(error_classifier)s, %(error_baseline)s,
                    %(win_share)s, %(live)s, CASE WHEN %(live)s THEN now() END, now())
            ON CONFLICT (kind, coalesce(project_id, 0), coalesce(agent_model, '')) DO UPDATE
               SET n = EXCLUDED.n, error_classifier = EXCLUDED.error_classifier,
                   error_baseline = EXCLUDED.error_baseline, win_share = EXCLUDED.win_share, live = EXCLUDED.live,
                   live_since = CASE WHEN EXCLUDED.live THEN COALESCE(ms.live_since, now()) END,
                   checked_at = EXCLUDED.checked_at
            RETURNING {MODEL_SCOPE_COLUMNS}""",
        {"kind": kind, "project": project_id, "agent_model": agent_model, "n": n,
         "error_classifier": error_classifier, "error_baseline": error_baseline, "win_share": win_share,
         "live": live}).fetchone()


def scopes_with_models(conn: psycopg.Connection) -> list[tuple[int | None, str | None]]:
    """(project_id, agent_model) of every stage 6 scope (repo × model, or pooled: both None) with a model row of
    either kind, failed ones included; retired per-repo rows don't count."""
    return [(r["project_id"], r["agent_model"]) for r in conn.execute(
        """SELECT DISTINCT project_id, agent_model FROM ticket_models
           WHERE (project_id IS NULL) = (agent_model IS NULL)
           ORDER BY project_id NULLS LAST, agent_model""")]


def latest_scorer_version(conn: psycopg.Connection) -> str | None:
    """The `scorer_version` of the newest successful score anywhere."""
    row = conn.execute("""SELECT scorer_version FROM ticket_scores WHERE error IS NULL
                          ORDER BY scored_at DESC, score_id DESC LIMIT 1""").fetchone()
    return row["scorer_version"] if row else None


MODEL_COLUMNS = """model_id, kind, project_id, agent_model, version, scorer_version, trained_at, n_rows, n_train,
                   n_holdout, error_candidate, error_current, current_source, promoted, active, sklearn_version, meta,
                   error"""
# A model scope: (project_id, agent_model); both None = pooled, a project with agent_model None = a retired stage 3
# per-repo scope.
SCOPE_ROWS = "project_id IS NOT DISTINCT FROM %(project)s AND agent_model IS NOT DISTINCT FROM %(agent_model)s::text"
SCOPE = f"kind = %(kind)s AND {SCOPE_ROWS}"


def active_model(conn: psycopg.Connection, kind: str, project_id: int | None, *,
                 agent_model: str | None = None) -> dict | None:
    """The active model of a kind and scope (project_id and agent_model None = pooled), with its blob; None
    without one."""
    return conn.execute(f"SELECT {MODEL_COLUMNS}, blob FROM ticket_models WHERE {SCOPE} AND active",
                        {"kind": kind, "project": project_id, "agent_model": agent_model}).fetchone()


def last_model(conn: psycopg.Connection, kind: str, project_id: int | None, scorer_version: str, *,
               agent_model: str | None = None) -> dict | None:
    """The newest model row (failed trainings included) of a kind and scope for `scorer_version`, without its
    blob: its `n_rows` is what the next training is counted from."""
    return conn.execute(
        f"""SELECT {MODEL_COLUMNS} FROM ticket_models WHERE {SCOPE} AND scorer_version = %(version)s
            ORDER BY version DESC LIMIT 1""",
        {"kind": kind, "project": project_id, "agent_model": agent_model, "version": scorer_version}).fetchone()


def save_retrain_outcome(conn: psycopg.Connection, project_id: int | None, message: str | None,
                         error: str | None) -> None:
    """Store a scope's (project_id None = pooled) latest "retrain now" outcome lines; `queued_at` is kept."""
    conn.execute("""INSERT INTO retrain_outcomes (scope, message, error, at) VALUES (%s, %s, %s, now())
                    ON CONFLICT (scope) DO UPDATE SET message = EXCLUDED.message, error = EXCLUDED.error,
                                                      at = EXCLUDED.at""", (project_id or 0, message, error))


def queue_retrain(conn: psycopg.Connection, project_id: int | None) -> tuple[datetime | None, datetime]:
    """Mark a scope's "retrain now" as queued for a worker; the previous outcome stays until the new one is saved.
       Returns (the previous queued_at, the new one), for `unqueue_retrain`."""
    previous = conn.execute("SELECT queued_at FROM retrain_outcomes WHERE scope = %s FOR UPDATE",
                            (project_id or 0,)).fetchone()
    row = conn.execute("""INSERT INTO retrain_outcomes (scope, queued_at) VALUES (%s, now())
                          ON CONFLICT (scope) DO UPDATE SET queued_at = EXCLUDED.queued_at
                          RETURNING queued_at""", (project_id or 0,)).fetchone()
    return (previous["queued_at"] if previous else None), row["queued_at"]


def unqueue_retrain(conn: psycopg.Connection, project_id: int | None, queued: tuple[datetime | None, datetime]) -> None:
    """Undo `queue_retrain` (the job couldn't be queued): restore the previous queued_at, and drop a row the queue
       created. Left alone when another retrain was queued, or an outcome saved, since."""
    previous, ours = queued
    conn.execute("UPDATE retrain_outcomes SET queued_at = %s WHERE scope = %s AND queued_at = %s",
                 (previous, project_id or 0, ours))
    conn.execute("""DELETE FROM retrain_outcomes WHERE scope = %s AND queued_at IS NULL AND at IS NULL
                    AND message IS NULL AND error IS NULL""", (project_id or 0,))


RETRAIN_STALE = timedelta(minutes=30)  # a queued retrain with no outcome after this long never reported back


def retrain_outcome(conn: psycopg.Connection, project_id: int | None) -> dict | None:
    """A scope's latest "retrain now" outcome (message, error, at, queued_at, `pending`: queued after the last
       outcome, or with none yet, within `RETRAIN_STALE`, and `stale`: the same but queued longer ago, e.g. lost
       with the broker or a killed worker); None when there was none. now() is transaction time, so a queue and an
       outcome stored in one transaction are not pending."""
    return conn.execute("""SELECT message, error, at, queued_at, waiting AND queued_at > now() - %(stale)s AS pending,
                                  waiting AND queued_at <= now() - %(stale)s AS stale
                           FROM (SELECT *, queued_at IS NOT NULL AND (at IS NULL OR queued_at > at) AS waiting
                                 FROM retrain_outcomes WHERE scope = %(scope)s) r""",
                        {"scope": project_id or 0, "stale": RETRAIN_STALE}).fetchone()


def claim_retry(conn: psycopg.Connection, name: str, seconds: int) -> bool:
    """Claim job `name`'s next self-retry, due in `seconds`: True (and `job_state.retry_at` set) unless one is
       pending already, i.e. its `retry_at` hasn't passed. The caller queues the retry only on True."""
    return conn.execute("""INSERT INTO job_state (name, retry_at) VALUES (%s, now() + make_interval(secs => %s))
                           ON CONFLICT (name) DO UPDATE SET retry_at = EXCLUDED.retry_at
                           WHERE job_state.retry_at IS NULL OR job_state.retry_at <= now()
                           RETURNING retry_at""", (name, seconds)).fetchone() is not None


LOGIN_FORGET = timedelta(seconds=auth.LOGIN_FORGET_SECONDS)
# auth.login_delay in SQL, for a failure count `{f}` (the cap is checked before the power, so no overflow).
LOGIN_DELAY_SQL = """CASE WHEN {f} < %(free)s THEN 0 WHEN {f} - %(free)s >= %(steps)s THEN %(max)s
                          ELSE LEAST(power(2, {f} - %(free)s)::integer, %(max)s) END"""
LOGIN_PARAMS = {"free": auth.LOGIN_FREE_FAILURES, "max": auth.LOGIN_MAX_DELAY_SECONDS,
                "steps": auth.LOGIN_CAP_STEPS, "forget": LOGIN_FORGET}


LOGIN_LOCK = 0x7454_4c67  # first key of the per-IP failed-login advisory lock (the second: hashtext(ip))


def lock_login_ip(conn: psycopg.Connection, ip: str) -> None:
    """Serialise `ip`'s credential attempts until the transaction ends, so a parallel burst can't all pass
       `login_wait` before the first failure is recorded (R7). Take it first in the guard's transaction."""
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (LOGIN_LOCK, ip))


def login_wait(conn: psycopg.Connection, ip: str) -> int | None:
    """Whole seconds (>= 1, rounded up) until `ip` may try to log in again, or None when it may now. A row older
       than the forget window counts as none (docs/prd/dashboard-login.md R2-R4)."""
    row = conn.execute("""SELECT ceil(extract(epoch FROM next_at - now()))::integer AS wait FROM login_failures
                          WHERE ip = %(ip)s AND next_at > now() AND last_at > now() - %(forget)s""",
                       {**LOGIN_PARAMS, "ip": ip}).fetchone()
    return row["wait"] if row else None


def record_login_failure(conn: psycopg.Connection, ip: str) -> tuple[int, int]:
    """Count a failed login from `ip` in one atomic upsert (R7): back to 1 after the forget window, else one more;
       `next_at` = now() + the delay for the new count. Then drops every forgotten row, in the same transaction.
       Returns (the new count, the delay in seconds)."""
    failures = ("CASE WHEN login_failures.last_at <= now() - %(forget)s THEN 1 "
                "ELSE login_failures.failures + 1 END")
    with conn.transaction():
        row = conn.execute(
            f"""INSERT INTO login_failures AS login_failures (ip, failures, last_at, next_at)
                VALUES (%(ip)s, 1, now(), now() + make_interval(secs => {LOGIN_DELAY_SQL.format(f="1")}))
                ON CONFLICT (ip) DO UPDATE SET
                    failures = {failures}, last_at = now(),
                    next_at = now() + make_interval(secs => {LOGIN_DELAY_SQL.format(f=f"({failures})")})
                RETURNING failures, extract(epoch FROM next_at - last_at)::integer AS delay""",
            {**LOGIN_PARAMS, "ip": ip}).fetchone()
        # SKIP LOCKED: rows another IP's attempt holds are left for a later sweep (else two sweeps can deadlock).
        conn.execute("""DELETE FROM login_failures WHERE ip IN (
                            SELECT ip FROM login_failures WHERE last_at <= now() - %s FOR UPDATE SKIP LOCKED)""",
                     (LOGIN_FORGET,))
    return row["failures"], row["delay"]


def clear_login_failures(conn: psycopg.Connection, ip: str) -> None:
    """Forget `ip`'s failed logins (a successful login, R4)."""
    conn.execute("DELETE FROM login_failures WHERE ip = %s", (ip,))


def models_for(conn: psycopg.Connection, project_id: int | None, *, agent_model: str | None = None) -> list[dict]:
    """Every model row of one scope (project_id and agent_model None = the pooled models), without blobs: by kind,
    newest first."""
    return conn.execute(
        f"""SELECT {MODEL_COLUMNS} FROM ticket_models WHERE {SCOPE_ROWS}
            ORDER BY kind DESC, version DESC""", {"project": project_id, "agent_model": agent_model}).fetchall()


def project_models(conn: psycopg.Connection, project_id: int | None) -> list[dict]:
    """Every model row of a project's scopes (its repo × model scopes and retired per-repo rows, agent_model None
    first), or with project_id None the pooled ones, without blobs: by agent model, kind, newest first."""
    return conn.execute(
        f"""SELECT {MODEL_COLUMNS} FROM ticket_models WHERE project_id IS NOT DISTINCT FROM %(project)s
              AND (%(project)s::integer IS NOT NULL OR agent_model IS NULL)
            ORDER BY agent_model NULLS FIRST, kind DESC, version DESC""", {"project": project_id}).fetchall()


def project_model_scopes(conn: psycopg.Connection, project_id: int | None) -> list[dict]:
    """The stored shadow checks of a project's scopes (project_id None: the pooled scope's), every kind."""
    return conn.execute(
        f"""SELECT {MODEL_SCOPE_COLUMNS} FROM model_scopes WHERE project_id IS NOT DISTINCT FROM %(project)s
              AND (%(project)s::integer IS NOT NULL OR agent_model IS NULL)
            ORDER BY agent_model NULLS FIRST, kind DESC""", {"project": project_id}).fetchall()


def save_model(conn: psycopg.Connection, *, kind: str, project_id: int | None, scorer_version: str, n_rows: int,
               sklearn_version: str, agent_model: str | None = None, n_train: int | None = None,
               n_holdout: int | None = None, error_candidate: float | None = None, error_current: float | None = None,
               current_source: str | None = None, promoted: bool = False, blob: bytes | None = None,
               meta: dict | None = None, error: str | None = None) -> dict:
    """Store a model row as the next version of its kind and scope (project_id, agent_model; both None = pooled);
    returns its model_id and version. A promoted
    model becomes the active one: the previous active model of that kind and scope is deactivated in the same
    transaction (an advisory lock per kind and scope serialises concurrent saves)."""
    scope = {"kind": kind, "project": project_id, "agent_model": agent_model}
    with conn.transaction():
        conn.execute("""SELECT pg_advisory_xact_lock(
                            hashtext('ticket_models:' || %(kind)s || ':' || coalesce(%(agent_model)s::text, '')),
                            coalesce(%(project)s::integer, 0))""", scope)
        if promoted:
            conn.execute(f"UPDATE ticket_models SET active = false WHERE {SCOPE} AND active", scope)
        return conn.execute(
            f"""INSERT INTO ticket_models (kind, project_id, agent_model, version, scorer_version, n_rows, n_train,
                    n_holdout, error_candidate, error_current, current_source, promoted, active, sklearn_version,
                    blob, meta, error)
                SELECT %(kind)s, %(project)s::integer, %(agent_model)s::text, COALESCE(MAX(version), 0) + 1,
                       %(scorer_version)s,
                       %(n_rows)s::integer, %(n_train)s::integer, %(n_holdout)s::integer,
                       %(error_candidate)s::double precision, %(error_current)s::double precision,
                       %(current_source)s::text, %(promoted)s::boolean, %(promoted)s::boolean,
                       %(sklearn_version)s, %(blob)s::bytea, %(meta)s::jsonb, %(error)s::text
                FROM ticket_models WHERE {SCOPE}
                RETURNING model_id, version""",
            {**scope, "scorer_version": scorer_version, "n_rows": n_rows, "n_train": n_train,
             "n_holdout": n_holdout, "error_candidate": error_candidate, "error_current": error_current,
             "current_source": current_source, "promoted": promoted, "sklearn_version": sklearn_version,
             "blob": blob, "meta": None if meta is None else Jsonb(meta), "error": error}).fetchone()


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


# Budgets (stage 5). An admin budget is the row in ticket_admin_budgets; every change, the admin's and the clients',
# is also a budget_events row.
BUDGET_EVENT = "source, budget_usd, budget_tokens, set_at, set_by"


def set_admin_budget(conn: psycopg.Connection, ticket_id: int, usd: float | None, tokens: int | None,
                     set_by: str | None) -> None:
    """Set (or replace) a ticket's admin budget and record it in the history, in one transaction."""
    with conn.transaction():
        conn.execute(
            """INSERT INTO ticket_admin_budgets (ticket_id, budget_usd, budget_tokens, set_at, set_by)
               VALUES (%s, %s, %s, now(), %s)
               ON CONFLICT (ticket_id) DO UPDATE SET budget_usd = EXCLUDED.budget_usd,
                   budget_tokens = EXCLUDED.budget_tokens, set_at = EXCLUDED.set_at, set_by = EXCLUDED.set_by""",
            (ticket_id, usd, tokens, set_by))
        conn.execute("""INSERT INTO budget_events (ticket_id, source, budget_usd, budget_tokens, set_at, set_by)
                        VALUES (%s, 'admin', %s, %s, now(), %s)""", (ticket_id, usd, tokens, set_by))


def clear_admin_budget(conn: psycopg.Connection, ticket_id: int, set_by: str | None) -> bool:
    """Remove a ticket's admin budget and record 'admin cleared'; False (and nothing recorded) when it had none."""
    with conn.transaction():
        gone = conn.execute("DELETE FROM ticket_admin_budgets WHERE ticket_id = %s RETURNING ticket_id",
                            (ticket_id,)).fetchone()
        if gone:
            conn.execute("""INSERT INTO budget_events (ticket_id, source, set_at, set_by)
                            VALUES (%s, 'admin cleared', now(), %s)""", (ticket_id, set_by))
    return gone is not None


def ticket_budget(conn: psycopg.Connection, ticket_id: int) -> dict:
    """The ticket's budget in force and where it comes from:

    - in_force: the admin budget while one is active (source 'admin'), else the latest client event; None when
      neither exists (source, budget_usd, budget_tokens, set_at, set_by; None budgets = no limit of that kind)
    - is_admin: whether in_force is the admin budget
    - clients: each client's latest event (newest first) — the budgets an active admin budget overrides"""
    admin = conn.execute("""SELECT 'admin' AS source, budget_usd, budget_tokens, set_at, set_by
                            FROM ticket_admin_budgets WHERE ticket_id = %s""", (ticket_id,)).fetchone()
    clients = conn.execute(
        f"""SELECT * FROM (SELECT DISTINCT ON (client_id) client_id, {BUDGET_EVENT} FROM budget_events
                           WHERE ticket_id = %s AND client_id IS NOT NULL
                           ORDER BY client_id, set_at DESC, event_id DESC) latest
            ORDER BY set_at DESC""", (ticket_id,)).fetchall()
    return {"in_force": admin or (clients[0] if clients else None), "is_admin": admin is not None,
            "clients": clients}


def budget_history(conn: psycopg.Connection, ticket_id: int) -> list[dict]:
    """Every budget event of the ticket, newest first."""
    return conn.execute(f"""SELECT event_id, client_id, {BUDGET_EVENT} FROM budget_events WHERE ticket_id = %s
                            ORDER BY set_at DESC, event_id DESC""", (ticket_id,)).fetchall()


def budgets_for_project(conn: psycopg.Connection, project_id: int) -> dict[int, dict]:
    """ticket_id -> the budget in force (as `ticket_budget` picks it: budget_usd, budget_tokens, source, is_admin)
    for every ticket of the project that has one, in one query."""
    rows = conn.execute(
        """SELECT t.ticket_id, a.ticket_id IS NOT NULL AS is_admin,
                  CASE WHEN a.ticket_id IS NULL THEN e.budget_usd ELSE a.budget_usd END AS budget_usd,
                  CASE WHEN a.ticket_id IS NULL THEN e.budget_tokens ELSE a.budget_tokens END AS budget_tokens,
                  CASE WHEN a.ticket_id IS NULL THEN e.source ELSE 'admin' END AS source
           FROM tickets t
           LEFT JOIN ticket_admin_budgets a ON a.ticket_id = t.ticket_id
           LEFT JOIN LATERAL (SELECT be.budget_usd, be.budget_tokens, be.source FROM budget_events be
                              WHERE be.ticket_id = t.ticket_id AND be.client_id IS NOT NULL
                              ORDER BY be.set_at DESC, be.event_id DESC LIMIT 1) e ON true
           WHERE t.project_id = %s AND (a.ticket_id IS NOT NULL OR e.source IS NOT NULL)""",
        (project_id,)).fetchall()
    return {r["ticket_id"]: r for r in rows}


def admin_budgets_for_projects(conn: psycopg.Connection, project_ids) -> list[dict]:
    """The active admin budgets of every ticket of these projects (ticket, repo, budget_usd, budget_tokens, set_at,
    set_by), by repo and ticket."""
    if not project_ids:
        return []
    return conn.execute(
        """SELECT t.ticket, p.repo, a.budget_usd, a.budget_tokens, a.set_at, a.set_by
           FROM ticket_admin_budgets a JOIN tickets t USING (ticket_id) JOIN projects p USING (project_id)
           WHERE t.project_id = ANY(%s) ORDER BY p.repo, t.ticket""", (list(project_ids),)).fetchall()


# Dashboard API keys (docs/prd/api-credentials.md). The key itself is never stored: key_id binds clients,
# key_hash finds the key on a sync request.
# Session corrections (docs/prd/session-corrections.md). A slice is keyed by (client_id, root session_id, reported
# ticket); its correction (slice_corrections) is re-applied to the slice's usage rows by apply_corrections, which
# sets usage.ticket_id (the effective ticket every other query reads) and usage.wasted.
SESSION_DEPTH_MAX = 32       # parent_id hops followed; a cycle (which no client should send) ends there
SLICE_LOCK = 0x7454_536c     # first key of the per-client corrections lock (the second: hashtext of the client_id)
SLICES_SHOWN = 200           # slices(): the newest ones listed on the ticket page
# The reported ticket of usage row u. Rows from before corrections have none stored: they were never corrected, so
# it is their ticket_id (apply_corrections stores it once it moves one).
REPORTED = "COALESCE(u.reported_ticket_id, u.ticket_id)"

# The root of each distinct (client_id, session_id) of the CTE `{starts}`: parent_id followed up while the session
# row exists, so a session whose row hasn't synced (or whose parent's hasn't) ends the walk. Gives `roots`
# (client_id, session_id, root). Needs WITH RECURSIVE.
ROOTS = f"""up (client_id, session_id, cur, depth) AS (
    SELECT DISTINCT client_id, session_id, session_id, 0 FROM {{starts}}
    UNION ALL
    SELECT up.client_id, up.session_id, s.parent_id, up.depth + 1
    FROM up JOIN sessions s ON s.client_id = up.client_id AND s.session_id = up.cur
    WHERE s.parent_id IS NOT NULL AND up.depth < {SESSION_DEPTH_MAX}),
  roots AS (SELECT DISTINCT ON (client_id, session_id) client_id, session_id, cur AS root FROM up
            ORDER BY client_id, session_id, depth DESC)"""

# Every session of the trees under the `root`s of the CTE `{roots}` (client_id, root): the root itself (synced or
# not) and its descendants at any depth. Gives `tree` (client_id, session_id, root). Needs WITH RECURSIVE.
TREE = f"""tree (client_id, session_id, root, depth) AS (
    SELECT DISTINCT client_id, root, root, 0 FROM {{roots}}
    UNION ALL
    SELECT t.client_id, s.session_id, t.root, t.depth + 1
    FROM tree t JOIN sessions s ON s.client_id = t.client_id AND s.parent_id = t.session_id
    WHERE t.depth < {SESSION_DEPTH_MAX})"""


class _Keep:
    def __repr__(self) -> str:
        return "KEEP"


KEEP = _Keep()  # correct_slice: leave this field as it is


def apply_corrections(conn: psycopg.Connection, client_id, session_ids, from_ticket_id: int | None = None,
                      corrected_only: bool = False) -> int:
    """Re-derive the effective ticket (`COALESCE(to_ticket_id, reported ticket)`) and `wasted` of the usage rows
       in the whole trees (root and descendants) of a client's `session_ids`, from their slices' corrections; with
       `from_ticket_id`, only the rows reported under that ticket; with `corrected_only`, only the trees whose root
       has a correction (ingest: the other trees' rows are as reported after the upsert). Rows without a ticket are
       left alone, and only rows that change are written, with their reported ticket (`REPORTED`) stored, so a
       pre-upgrade row keeps its original. Returns how many were."""
    return conn.execute(
        f"""WITH RECURSIVE starts AS (SELECT %(client)s::uuid AS client_id, unnest(%(sessions)s::text[]) AS session_id),
                 {ROOTS.format(starts="starts")},
                 walked AS (SELECT * FROM roots r
                            WHERE NOT %(corrected)s OR EXISTS (SELECT 1 FROM slice_corrections c
                                                               WHERE c.client_id = r.client_id
                                                                 AND c.session_id = r.root)),
                 {TREE.format(roots="walked")},
                 target AS (
                   SELECT DISTINCT ON (u.client_id, u.usage_id) u.client_id, u.usage_id,
                          {REPORTED} AS reported_ticket_id,
                          COALESCE(c.to_ticket_id, {REPORTED}) AS ticket_id,
                          COALESCE(c.wasted, false) AS wasted
                   FROM tree t
                   JOIN usage u ON u.client_id = t.client_id AND u.session_id = t.session_id
                   LEFT JOIN slice_corrections c ON c.client_id = t.client_id AND c.session_id = t.root
                                                AND c.from_ticket_id = {REPORTED}
                   WHERE {REPORTED} IS NOT NULL
                     AND (%(from)s::integer IS NULL OR {REPORTED} = %(from)s)
                   ORDER BY u.client_id, u.usage_id, t.root)
            UPDATE usage u SET ticket_id = x.ticket_id, wasted = x.wasted, reported_ticket_id = x.reported_ticket_id
            FROM target x
            WHERE u.client_id = x.client_id AND u.usage_id = x.usage_id
              AND (u.ticket_id IS DISTINCT FROM x.ticket_id OR u.wasted IS DISTINCT FROM x.wasted)""",
        {"client": client_id, "sessions": list(session_ids), "from": from_ticket_id,
         "corrected": corrected_only}).rowcount


def lock_client_corrections(conn: psycopg.Connection, client_id) -> None:
    """Serializes a client's syncs with admin corrections of its slices, until the transaction ends."""
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (SLICE_LOCK, str(client_id)))


def correct_slice(conn: psycopg.Connection, client_id, session_id: str, from_ticket_id: int, *,
                  to_ticket_id=KEEP, wasted=KEEP, set_by: str | None, current_ticket_id: int | None = None) -> str:
    """Reassign the slice (client_id, root session_id, reported from_ticket_id) to `to_ticket_id` (its own reported
       ticket = undo the reassignment) and/or set its `wasted` flag; a field left at KEEP stays as it is. One
       transaction: the correction row is upserted (deleted when the slice ends up neither reassigned nor wasted),
       a slice_correction_events row records the change, and the slice's usage rows follow. Returns:

    - "ok": done (also when nothing changed; then nothing is written)
    - "unknown": no such slice (no usage reported under that ticket in that tree, or `session_id` isn't a root), or
      with `current_ticket_id`, its effective ticket is no longer that one (someone moved it meanwhile)
    - "no-remote": the root session row is missing or has no git remote (`repo_remote`), so its project may still
      change (PRD C2b)
    - "other-project": the target ticket isn't in the reported ticket's project

    Takes `lock_client_corrections` first, so it runs before or after a sync of the same client, never alongside
    it: a sync's new rows can't miss the correction, and the two can't deadlock on usage rows."""
    params = {"client": client_id, "session": session_id, "from": from_ticket_id, "current": current_ticket_id}
    with conn.transaction():
        lock_client_corrections(conn, client_id)
        root = conn.execute("""SELECT parent_id, repo_remote FROM sessions
                               WHERE client_id = %(client)s AND session_id = %(session)s FOR SHARE""",
                            params).fetchone()
        if root is not None and root["parent_id"] is not None:
            return "unknown"
        found = conn.execute(
            f"""WITH RECURSIVE roots AS (SELECT %(client)s::uuid AS client_id, %(session)s::text AS root),
                     {TREE.format(roots="roots")}
                SELECT COUNT(*) AS n, bool_or(u.ticket_id = %(current)s) AS current
                FROM tree t JOIN usage u ON u.client_id = t.client_id AND u.session_id = t.session_id
                WHERE {REPORTED} = %(from)s""", params).fetchone()
        if not found["n"] or (current_ticket_id is not None and not found["current"]):
            return "unknown"
        if root is None or not root["repo_remote"]:
            return "no-remote"
        if to_ticket_id is not KEEP and to_ticket_id != from_ticket_id:
            same = conn.execute("""SELECT t.project_id = f.project_id AS same FROM tickets t, tickets f
                                   WHERE t.ticket_id = %s AND f.ticket_id = %s""",
                                (to_ticket_id, from_ticket_id)).fetchone()
            if not (same and same["same"]):
                return "other-project"
        old = conn.execute("""SELECT to_ticket_id, wasted FROM slice_corrections
                              WHERE client_id = %(client)s AND session_id = %(session)s
                                AND from_ticket_id = %(from)s FOR UPDATE""", params).fetchone()
        old_to, old_wasted = (old["to_ticket_id"], old["wasted"]) if old else (None, False)
        new_to = old_to if to_ticket_id is KEEP else (None if to_ticket_id == from_ticket_id else to_ticket_id)
        new_wasted = old_wasted if wasted is KEEP else bool(wasted)
        if (new_to, new_wasted) == (old_to, old_wasted):
            return "ok"
        params.update(to=new_to, wasted=new_wasted, set_by=set_by)
        if new_to is None and not new_wasted:
            conn.execute("""DELETE FROM slice_corrections WHERE client_id = %(client)s AND session_id = %(session)s
                            AND from_ticket_id = %(from)s""", params)
        else:
            conn.execute("""INSERT INTO slice_corrections (client_id, session_id, from_ticket_id, to_ticket_id,
                                                           wasted, set_by, set_at)
                            VALUES (%(client)s, %(session)s, %(from)s, %(to)s, %(wasted)s, %(set_by)s, now())
                            ON CONFLICT (client_id, session_id, from_ticket_id) DO UPDATE SET
                                to_ticket_id = EXCLUDED.to_ticket_id, wasted = EXCLUDED.wasted,
                                set_by = EXCLUDED.set_by, set_at = EXCLUDED.set_at""", params)
        conn.execute("""INSERT INTO slice_correction_events (client_id, session_id, from_ticket_id, old_ticket_id,
                                                             new_ticket_id, wasted, set_by)
                        VALUES (%(client)s, %(session)s, %(from)s, %(old)s, %(new)s, %(wasted)s, %(set_by)s)""",
                     {**params, "old": old_to or from_ticket_id, "new": new_to or from_ticket_id})
        apply_corrections(conn, client_id, [session_id], from_ticket_id)
    return "ok"


# One row per slice of the usage rows picked by `{where}` (over usage u) and their effective ticket.
SLICES = f"""WITH RECURSIVE picked AS (SELECT u.* FROM usage u WHERE {{where}}),
  {ROOTS.format(starts="picked")},
  sl AS (SELECT u.client_id, r.root AS session_id, {REPORTED} AS reported_ticket_id, u.ticket_id,
                MIN(u.agent) AS agent, MIN(u.recorded_at) AS started, {SUMS}
         FROM picked u JOIN roots r ON r.client_id = u.client_id AND r.session_id = u.session_id
         GROUP BY u.client_id, r.root, {REPORTED}, u.ticket_id)
SELECT sl.*, rt.ticket AS reported_ticket, et.ticket AS ticket, cl.user_name, cl.host, COUNT(*) OVER () AS total,
       COALESCE(sc.wasted, false) AS wasted,
       COALESCE(sl.reported_ticket_id <> sl.ticket_id, false) AS moved,
       (sl.reported_ticket_id IS NOT NULL AND s.parent_id IS NULL AND COALESCE(s.repo_remote, '') <> '')
         AS correctable
FROM sl
JOIN clients cl ON cl.client_id = sl.client_id
LEFT JOIN sessions s ON s.client_id = sl.client_id AND s.session_id = sl.session_id
LEFT JOIN tickets rt ON rt.ticket_id = sl.reported_ticket_id
LEFT JOIN tickets et ON et.ticket_id = sl.ticket_id
LEFT JOIN slice_corrections sc ON sc.client_id = sl.client_id AND sc.session_id = sl.session_id
                              AND sc.from_ticket_id = sl.reported_ticket_id
ORDER BY sl.started DESC, sl.client_id, sl.session_id, sl.reported_ticket_id
LIMIT %(limit)s"""


def slices(conn: psycopg.Connection, ticket_id: int) -> tuple[list[dict], int]:
    """The newest `SLICES_SHOWN` slices whose effective ticket is this one (over all time, newest first), and how many
       there are in all. Each: the key (client_id, session_id = the root session, reported_ticket_id (`REPORTED`);
       reported_ticket = its name), ticket_id/ticket (this one), user_name, host, agent, started (first usage), the
       `SUMS` columns, wasted, moved (reassigned here from its reported ticket) and correctable (the root session
       row is synced, with a git remote; else "waiting for git remote")."""
    rows = conn.execute(SLICES.format(where="u.ticket_id = %(ticket)s"),
                        {"ticket": ticket_id, "limit": SLICES_SHOWN}).fetchall()
    return rows, rows[0]["total"] if rows else 0


def moved_away(conn: psycopg.Connection, ticket_id: int) -> list[dict]:
    """All the slices reported under this ticket whose effective ticket is another one (ticket_id/ticket: where they
       went), in the shape of `slices()`. A moved row always has its reported_ticket_id stored (apply_corrections)."""
    return conn.execute(SLICES.format(where="u.reported_ticket_id = %(ticket)s AND u.ticket_id <> %(ticket)s"),
                        {"ticket": ticket_id, "limit": None}).fetchall()


API_KEY_COLUMNS = "k.key_id, k.name, k.created_at, k.created_by, k.revoked_at"


def create_api_key(conn: psycopg.Connection, name: str, key: str, created_by: str | None) -> dict:
    """Store a new active key under `name` (its fingerprint and hash only) and return the row. A name already used by
       an active key, ignoring case, raises psycopg.errors.UniqueViolation."""
    return conn.execute(
        """INSERT INTO api_keys (key_id, key_hash, name, created_by) VALUES (%s, %s, %s, %s)
           RETURNING key_id, key_hash, name, created_at, created_by, revoked_at""",
        (key_id(key), key_hash(key), name, created_by)).fetchone()


def api_key_by_hash(conn: psycopg.Connection, hashed: str) -> tuple[str, str] | None:
    """(name, key_id) of the active key with this `config.key_hash`, or None (unknown or revoked)."""
    row = conn.execute("SELECT name, key_id FROM api_keys WHERE key_hash = %s AND revoked_at IS NULL",
                       (hashed,)).fetchone()
    return (row["name"], row["key_id"]) if row else None


def has_active_api_key(conn: psycopg.Connection) -> bool:
    """Whether any dashboard key is active (the startup check for a server no client can sync with)."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM api_keys WHERE revoked_at IS NULL) AS any").fetchone()["any"]


def revoke_api_key(conn: psycopg.Connection, key: str) -> bool:
    """Revoke the dashboard key with this key_id; False when there is no such active key."""
    return conn.execute("UPDATE api_keys SET revoked_at = now() WHERE key_id = %s AND revoked_at IS NULL "
                        "RETURNING key_id", (key,)).fetchone() is not None


def api_keys(conn: psycopg.Connection) -> list[dict]:
    """Every dashboard key (no hash), active ones first, then newest first. Client counts and last use are added by
       `main.credentials_view`, from `clients()`, for API_KEYS keys and dashboard keys alike."""
    return conn.execute(f"""SELECT {API_KEY_COLUMNS} FROM api_keys k
                            ORDER BY k.revoked_at IS NOT NULL, k.created_at DESC, k.name""").fetchall()


def active_api_key_names(conn: psycopg.Connection) -> list[str]:
    """The names of the active dashboard keys (a new key can't reuse one)."""
    return [r["name"] for r in conn.execute("SELECT name FROM api_keys WHERE revoked_at IS NULL")]


def clients(conn: psycopg.Connection) -> list[dict]:
    """Every client, newest last_seen first."""
    return conn.execute("""SELECT client_id, user_name, host, api_key_name, api_key_id, first_seen, last_seen
                           FROM clients ORDER BY last_seen DESC, client_id""").fetchall()
