"""The shadow check (docs/prd/issue-estimates.md, "Stage 6"): whether a scope's classifier is shown. Pure, no
database: `queries.shadow_rows` picks the rows, `trainer.shadow_check` stores the result.

A row is one finished ticket: (the classifier's recorded prediction, the recorded baseline estimate, the actual),
newest last. Only the newest `window` rows count. The scope is live when the window is full, the classifier's median
|log(predicted ÷ actual)| is lower than the baseline estimate's, and the classifier is strictly closer on at least
`win_share` of the window's tickets: a tie (equal errors) is not a win, so a classifier that only matches the
baseline never goes live."""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Sequence

from .classifier import log_error


@dataclass
class Check:
    n: int                              # tickets in the window (at most `window`)
    error_classifier: float | None      # median log error; None without rows
    error_baseline: float | None
    win_share: float | None             # share of the window the classifier was strictly closer on
    live: bool


def check(rows: Sequence[tuple[float, float, float]], window: int, win_share: float) -> Check:
    """The check over the newest `window` of `rows` ((classifier, baseline, actual), newest last; all positive)."""
    recent = list(rows)[-window:] if window > 0 else []
    if not recent:
        return Check(0, None, None, None, False)
    ours = [log_error(c, actual) for c, _, actual in recent]
    theirs = [log_error(b, actual) for _, b, actual in recent]
    wins = sum(1 for a, b in zip(ours, theirs) if a < b) / len(recent)
    err_ours, err_theirs = statistics.median(ours), statistics.median(theirs)
    live = len(recent) == window and err_ours < err_theirs and wins >= win_share
    return Check(len(recent), err_ours, err_theirs, wins, live)
