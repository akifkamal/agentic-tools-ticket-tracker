"""The estimate engine (docs/prd/issue-estimates.md, "Stage 2" definitions). Pure functions over a score's answers
({question: {option: probability}}), history token lists and rates; no database access."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Sequence

from .questions import HOURS, TIERS_AGENT, TIERS_HUMAN, token_options

# Midpoint hours per HOURS option, in the same order (8-hour days).
HOUR_MIDPOINTS = dict(zip(HOURS, (0.5, 2.5, 6.0, 16.0, 32.0)))
HISTORY_MIN = 5            # finished tickets per agent tier before history replaces the decider guess
RANGE_COVER = 0.8          # share of probability the decider guess's token range covers
SUGGESTED_PCT = 75         # percentile of the history / decider guess suggested as a budget
EPS = 1e-9

Probs = Mapping[str, float]


def _known(probs: Probs | None, options) -> dict[str, float]:
    return {k: float(p) for k, p in (probs or {}).items() if k in options and p is not None}


def expected_hours(probs: Probs | None) -> float | None:
    """Σ p × bucket midpoint, normalized by the probability on known buckets; None without any."""
    known = _known(probs, HOUR_MIDPOINTS)
    total = sum(known.values())
    if total <= 0:
        return None
    return sum(p * HOUR_MIDPOINTS[k] for k, p in known.items()) / total


def options_for(question: str, bounds: Sequence[int] = ()) -> list[str]:
    """A question's options in their natural order (tiers 1..5, hour buckets, token buckets from
       `bounds`); [] for others."""
    if question == "agent_tokens":
        return list(token_options(list(bounds)))
    return list({"human_tier": TIERS_HUMAN, "agent_tier": TIERS_AGENT, "implement_hours": HOURS,
                 "review_hours": HOURS}.get(question, ()))


def most_probable(probs: Probs | None, options: Sequence[str]) -> tuple[str | None, float | None]:
    """The option with the highest probability; ties go to the option earliest in `options` (the question's
       ordered option list), and options missing from it come after, by string."""
    items = [(k, float(p)) for k, p in (probs or {}).items() if p is not None]
    if not items:
        return None, None
    rank = {o: i for i, o in enumerate(options)}
    return min(items, key=lambda kv: (-kv[1], rank.get(kv[0], len(rank)), kv[0]))


def bucket_edges(bounds: Sequence[int]) -> list[int]:
    """Bucket boundaries with the open ends closed at half the first bound and twice the last."""
    return [bounds[0] // 2, *bounds, bounds[-1] * 2]


def token_bucket(tokens: float, bounds: Sequence[int]) -> str:
    """The token option an actual token count falls in; a boundary belongs to the bucket above it."""
    options = list(token_options(list(bounds)))
    return options[sum(1 for b in bounds if tokens >= b)]


def decider_tokens(probs: Probs | None, bounds: Sequence[int]) -> tuple[float | None, int | None, int | None]:
    """Expected tokens (probability-weighted geometric bucket midpoints) and the token range of the smallest
       contiguous bucket span covering RANGE_COVER of the probability (ties: more probability, then lower)."""
    options = list(token_options(list(bounds)))
    edges = bucket_edges(bounds)
    known = _known(probs, options)
    weights = [known.get(o, 0.0) for o in options]
    total = sum(weights)
    if total <= 0:
        return None, None, None
    mids = [math.sqrt(lo * hi) for lo, hi in zip(edges, edges[1:])]
    expected = sum(w * m for w, m in zip(weights, mids)) / total
    i, j = cover_span(weights)
    return expected, edges[i], edges[j + 1]


def cover_span(weights: Sequence[float]) -> tuple[int, int] | None:
    """First and last index of the smallest contiguous bucket span holding RANGE_COVER of the weight (ties: more
       weight, then lower); None without any weight."""
    total = sum(weights)
    if total <= 0:
        return None
    spans = [(j - i, -sum(weights[i:j + 1]), i, j)
             for i in range(len(weights)) for j in range(i, len(weights))
             if sum(weights[i:j + 1]) >= RANGE_COVER * total - EPS]
    _, _, i, j = min(spans)
    return i, j


def bucket_quantile(weights: Sequence[float], edges: Sequence[float], q: float) -> float | None:
    """The q-quantile of a distribution over contiguous buckets (`weights[i]` on `edges[i]`..`edges[i + 1]`,
       normalized), interpolated logarithmically inside the bucket it lands in: lo × (hi/lo)^f. None without
       any weight."""
    total = sum(weights)
    if total <= 0:
        return None
    target, cum = q * total, 0.0
    for i, w in enumerate(weights):
        if w > 0 and cum + w >= target - EPS:
            f = min(max((target - cum) / w, 0.0), 1.0)
            lo, hi = edges[i], edges[i + 1]
            return lo * (hi / lo) ** f
        cum += w
    return float(edges[-1])


def decider_quantile(probs: Probs | None, bounds: Sequence[int], q: float) -> float | None:
    """`bucket_quantile` of an `agent_tokens` answer, on the closed bucket edges; None without known options."""
    options = list(token_options(list(bounds)))
    known = _known(probs, options)
    return bucket_quantile([known.get(o, 0.0) for o in options], bucket_edges(bounds), q)


def _quantile(ordered: list[float], q: float) -> float:
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def history_tokens(values: Sequence[float]) -> tuple[float | None, float | None, float | None, int]:
    """Median, p25 and p75 (linear interpolation) and the count."""
    ordered = sorted(values)
    if not ordered:
        return None, None, None, 0
    return _quantile(ordered, 0.5), _quantile(ordered, 0.25), _quantile(ordered, 0.75), len(ordered)


def _first(*candidates: tuple[float | None, str]) -> tuple[float | None, str]:
    for value, label in candidates:
        if value is not None:
            return value, label
    return None, "not set"


def pick_rate(project_setting: float | None, global_setting: float | None, project_observed: float | None,
              global_observed: float | None, default: float) -> tuple[float, str]:
    """USD per 1M tokens: project setting, global setting, project observed, all-projects observed, default."""
    return _first((project_setting, "project setting"), (global_setting, "global setting"),
                  (project_observed, "observed (project)"), (global_observed, "observed (all projects)"),
                  (default, "default"))


def pick_hourly(project: float | None, global_: float | None) -> tuple[float | None, str]:
    """Hourly rate: project setting, then global setting; (None, "not set") when neither is."""
    return _first((project, "project setting"), (global_, "global setting"))


@dataclass
class Estimate:
    human_tier: str | None
    human_tier_p: float | None
    agent_tier: str | None
    agent_tier_p: float | None
    implement_hours: float | None
    review_hours: float | None
    tokens: float | None
    tokens_low: float | None
    tokens_high: float | None
    tokens_source: str
    tokens_suggested: float | None     # suggested budget in tokens, the `suggested_pct` percentile
    suggested_pct: int | None
    rate: float
    rate_source: str
    hourly: float | None
    hourly_source: str
    agent_cost: float | None
    human_cost: float | None
    review_cost: float | None
    net_saving: float | None
    late: bool
    review_source: str = "decider"     # what gave review_hours: the decider's answer or a review classifier


@dataclass
class ModelTokens:
    """A token classifier's estimate for one issue (`classifier.Prediction` plus the model's label)."""
    tokens: float
    low: float | None
    high: float | None
    suggested: float | None
    suggested_pct: int | None
    source: str                        # "classifier vN (project · <model>)" / "classifier vN (pooled)"


def _times(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a * b


def estimate(answers: Mapping[str, Probs] | None, *, late: bool, history_project: Mapping[str, Sequence[float]],
             history_global: Mapping[str, Sequence[float]], rate: float, rate_source: str, hourly: float | None,
             hourly_source: str, bounds: Sequence[int], model_tokens: ModelTokens | None = None,
             model_review: tuple[float, str] | None = None) -> Estimate:
    """One issue's estimate. A token classifier's estimate (`model_tokens`) comes first; otherwise history lists
       (finished tickets' total tokens keyed by most-probable agent tier): the issue's own most-probable agent tier
       picks the project list (≥ HISTORY_MIN), else the global one, else the decider guess. The suggested budget is
       the source's percentile (classifier: its own, history and decider guess: SUGGESTED_PCT). A review
       classifier's (hours, source) in `model_review` replaces the decider's expected review hours. Costs needing
       the hourly rate are None when it is unset."""
    answers = answers or {}
    human_tier, human_p = most_probable(answers.get("human_tier"), options_for("human_tier", bounds))
    agent_tier, agent_p = most_probable(answers.get("agent_tier"), options_for("agent_tier", bounds))
    implement = expected_hours(answers.get("implement_hours"))
    review, review_source = expected_hours(answers.get("review_hours")), "decider"
    if model_review is not None:
        review, review_source = model_review

    tokens, low, high, source = None, None, None, "decider guess"
    pct = SUGGESTED_PCT
    if model_tokens is not None:
        m = model_tokens
        tokens, low, high, suggested, pct, source = m.tokens, m.low, m.high, m.suggested, m.suggested_pct, m.source
    else:
        for history, scope in ((history_project, "project"), (history_global, "all projects")):
            values = list(history.get(agent_tier, ())) if agent_tier is not None else []
            if len(values) >= HISTORY_MIN:
                tokens, low, high, n = history_tokens(values)
                suggested = high                 # history_tokens' p75 (SUGGESTED_PCT)
                source = f"history n={n} ({scope})"
                break
        else:
            tokens, low, high = decider_tokens(answers.get("agent_tokens"), bounds)
            suggested = decider_quantile(answers.get("agent_tokens"), bounds, SUGGESTED_PCT / 100)
    pct = None if tokens is None else pct

    agent_cost = None if tokens is None else tokens / 1_000_000 * rate
    human_cost = _times(implement, hourly)
    review_cost = _times(review, hourly)
    net = None if None in (human_cost, agent_cost, review_cost) else human_cost - agent_cost - review_cost
    return Estimate(human_tier, human_p, agent_tier, agent_p, implement, review, tokens, low, high, source,
                    suggested, pct, rate, rate_source, hourly, hourly_source, agent_cost, human_cost, review_cost, net,
                    bool(late), review_source)
