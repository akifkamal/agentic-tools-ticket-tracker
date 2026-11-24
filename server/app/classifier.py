"""The stage 3 classifier (docs/prd/issue-estimates.md, "Stage 3: classifier"). Pure: no database access.

A training row is a dict:
- `answers`: the baseline score's answers, {question: {option: probability}} (current `scorer_version` only)
- `features`: the baseline score's features dict (numeric values are used, everything else is ignored), or None
- `tokens`: actual total tokens of the finished ticket, incl. subagents (kind "tokens")
- `review_hours`: hand-entered review hours, or None (kind "review")
- `finished_at`: the ticket's last usage `recorded_at` (any comparable value; orders the hold-out split)

Kind "tokens" labels a row by the training set's own token quartiles (`quartile_buckets`); kind "review" by the
`review_hours` option buckets (`HOURS`). The model is a StandardScaler + multinomial LogisticRegression pipeline over
`inputs()`, whose order comes from the question set and a feature-name list stored with the model."""
from __future__ import annotations

import bisect
import math
import pickle
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

import sklearn
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from . import estimates as est
from .questions import HOURS

KINDS = ("tokens", "review")
SUGGESTED_PCT = 90                 # percentile of the bucket distribution suggested as a budget
HOLDOUT_SHARE = 0.2
HOLDOUT_MIN = 10
HOUR_BOUNDS = (1, 4, 8, 24)        # HOURS bucket boundaries in hours (8-hour days); a boundary belongs above
MISSING = ":missing"

Row = Mapping[str, Any]
Predictor = Callable[[Row], "float | None"]


@dataclass
class Trained:
    model: Any                     # sklearn Pipeline; classes_ are bucket indices
    kind: str                      # "tokens" or "review"
    edges: list[float]             # tokens: min, q1, q2, q3, max; review: []
    medians: list[float]           # tokens: each bucket's median tokens; review: the HOURS midpoints
    feature_names: list[str]       # numeric features, in input order
    questions: list[tuple[str, tuple[str, ...]]]   # (question key, its options in order) at training time


@dataclass
class Prediction:
    probs: list[float]             # per bucket, in bucket order
    expected: float | None         # tokens: Σ p × bucket median; review: expected hours
    low: float | None              # tokens: smallest bucket span covering est.RANGE_COVER; review: None
    high: float | None
    suggested: float | None        # tokens: the SUGGESTED_PCT percentile; review: None
    suggested_pct: int | None


def _spec(questions) -> list[tuple[str, tuple[str, ...]]]:
    """(key, options) pairs from Question objects or from pairs already in that shape."""
    return [(q.key, tuple(q.options)) if hasattr(q, "key") else (q[0], tuple(q[1])) for q in questions]


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def feature_names(rows: Sequence[Row]) -> list[str]:
    """The features that are numeric in at least one row, sorted."""
    return sorted({k for r in rows for k, v in (r.get("features") or {}).items() if _number(v) is not None})


def inputs(answers: Mapping[str, Mapping[str, float]] | None, features: Mapping[str, Any] | None, questions,
           names: Sequence[str]) -> tuple[list[float], list[str]]:
    """The model's input vector and its column names: every question's every option probability (in question-set
       order, missing = 0), then for each name in `names` its value (missing or non-numeric = 0) and a missing
       indicator."""
    answers, features = answers or {}, features or {}
    values, columns = [], []
    for key, options in _spec(questions):
        probs = answers.get(key) or {}
        for option in options:
            values.append(_number(probs.get(option)) or 0.0)
            columns.append(f"{key}={option}")
    for name in names:
        v = _number(features.get(name))
        values += [v or 0.0, 1.0 if v is None else 0.0]
        columns += [name, name + MISSING]
    return values, columns


def quartile_buckets(tokens: Sequence[float]) -> tuple[list[float], list[float]]:
    """Edges (min, q1, q2, q3, max; linear-interpolated quartiles) and each bucket's median tokens. Equal edges
       leave empty buckets; an empty bucket's median is the geometric midpoint of its edges."""
    ordered = sorted(float(t) for t in tokens)
    if not ordered:
        raise ValueError("no token counts")
    q2, q1, q3, _ = est.history_tokens(ordered)
    edges = [ordered[0], q1, q2, q3, ordered[-1]]
    buckets: list[list[float]] = [[] for _ in range(4)]
    for t in ordered:
        buckets[token_label(t, edges)].append(t)
    medians = [statistics.median(b) if b else math.sqrt(max(lo, 1.0) * max(hi, 1.0))
               for b, lo, hi in zip(buckets, edges, edges[1:])]
    return edges, medians


def token_label(tokens: float, edges: Sequence[float]) -> int:
    """The quartile bucket of a token count; a value on an inner edge belongs to the bucket above it."""
    return bisect.bisect_right(list(edges[1:-1]), tokens)


