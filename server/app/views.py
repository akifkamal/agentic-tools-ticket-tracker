"""Data behind the project Estimates view, the ticket page's estimate panels (and the estimates API): plain dicts,
no HTML."""
from __future__ import annotations

import statistics
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from typing import Mapping, Sequence

import psycopg

from . import classifier, estimates, queries
from .config import Settings
from .questions import question_set, scorer_version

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


def current_scorer_version(conn: psycopg.Connection, settings: Settings) -> str | None:
    """The `scorer_version` new scores carry: computed from the question set when DECIDER_MODEL is set (as the
       scorer does), else the version of the newest successful score (the model id otherwise comes from the
       decider's /health, which neither the views nor the trainer ask). None when nothing was scored yet."""
    if settings.decider_model:
        return scorer_version(question_set(settings), settings.decider_model)
    return queries.latest_scorer_version(conn)


@dataclass
class ActiveModel:
    trained: classifier.Trained
    version: int
    scope: str                     # "project" (a repo × agent model) or "pooled"
    agent_model: str | None = None
    model_id: int | None = None

    @property
    def label(self) -> str:
        """`classifier vN (project · <model>)` or `classifier vN (pooled)`."""
        scope = f"project · {self.agent_model}" if self.scope == "project" else self.scope
        return f"classifier v{self.version} ({scope})"


def loaded(row: Mapping | None, kind: str, version: str | None) -> ActiveModel | None:
    """A `ticket_models` row (with its blob) as a usable model: trained for the scorer `version`, loadable under this
       scikit-learn and of `kind`; None otherwise. The one rule for "usable" (views and trainer alike)."""
    if row is None or version is None or row["scorer_version"] != version or row["blob"] is None:
        return None
    trained = classifier.load(bytes(row["blob"]), row["sklearn_version"])
    if trained is None or trained.kind != kind:
        return None
    return ActiveModel(trained, row["version"], "pooled" if row["project_id"] is None else "project",
                       row["agent_model"], row["model_id"])


def load_current(conn: psycopg.Connection, kind: str, project_id: int | None, agent_model: str | None,
                 version: str | None) -> ActiveModel | None:
    """A scope's current (active) model of `kind` when usable (`loaded`), live or not: the repo × `agent_model`
       scope, or pooled (both None). A project without an agent model (a retired stage 3 scope) has none."""
    if version is None or (project_id is None) != (agent_model is None):
        return None
    return loaded(queries.active_model(conn, kind, project_id, agent_model=agent_model), kind, version)


def load_live(conn: psycopg.Connection, kind: str, project_id: int, main_model: str | None,
              version: str | None) -> ActiveModel | None:
    """The classifier a project's estimates of `kind` show (stage 6): the current model of the repo × `main_model`
       scope when that scope is live, else the pooled one when pooled is live (`model_scopes`, per kind); each only
       when usable for the current scorer `version`. None: history or the decider guess apply. A model whose scope
       is in shadow is never shown."""
    if version is None:
        return None
    scopes = ([(project_id, main_model)] if main_model else []) + [(None, None)]
    for scope_project, agent_model in scopes:
        scope = queries.model_scope(conn, kind, scope_project, agent_model)
        if not (scope and scope["live"]):
            continue
        model = load_current(conn, kind, scope_project, agent_model, version)
        if model is not None:
            return model
    return None


