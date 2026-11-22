"""Data behind the project Estimates view, the ticket page's estimate panels (and the estimates API): plain dicts,
no HTML."""
from __future__ import annotations

import statistics
from dataclasses import asdict
from typing import Mapping, Sequence

import psycopg

from . import estimates, queries
from .config import Settings

SORTS = ("saving", "cost", "tier")


def stored_number(value) -> float | None:
    """A global setting (stored as text) or a project column as a number; None when unset or unreadable."""
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _without(history: Mapping[str, Sequence[int]], tier: str | None, tokens: int) -> dict[str, list[int]]:
    """`history` with one occurrence of `tokens` removed from `tier`'s list (leave the ticket itself out)."""
    out = {k: list(v) for k, v in history.items()}
    if tier in out and tokens in out[tier]:
        out[tier].remove(tokens)
    return out


def sort_rows(rows: list[dict], sort: str) -> list[dict]:
    """saving: highest net saving first; cost: highest agent cost first; tier: lowest agent tier first (then
       human tier). Missing values sort last; ties keep ticket order."""
    if sort == "cost":
        key = lambda r: (r["agent_cost"] is None, -(r["agent_cost"] or 0))  # noqa: E731
    elif sort == "tier":
        key = lambda r: (r["agent_tier"] is None, r["agent_tier"] or "",  # noqa: E731
                         r["human_tier"] is None, r["human_tier"] or "")
    else:
        key = lambda r: (r["net_saving"] is None, -(r["net_saving"] or 0))  # noqa: E731
    return sorted(rows, key=key)


def rates_for(conn: psycopg.Connection, settings: Settings, project_id: int, own: bool = True) -> dict:
    """The token rate and hourly rate that apply to a project, with their sources (`estimates.pick_rate` /
       `pick_hourly`). `own` False ignores the project's own settings (what applies when its fields are blank).
       The observed rates are only queried when no setting gives the rate."""
    mine = (queries.project_budgeting(conn, project_id) or {}) if own else {}
    glob = queries.get_app_settings(conn)
    project_rate, global_rate = stored_number(mine.get("usd_per_mtok")), stored_number(glob.get("usd_per_mtok"))
    observed_project = observed_global = None
    if project_rate is None and global_rate is None:
        observed_project = queries.observed_rate(conn, project_id)
        observed_global = queries.observed_rate(conn) if observed_project is None else None
    rate, rate_source = estimates.pick_rate(project_rate, global_rate, observed_project, observed_global,
                                            settings.default_usd_per_mtok)
    hourly, hourly_source = estimates.pick_hourly(stored_number(mine.get("hourly_rate")),
                                                  stored_number(glob.get("hourly_rate")))
    return {"rate": rate, "rate_source": rate_source, "hourly": hourly, "hourly_source": hourly_source}


class Engine:
    """The estimate engine set up for one project: the rate and hourly rate in use (with their sources), the
       project's finished tickets and the token history (project and all projects) by most probable agent tier."""

    def __init__(self, conn: psycopg.Connection, settings: Settings, project_id: int):
        self.bounds = settings.agent_token_buckets
        self._rates = rates_for(conn, settings, project_id)
        self.rate, self.rate_source = self._rates["rate"], self._rates["rate_source"]
        self.hourly, self.hourly_source = self._rates["hourly"], self._rates["hourly_source"]
        self.finished = queries.finished_tickets(conn, project_id)
        self.history_project, self.history_global = queries.history_by_tier(conn, project_id)

    def run(self, answers, late: bool) -> estimates.Estimate:
        """A score's estimate with the full history."""
        return self._run(answers, late, self.history_project, self.history_global)

    def baseline(self, row: dict) -> estimates.Estimate:
        """What a finished ticket's baseline answers give, with the ticket itself left out of the history."""
        answers = row["answers"] or {}
        tier, _ = estimates.most_probable(answers.get("agent_tier"), estimates.options_for("agent_tier"))
        return self._run(answers, False, _without(self.history_project, tier, row["tokens"]),
                         _without(self.history_global, tier, row["tokens"]))

    def _run(self, answers, late, history_project, history_global) -> estimates.Estimate:
        return estimates.estimate(answers, late=late, history_project=history_project,
                                  history_global=history_global, rate=self.rate, rate_source=self.rate_source,
                                  hourly=self.hourly, hourly_source=self.hourly_source, bounds=self.bounds)

    def rates(self) -> dict:
        return dict(self._rates)