def hour_label(hours: float) -> int:
    """The index of the HOURS option an hour count falls in; a boundary belongs to the bucket above it."""
    return bisect.bisect_right(HOUR_BOUNDS, hours)


def _actual(row: Row, kind: str) -> float | None:
    return _number(row.get("tokens" if kind == "tokens" else "review_hours"))


def train(rows: Sequence[Row], kind: str, questions) -> Trained:
    """Fit a model on `rows` (rows without a positive label for `kind` are skipped). Raises ValueError when fewer
       than two label classes remain."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    rows = [r for r in rows if (_actual(r, kind) or 0) > 0]
    if kind == "tokens":
        edges, medians = quartile_buckets([_actual(r, kind) for r in rows]) if rows else ([], [])
        labels = [token_label(_actual(r, kind), edges) for r in rows]
    else:
        edges, medians = [], list(est.HOUR_MIDPOINTS.values())
        labels = [hour_label(_actual(r, kind)) for r in rows]
    if len(set(labels)) < 2:
        raise ValueError("training needs at least two label classes")
    spec, names = _spec(questions), feature_names(rows)
    x = [inputs(r.get("answers"), r.get("features"), spec, names)[0] for r in rows]
    model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, random_state=0))
    model.fit(x, labels)
    return Trained(model, kind, edges, medians, names, spec)


def from_probs(trained: Trained, probs: Sequence[float]) -> Prediction:
    """A prediction from bucket probabilities (in bucket order)."""
    probs = [float(p) for p in probs]
    if trained.kind == "review":
        return Prediction(probs, est.expected_hours(dict(zip(HOURS, probs))), None, None, None, None)
    expected = sum(p * m for p, m in zip(probs, trained.medians)) / (sum(probs) or 1.0)
    span = est.cover_span(probs)
    low, high = (trained.edges[span[0]], trained.edges[span[1] + 1]) if span else (None, None)
    return Prediction(probs, expected, low, high, est.bucket_quantile(probs, trained.edges, SUGGESTED_PCT / 100),
                      SUGGESTED_PCT)


def predict(trained: Trained, answers, features) -> Prediction:
    x, _ = inputs(answers, features, trained.questions, trained.feature_names)
    proba = trained.model.predict_proba([x])[0]
    probs = [0.0] * len(trained.medians)
    for cls, p in zip(trained.model.classes_, proba):     # classes absent from training stay at 0
        probs[int(cls)] = float(p)
    return from_probs(trained, probs)


def holdout_split(rows: Sequence[Row]) -> tuple[list[Row], list[Row]]:
    """(train, holdout): the holdout is the newest HOLDOUT_SHARE of the rows by `finished_at`, at least
       HOLDOUT_MIN (capped at all rows)."""
    ordered = sorted(rows, key=lambda r: r["finished_at"])
    n = min(len(ordered), max(HOLDOUT_MIN, math.ceil(len(ordered) * HOLDOUT_SHARE)))
    return ordered[:len(ordered) - n], ordered[len(ordered) - n:]


def log_error(expected: float, actual: float) -> float:
    """|log(expected ÷ actual)|; both must be positive."""
    return abs(math.log(expected / actual))


def evaluate(candidate_predict: Predictor, current_predict: Predictor, holdout: Sequence[Row],
             kind: str = "tokens") -> tuple[float | None, float | None, bool]:
    """(median error of the candidate, median error of the current predictor, promote). Only rows where both
       predictors give a positive value and the actual is positive count, for both medians alike; without any
       such row both errors are None and nothing is promoted. Promote only when the candidate is strictly lower."""
    cand, cur = [], []
    for row in holdout:
        actual, c, k = _actual(row, kind), candidate_predict(row), current_predict(row)
        if actual is None or c is None or k is None or min(actual, c, k) <= 0:
            continue
        cand.append(log_error(c, actual))
        cur.append(log_error(k, actual))
    if not cand:
        return None, None, False
    c_err, k_err = statistics.median(cand), statistics.median(cur)
    return c_err, k_err, c_err < k_err


def dump(trained: Trained) -> bytes:
    """The pickled model; store it with `sklearn.__version__`."""
    return pickle.dumps(trained, protocol=pickle.HIGHEST_PROTOCOL)


def load(blob: bytes, sklearn_version: str) -> Trained | None:
    """The model in `blob`, or None when it was saved by another scikit-learn version or can't be unpickled
       (the next training check retrains). Blobs come only from this server's own database."""
    if sklearn_version != sklearn.__version__:
        return None
    try:
        trained = pickle.loads(blob)
    except Exception:
        return None
    return trained if isinstance(trained, Trained) else None