class Engine:
    """The estimate engine set up for one project: the rate and hourly rate in use (with their sources), the
       project's finished tickets, the token history (project and all projects) by most probable agent tier, the
       current scorer version, the repo's main agent model and the classifiers shown (tokens and review,
       `load_live`).

       Token precedence for a score: the live repo × main-model classifier, the live pooled classifier, history,
       the decider guess; a classifier only applies to a score with the current `scorer_version`. A live review
       classifier replaces the decider's expected review hours. This is the one path for the Estimates view, the
       ticket page, the API, the sync estimates and the trainer's baseline comparison (`baseline_estimate`)."""

    def __init__(self, conn: psycopg.Connection, settings: Settings, project_id: int):
        self.bounds = settings.agent_token_buckets
        self._rates = rates_for(conn, settings, project_id)
        self.rate, self.rate_source = self._rates["rate"], self._rates["rate_source"]
        self.hourly, self.hourly_source = self._rates["hourly"], self._rates["hourly_source"]
        self.finished = queries.finished_tickets(conn, project_id)
        self.history_project, self.history_global = queries.history_by_tier(conn, project_id)
        self.scorer_version = current_scorer_version(conn, settings)
        self.main_model = queries.main_model(conn, project_id)
        self.models = {kind: load_live(conn, kind, project_id, self.main_model, self.scorer_version)
                       for kind in classifier.KINDS}

    def run(self, score: Mapping) -> estimates.Estimate:
        """A score's estimate with the full history (`score`: answers, late, features, scorer_version)."""
        return self._run(score, bool(score.get("late")), self.history_project, self.history_global)

    def baseline(self, row: Mapping) -> estimates.Estimate:
        """What a finished ticket's baseline (answers, features, scorer_version; actual tokens) gives, with the
           ticket itself left out of the history, and the classifiers shown (live). Models are not refitted
           without it: a live model may have seen this ticket in training, so its figure here is in-sample (and
           flatters the accuracy figures)."""
        return self._left_out(row, True)

    def baseline_estimate(self, row: Mapping) -> estimates.Estimate:
        """`baseline` with the classifiers off (stage 6's baseline estimate): tokens from history with the ticket
           left out, else the decider guess; review hours from the decider. What a classifier is compared with."""
        return self._left_out(row, False)

    def unmodelled(self, score: Mapping) -> estimates.Estimate:
        """A score's estimate with the classifiers off and the full history: an open issue's baseline estimate, as
           the trainer records it (`tokens_source` says whether history or the decider guess gave the tokens)."""
        return self._run(score, False, self.history_project, self.history_global, False)

    def decider_estimate(self, score: Mapping) -> estimates.Estimate:
        """A score's estimate from the decider alone (no classifiers, no history): the decider guess the trainer
           records."""
        return self._run(score, False, {}, {}, False)

    def _left_out(self, row: Mapping, models: bool) -> estimates.Estimate:
        answers = row["answers"] or {}
        tier, _ = estimates.most_probable(answers.get("agent_tier"), estimates.options_for("agent_tier"))
        tokens = row.get("total_tokens", row["tokens"])     # history holds all tokens; a training row's are useful
        return self._run(row, False, _without(self.history_project, tier, tokens),
                         _without(self.history_global, tier, tokens), models)

    def model_label(self, kind: str) -> str | None:
        """The label of the classifier shown (live) for current-version scores of `kind`; None without one."""
        model = self.models.get(kind)
        return model.label if model else None

    def _predict(self, kind: str, score: Mapping) -> tuple[ActiveModel, classifier.Prediction] | None:
        model = self.models.get(kind)
        if model is None or score.get("scorer_version") != self.scorer_version:
            return None
        prediction = classifier.predict(model.trained, score.get("answers"), score.get("features"))
        return None if prediction.expected is None else (model, prediction)

    def _run(self, score: Mapping, late: bool, history_project, history_global,
             models: bool = True) -> estimates.Estimate:
        model_tokens = model_review = None
        found = self._predict("tokens", score) if models else None
        if found:
            model, p = found
            model_tokens = estimates.ModelTokens(p.expected, p.low, p.high, p.suggested, p.suggested_pct,
                                                 model.label)
        found = self._predict("review", score) if models else None
        if found:
            model, p = found
            model_review = (p.expected, model.label)
        return estimates.estimate(score.get("answers"), late=late, history_project=history_project,
                                  history_global=history_global, rate=self.rate, rate_source=self.rate_source,
                                  hourly=self.hourly, hourly_source=self.hourly_source, bounds=self.bounds,
                                  model_tokens=model_tokens, model_review=model_review)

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
    - effort: finished tickets with hand-entered hours, review or by hand (`with_effort`), out of `finished`
    - budgets: ticket_id -> the budget in force (`queries.budgets_for_project`; `is_admin` marks an admin budget)"""
    sort = sort if sort in SORTS else "saving"
    engine = Engine(conn, settings, project_id)

    rows, unscored = [], []
    for issue in queries.latest_scores(conn, project_id):
        base = {k: issue[k] for k in ("ticket_id", "ticket", "title", "url")}
        if issue["score_id"] is None:
            unscored.append({**base, "error": issue["error"]})
            continue
        rows.append({**base, "scored_at": issue["scored_at"], **asdict(engine.run(issue))})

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
        "budgets": queries.budgets_for_project(conn, project_id),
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
                  "high": _round(est["tokens_high"], None), "suggested": _round(est["tokens_suggested"], None),
                  "suggested_pct": est["suggested_pct"], "source": est["tokens_source"]}
    tier = lambda name: None if est.get(name) is None else {  # noqa: E731
        "tier": est[name], "p": _round(est[f"{name}_p"], P)}
    return {
        "ticket": ticket["ticket"], "title": ticket["title"], "url": ticket["url"],
        "late": est.get("late"), "scored_at": scored_at,
        "human_tier": tier("human_tier"), "agent_tier": tier("agent_tier"),
        "implement_hours": _round(est.get("implement_hours"), HOURS),
        "review_hours": _round(est.get("review_hours"), HOURS), "review_source": est.get("review_source"),
        "tokens": tokens,
        "agent_cost_usd": _round(est.get("agent_cost"), USD), "human_cost_usd": _round(est.get("human_cost"), USD),
        "review_cost_usd": _round(est.get("review_cost"), USD),
        "net_saving_usd": _round(est.get("net_saving"), USD),
    }


# A client's sync pass sends several requests, each answered with the covered projects' estimates; building an
# Engine (rates, finished tickets, history, model unpickling) for each would make the sync hot path heavy. So
# `sync_estimates` keeps each project's list for SYNC_CACHE_SECONDS, at most SYNC_CACHE_SIZE projects (least
# recently used dropped), reused only while `_sync_fingerprint` is unchanged.
SYNC_CACHE_SECONDS = 60.0
SYNC_CACHE_SIZE = 256
_SYNC_CACHE: OrderedDict[tuple, tuple[float, tuple, Settings, list[dict]]] = OrderedDict()
_SYNC_CACHE_LOCK = threading.Lock()   # sync requests run in a threadpool

# Everything that changes the estimates at once: any new or removed score (the current scorer version can come from
# another project's), the active models of the project's scopes and the pooled scope, which of those scopes are live
# (`model_scopes`), the project's and the global budgeting settings, and the project's tickets (opened, closed or
# added). The where (database, schema) is part of it, so one process serving several schemas (the tests) can't mix
# them up. What drifts slowly is left to the TTL: finished tickets and the token history, the observed rate and the
# repo's main model (all follow usage, which every sync adds to).
FINGERPRINT = """SELECT current_database() AS db, current_schema() AS schema,
    (SELECT row(max(score_id), count(*))::text FROM ticket_scores) AS scores,
    (SELECT array_agg(model_id ORDER BY model_id)::text FROM ticket_models
      WHERE active AND (project_id = %(project)s OR project_id IS NULL)) AS models,
    (SELECT array_agg(row(kind, project_id, agent_model, live) ORDER BY kind, project_id, agent_model)::text
       FROM model_scopes WHERE project_id = %(project)s OR project_id IS NULL) AS scopes,
    (SELECT row(budget_model, usd_per_mtok, hourly_rate)::text FROM projects WHERE project_id = %(project)s) AS own,
    (SELECT string_agg(key || '=' || coalesce(value, ''), ',' ORDER BY key) FROM app_settings) AS glob,
    (SELECT row(count(*) FILTER (WHERE state = 'open'), max(ticket_id))::text FROM tickets
      WHERE project_id = %(project)s) AS tickets"""


def _sync_fingerprint(conn: psycopg.Connection, project_id: int) -> tuple:
    return tuple(conn.execute(FINGERPRINT, {"project": project_id}).fetchone().values())


def clear_sync_cache() -> None:
    with _SYNC_CACHE_LOCK:
        _SYNC_CACHE.clear()


def sync_estimates(conn: psycopg.Connection, settings: Settings, project: Mapping, limit: int) -> list[dict]:
    """The estimates a sync response carries for one project (`project`: project_id and repo): its open issues
       with a successful score, newest first, at most `limit`, through the same `Engine` as the Estimates view
       (one per project). Ticket names are the server's; tokens are whole numbers.

       Cached per project for SYNC_CACHE_SECONDS while `_sync_fingerprint` is unchanged (see FINGERPRINT for what
       may lag by up to that long); the result is then the one the uncached path gave at that time."""
    fingerprint = _sync_fingerprint(conn, project["project_id"])
    key = (fingerprint[:2], project["project_id"], project["repo"], limit, id(settings))
    now = time.monotonic()
    with _SYNC_CACHE_LOCK:
        hit = _SYNC_CACHE.get(key)
        if hit is not None and hit[0] > now and hit[1] == fingerprint and hit[2] is settings:
            _SYNC_CACHE.move_to_end(key)
            return [dict(e) for e in hit[3]]
    out = _sync_estimates(conn, settings, project, limit)
    with _SYNC_CACHE_LOCK:
        # `settings` is kept in the entry, so its id can't be reused by another Settings while cached.
        _SYNC_CACHE[key] = (now + SYNC_CACHE_SECONDS, fingerprint, settings, out)
        _SYNC_CACHE.move_to_end(key)
        while len(_SYNC_CACHE) > SYNC_CACHE_SIZE:
            _SYNC_CACHE.popitem(last=False)
    return [dict(e) for e in out]


def _sync_estimates(conn: psycopg.Connection, settings: Settings, project: Mapping, limit: int) -> list[dict]:
    issues = queries.open_scored_issues(conn, project["project_id"], limit)
    if not issues:
        return []
    engine = Engine(conn, settings, project["project_id"])
    out = []
    for issue in issues:
        est = engine.run(issue)
        out.append({"ticket": issue["ticket"], "repo": project["repo"], "agent_tier": est.agent_tier,
                    "agent_tier_p": _round(est.agent_tier_p, P), "tokens": _round(est.tokens, None),
                    "tokens_low": _round(est.tokens_low, None), "tokens_high": _round(est.tokens_high, None),
                    "tokens_suggested": _round(est.tokens_suggested, None), "suggested_pct": est.suggested_pct,
                    "rate": _round(est.rate, RATE), "source": est.tokens_source})
    return out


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
        out["review"] = {"predicted_hours": _round(review["predicted_hours"], HOURS),
                         "predicted_source": review["predicted_source"], "measured": {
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
        current = {"scored_at": latest["scored_at"], **asdict(engine.run(latest))}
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
            "review": {"predicted_hours": baseline.review_hours, "predicted_source": baseline.review_source,
                       "hours": hand,
                       "source": "hand" if hand is not None else "prs", "prs": pr_summary(prs)},
        }
    return {"ticket_id": ticket_id, "project_id": latest["project_id"], "current": current,
            "error": None if current else latest["error"], "effort": effort, "prs": prs, "finished": finished,
            **engine.rates()}
