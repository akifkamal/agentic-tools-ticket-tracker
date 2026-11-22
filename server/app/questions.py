"""The questions the decider answers for each issue (docs/prd/issue-estimates.md, "Questions asked per issue").

Ordered questions use `choice` with descriptive option text, which the spike found sharper than `score`. Yes/no
questions use `noul`; their options are always "yes" and "no". Everything here feeds `scorer_version`, so changing
any wording re-versions the scores."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from .config import Settings

YES_NO = ("yes", "no")


@dataclass(frozen=True)
class Question:
    key: str
    type: str                   # "choice" or "noul"
    instructions: str
    options: dict[str, str]     # option -> short description, in order; noul: {"yes": .., "no": ..}

    def payload(self) -> dict:
        """The question as the decider's System One API expects it."""
        if self.type == "noul":
            return {"type": "noul", "instructions": self.instructions,
                    "criteria": {"true": self.options["yes"], "false": self.options["no"]}}
        return {"type": "choice", "instructions": self.instructions, "criteria": dict(self.options)}


def _noul(key: str, instructions: str, yes: str, no: str) -> Question:
    return Question(key, "noul", instructions, {"yes": yes, "no": no})


TIERS_HUMAN = {
    "1": "trivial: minutes, a one-line or text-only change",
    "2": "easy: an hour or two, a small local change",
    "3": "moderate: about a day, several related changes",
    "4": "hard: several days, design work across components",
    "5": "very hard: weeks, architectural or cross-cutting work",
}
TIERS_AGENT = {
    "1": "trivial: a single obvious edit, done in one step",
    "2": "easy: a few edits in files the issue points to",
    "3": "moderate: needs exploring the code and running tests",
    "4": "hard: many files, unclear approach, several iterations",
    "5": "very hard: likely to fail or need heavy human guidance",
}
HOURS = {
    "<1h": "under an hour",
    "1-4h": "one to four hours",
    "4h-1d": "half a day to a full working day",
    "1-3d": "one to three working days",
    ">3d": "more than three working days",
}


def _tokens(n: int) -> str:
    for scale, suffix in ((1_000_000, "M"), (1_000, "K")):
        if n >= scale:
            return f"{n / scale:g}{suffix}"
    return str(n)


def token_options(bounds: list[int]) -> dict[str, str]:
    """Buckets from AGENT_TOKEN_BUCKETS boundaries: [200K, 1M] -> <200K, 200K-1M, >1M."""
    labels = [_tokens(b) for b in bounds]
    options = {f"<{labels[0]}": f"fewer than {labels[0]} tokens"}
    for lo, hi in zip(labels, labels[1:]):
        options[f"{lo}-{hi}"] = f"between {lo} and {hi} tokens"
    options[f">{labels[-1]}"] = f"more than {labels[-1]} tokens"
    return options


def question_set(settings: Settings) -> list[Question]:
    return [
        Question("human_tier", "choice", "How complex is this issue for a human developer familiar with the "
                 "codebase?", TIERS_HUMAN),
        Question("implement_hours", "choice", "How many hours would a human developer need to implement this "
                 "issue, including tests?", HOURS),
        Question("review_hours", "choice", "How many hours would a human need to review the change that resolves "
                 "this issue?", HOURS),
        Question("agent_tier", "choice", "How difficult is this issue for an autonomous coding agent?", TIERS_AGENT),
        Question("agent_tokens", "choice", "How many tokens (input plus output, all model calls) would a coding "
                 "agent consume to resolve this issue?", token_options(settings.agent_token_buckets)),
        _noul("spec_clear", "Is the issue actionable as written, without asking for clarification?",
              "clear enough to start work now", "needs clarification first"),
        Question("verification", "choice", "Can the result be verified automatically?", {
            "auto": "automated tests or checks can confirm the fix",
            "manual": "a person has to check it by hand",
        }),
        _noul("env_setup", "Does working on this issue need external services, secrets or data to run?",
              "needs services, secrets or data", "runs with the repository alone"),
        _noul("schema_change", "Does this issue need a database schema change or a data migration?",
              "needs a schema change or migration", "no schema or data migration"),
        _noul("multi_module", "Does resolving this issue touch more than one module or component?",
              "touches several modules", "stays within one module"),
        _noul("needs_tests", "Does resolving this issue need new or changed tests?",
              "tests must be added or changed", "no test changes needed"),
    ]


def scorer_version(questions: list[Question], decider_model: str | None) -> str:
    """Short stable hash of everything sent to the decider (keys, types, wording, options) plus the model id."""
    blob = json.dumps({"model": decider_model, "questions": [[x.key, x.payload()] for x in questions]},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:12]