def estimates_for_project(conn: psycopg.Connection, settings: Settings, project_id: int,
                          sort: str = "saving") -> dict:
    """The project's open issues with their estimates, plus the header figures:

    - rows: scored open issues (ticket fields, scored_at and every `Estimate` field), sorted by `sort`
    - unscored: open issues without a successful score (ticket fields and `error`, None = never scored)
    - rate/rate_source, hourly/hourly_source, sort
    - accuracy: over the project's finished tickets, `matched` (actual token bucket = the baseline's most probable
      `agent_tokens` bucket), `share`, and `median_ratio` of actual ÷ expected tokens, where expected is what the
      baseline gave through the same engine (history without the ticket itself, else the decider guess)
    - effort: finished tickets with hand-entered hours, review or by hand (`with_effort`), out of `finished`"""
    sort = sort if sort in SORTS else "saving"
    engine = Engine(conn, settings, project_id)

    rows, unscored = [], []
    for issue in queries.latest_scores(conn, project_id):
        base = {k: issue[k] for k in ("ticket_id", "ticket", "title", "url")}
        if issue["score_id"] is None:
            unscored.append({**base, "error": issue["error"]})
            continue
        rows.append({**base, "scored_at": issue["scored_at"], **asdict(engine.run(issue["answers"], issue["late"]))})

    matched, ratios = 0, []
    mine = engine.finished
    token_options = estimates.options_for("agent_tokens", engine.bounds)
    for row in mine:
        predicted, _ = estimates.most_probable((row["answers"] or {}).get("agent_tokens"), token_options)
        if predicted is not None and predicted == estimates.token_bucket(row["tokens"], engine.bounds):
            matched += 1
        expected = engine.baseline(row).tokens
        if expected:
            ratios.append(row["tokens"] / expected)

    return {
        "rows": sort_rows(rows, sort), "unscored": unscored, "sort": sort, **engine.rates(),
        "accuracy": {"finished": len(mine), "matched": matched, "share": matched / len(mine) if mine else None,
                     "median_ratio": statistics.median(ratios) if ratios else None},
        "effort": {"with_effort": queries.count_with_effort(conn, [r["ticket_id"] for r in mine]),
                   "finished": len(mine)},
    }


def _round(value, digits: int | None):
    """Round for the API: `digits` decimals, None = a whole int; None stays None."""
    if value is None:
        return None
    return int(round(value)) if digits is None else round(float(value), digits)


USD, HOURS, P, RATE, RATIO = 2, 1, 2, 4, 2   # API decimals


def api_rates(rates: dict) -> dict:
    return {"rate": {"usd_per_mtok": _round(rates["rate"], RATE), "source": rates["rate_source"]},
            "hourly": {"rate": _round(rates["hourly"], USD), "source": rates["hourly_source"]}}


def api_issue(ticket: Mapping, scored_at=None, est: Mapping | None = None) -> dict:
    """One issue in the estimates API: ticket fields plus its estimate (`Estimate` fields as a dict; every
       estimate field None when there is none)."""
    est = est or {}
    tokens = None
    if est.get("tokens") is not None:
        tokens = {"expected": _round(est["tokens"], None), "low": _round(est["tokens_low"], None),
                  "high": _round(est["tokens_high"], None), "source": est["tokens_source"]}
    tier = lambda name: None if est.get(name) is None else {  # noqa: E731
        "tier": est[name], "p": _round(est[f"{name}_p"], P)}
    return {
        "ticket": ticket["ticket"], "title": ticket["title"], "url": ticket["url"],
        "late": est.get("late"), "scored_at": scored_at,
        "human_tier": tier("human_tier"), "agent_tier": tier("agent_tier"),
        "implement_hours": _round(est.get("implement_hours"), HOURS),
        "review_hours": _round(est.get("review_hours"), HOURS), "tokens": tokens,
        "agent_cost_usd": _round(est.get("agent_cost"), USD), "human_cost_usd": _round(est.get("human_cost"), USD),
        "review_cost_usd": _round(est.get("review_cost"), USD),
        "net_saving_usd": _round(est.get("net_saving"), USD),
    }


def unscored_reason(error: str | None) -> str:
    return error or "not yet scored"


def api_project(conn: psycopg.Connection, settings: Settings, project: Mapping) -> dict:
    """`GET /api/v1/estimates` for a whole project (`project`: project_id and repo), from
       `estimates_for_project` (issues sorted by net saving)."""
    data = estimates_for_project(conn, settings, project["project_id"])
    acc = data["accuracy"]
    return {
        "repo": project["repo"], "project_id": project["project_id"], **api_rates(data),
        "accuracy": {"finished": acc["finished"], "matched": acc["matched"], "share": _round(acc["share"], P),
                     "median_ratio": _round(acc["median_ratio"], RATIO)},
        "issues": [api_issue(r, r["scored_at"], r) for r in data["rows"]],
        "unscored": [{"ticket": r["ticket"], "title": r["title"], "url": r["url"],
                      "reason": unscored_reason(r["error"])} for r in data["unscored"]],
    }


