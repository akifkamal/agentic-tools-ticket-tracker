"""Strands Decider client: one `POST /v1/systemone` request answers every question for an issue.

See docs/plan.md, "Spike findings". The server refuses (422) a prompt longer than its context window and answers
503 while busy."""
from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass

import httpx

from .questions import YES_NO, Question

SUM_TOLERANCE = 0.02
_COUNTS = re.compile(r"prompt of (\d+) tokens \((\d+) state \+ (\d+) question\)")
_LIMIT = re.compile(r"context window of (\d+)")


class DeciderError(Exception):
    pass


class DeciderUnavailable(DeciderError):
    """The decider can't be reached or isn't ready: connect error, timeout, or still 503 after the retries. Unlike
       a bad answer this says nothing about the issue, so the scorer stops the pass and retries soon."""


class ContextTooLong(DeciderError):
    """422: state + question exceed the window. Counts are None when the detail doesn't name them."""

    def __init__(self, detail: str):
        super().__init__(f"decider context window exceeded: {detail}")
        counts, limit = _COUNTS.search(detail), _LIMIT.search(detail)
        self.prompt_tokens, self.state_tokens, self.question_tokens = (
            tuple(int(n) for n in counts.groups()) if counts else (None, None, None))
        self.limit = int(limit.group(1)) if limit else None


@dataclass
class Answers:
    probs: dict[str, dict[str, float]]   # {question key: {option: probability}}
    model: str | None                    # the model that answered, for scorer_version
    input_tokens: int | None = None


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return detail if isinstance(detail, str) else str(detail or response.text[:500])


def _prob(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f"bad probability {value!r}")
    return float(value)


def _normalize(question: Question, answer) -> dict[str, float]:
    if not isinstance(answer, dict) or answer.get("type") != question.type:
        raise ValueError(f"expected a {question.type} answer")
    if question.type == "noul":
        p = _prob(answer.get("noul"))
        return dict(zip(YES_NO, (p, 1 - p)))
    probs = answer.get("probabilities")
    if not isinstance(probs, dict) or set(probs) != set(question.options):
        raise ValueError(f"options {sorted(probs or [])} != {sorted(question.options)}")
    out = {opt: _prob(probs[opt]) for opt in question.options}
    if not math.isclose(sum(out.values()), 1, abs_tol=SUM_TOLERANCE):
        raise ValueError(f"probabilities sum to {sum(out.values()):.3f}")
    return out


class Decider:
    def __init__(self, url: str, http: httpx.AsyncClient, model: str | None = None, timeout: float = 300,
                 retries: int = 3, backoff: float = 2.0):
        self.url = url.rstrip("/")
        self.http = http
        self.model = model
        self.timeout = timeout      # generous: ~41 s per issue on CPU, more under load
        self.retries = retries      # extra attempts on 503 (busy)
        self.backoff = backoff      # seconds, doubled per attempt

    async def health(self) -> dict:
        try:
            response = await self.http.get(f"{self.url}/health", timeout=self.timeout)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as e:  # /health fails until the warm-up has finished
            raise DeciderUnavailable(f"decider health check failed: {e!r}") from e

    async def decide(self, state: str, questions: list[Question]) -> Answers:
        body = {"state": state, "questions": {x.key: x.payload() for x in questions}}
        if self.model:
            body["model"] = self.model
        response = await self._post(body)
        try:
            data = response.json()
            answers = data["answers"]
            if not isinstance(answers, dict):
                raise TypeError("answers is not an object")
        except (ValueError, KeyError, TypeError) as e:
            raise DeciderError(f"malformed decider response: {e}") from e
        probs = {}
        for question in questions:
            if question.key not in answers:
                raise DeciderError(f"decider did not answer {question.key}")
            try:
                probs[question.key] = _normalize(question, answers[question.key])
            except ValueError as e:
                raise DeciderError(f"bad answer for {question.key}: {e}") from e
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return Answers(probs, data.get("model"), usage.get("input_tokens"))

    async def _post(self, body: dict) -> httpx.Response:
        for attempt in range(self.retries + 1):
            try:
                response = await self.http.post(f"{self.url}/v1/systemone", json=body, timeout=self.timeout)
            except httpx.HTTPError as e:
                raise DeciderUnavailable(f"decider request failed: {e!r}") from e
            if response.status_code == 503 and attempt < self.retries:
                await asyncio.sleep(self.backoff * 2 ** attempt)
                continue
            if response.status_code == 503:
                raise DeciderUnavailable(f"decider returned 503 after {self.retries} retries: {_detail(response)}")
            if response.status_code == 422 and "context window" in _detail(response):
                raise ContextTooLong(_detail(response))
            if response.status_code != 200:
                raise DeciderError(f"decider returned {response.status_code}: {_detail(response)}")
            return response
        raise AssertionError("unreachable")