def api_ticket(conn: psycopg.Connection, settings: Settings, project: Mapping, ticket_id: int) -> dict:
    """`GET /api/v1/estimates?ticket=` for one ticket (open or not), from `ticket_estimate`: the issue fields plus
       `reason` (why there is no estimate, None when there is one), and for a finished ticket `actual` (tokens,
       cost_usd, ratio to the baseline's expected tokens, unpriced_calls: usage rows without a cost, so cost_usd is
       a lower bound) and `review` (predicted_hours and `measured`: hand-entered hours when present, source "hand",
       else source "prs" with hours None; PR signals always included)."""
    data = ticket_estimate(conn, settings, ticket_id)
    current = data["current"]
    out = {"repo": project["repo"], "project_id": project["project_id"], **api_rates(data),
           **api_issue(queries.ticket(conn, ticket_id), current and current["scored_at"], current),
           "reason": None if current else unscored_reason(data["error"]), "actual": None, "review": None}
    done = data["finished"]
    if done:
        review, prs = done["review"], done["review"]["prs"]
        out["actual"] = {"tokens": _round(done["tokens"], None), "cost_usd": _round(done["cost"], USD),
                         "ratio": _round(done["ratio"], RATIO), "unpriced_calls": done["unpriced_calls"]}
        out["review"] = {"predicted_hours": _round(review["predicted_hours"], HOURS), "measured": {
            "source": review["source"], "hours": _round(review["hours"], HOURS),
            "merged": prs["merged"], "review_rounds": prs["review_rounds"],
            "review_comments": prs["review_comments"], "lines": prs["lines"],
            "hours_to_approval": _round(prs["hours_to_approval"], HOURS)}}
    return out


def _hours_between(start, end) -> float | None:
    return None if start is None or end is None else (end - start).total_seconds() / 3600


def pr_rows(prs: Sequence[dict]) -> list[dict]:
    """`ticket_prs` rows plus `lines` (additions + deletions) and `hours_to_approval` (opened to first approval)."""
    return [{**pr, "lines": None if pr["additions"] is None and pr["deletions"] is None
             else (pr["additions"] or 0) + (pr["deletions"] or 0),
             "hours_to_approval": _hours_between(pr["opened_at"], pr["first_approved_at"])} for pr in prs]


def pr_summary(prs: Sequence[dict]) -> dict:
    """Totals over `pr_rows`: merged PRs, review rounds, review comments, lines changed, and hours from opened to
       first approval summed over the PRs that have both times (None when none do)."""
    waits = [p["hours_to_approval"] for p in prs if p["hours_to_approval"] is not None]
    return {"merged": sum(1 for p in prs if p["merged_at"] is not None),
            "review_rounds": sum(p["review_rounds"] or 0 for p in prs),
            "review_comments": sum(p["review_comments"] or 0 for p in prs),
            "lines": sum(p["lines"] or 0 for p in prs),
            "hours_to_approval": sum(waits) if waits else None}


def ticket_estimate(conn: psycopg.Connection, settings: Settings, ticket_id: int) -> dict | None:
    """One ticket's estimate data, None for an unknown ticket:

    - current: the latest successful score through the same engine as the Estimates view (scored_at and every
      `Estimate` field, including `late`), or None, with `error` saying why (None = never scored, else last error)
    - rate/rate_source, hourly/hourly_source
    - effort: the hand-entered hours (review_hours, by_hand_hours, entered_at) or None
    - prs: the ticket's PR rows (`pr_rows`)
    - finished: None unless the ticket is finished; then `baseline` (the non-late baseline score's `Estimate`
      fields, the ticket itself left out of the history), actual `tokens` and `cost`, `unpriced_calls` (usage rows
      without a cost), `ratio` (actual ÷ expected tokens) and `review`: `predicted_hours`, `source` ("hand", the
      authoritative hand entry, else "prs"), `hours` (the hand-entered review hours, None without) and `prs`
      (`pr_summary`)"""
    latest = queries.latest_score(conn, ticket_id)
    if latest is None:
        return None
    engine = Engine(conn, settings, latest["project_id"])
    current = None
    if latest["score_id"] is not None:
        current = {"scored_at": latest["scored_at"], **asdict(engine.run(latest["answers"], latest["late"]))}
    effort = queries.ticket_effort(conn, ticket_id)
    prs = pr_rows(queries.ticket_prs(conn, ticket_id))

    finished = None
    row = next((r for r in engine.finished if r["ticket_id"] == ticket_id), None)
    if row is not None:
        baseline = engine.baseline(row)
        hand = effort["review_hours"] if effort else None
        finished = {
            "baseline": asdict(baseline), "tokens": row["tokens"], "cost": row["cost"],
            "unpriced_calls": row["unpriced"],
            "ratio": row["tokens"] / baseline.tokens if baseline.tokens else None,
            "review": {"predicted_hours": baseline.review_hours, "hours": hand,
                       "source": "hand" if hand is not None else "prs", "prs": pr_summary(prs)},
        }
    return {"ticket_id": ticket_id, "project_id": latest["project_id"], "current": current,
            "error": None if current else latest["error"], "effort": effort, "prs": prs, "finished": finished,
            **engine.rates()}
