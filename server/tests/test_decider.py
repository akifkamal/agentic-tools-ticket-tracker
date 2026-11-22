"""Decider adapter and question set (no network: httpx.MockTransport)."""
import asyncio
import json
import unittest

import httpx

from app import questions as q
from app.config import Settings, parse_token_buckets
from app.decider import ContextTooLong, Decider, DeciderError, DeciderUnavailable

MODEL = "strands-decider-2B-qwen3.5-v1-2610"
QUESTIONS = q.question_set(Settings())


def good_answers(questions=QUESTIONS):
    answers = {}
    for question in questions:
        if question.type == "noul":
            answers[question.key] = {"type": "noul", "noul": 0.8}
        else:
            opts = list(question.options)
            probs = {o: (0.6 if i == 0 else 0.4 / (len(opts) - 1)) for i, o in enumerate(opts)}
            answers[question.key] = {"type": "choice", "choice": opts[0], "probabilities": probs, "confidence": 0.6}
    return answers


def ok(answers=None, model=MODEL):
    return httpx.Response(200, json={"model": model, "answers": good_answers() if answers is None else answers,
                                     "usage": {"input_tokens": 1234, "output_tokens": 1}, "latency_ms": 900})


def decide(handler, state="issue text", questions=QUESTIONS, **kwargs):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            decider = Decider("http://decider:8080", http, backoff=0, **kwargs)
            return await decider.decide(state, questions)
    return asyncio.run(run())


class QuestionsTest(unittest.TestCase):
    def test_question_set(self):
        keys = [x.key for x in QUESTIONS]
        self.assertEqual(keys, ["human_tier", "implement_hours", "review_hours", "agent_tier", "agent_tokens",
                                "spec_clear", "verification", "env_setup", "schema_change", "multi_module",
                                "needs_tests"])
        types = {x.key: x.type for x in QUESTIONS}
        for key in ("human_tier", "implement_hours", "review_hours", "agent_tier", "agent_tokens", "verification"):
            self.assertEqual(types[key], "choice", key)
        for key in ("spec_clear", "env_setup", "schema_change", "multi_module", "needs_tests"):
            self.assertEqual(types[key], "noul", key)
        by_key = {x.key: x for x in QUESTIONS}
        self.assertEqual(list(by_key["implement_hours"].options), ["<1h", "1-4h", "4h-1d", "1-3d", ">3d"])
        self.assertEqual(list(by_key["review_hours"].options), list(by_key["implement_hours"].options))
        self.assertEqual(list(by_key["human_tier"].options), ["1", "2", "3", "4", "5"])
        self.assertEqual(list(by_key["verification"].options), ["auto", "manual"])
        self.assertEqual(list(by_key["spec_clear"].options), ["yes", "no"])
        for question in QUESTIONS:
            self.assertTrue(question.instructions)
            self.assertTrue(all(question.options.values()), question.key)

    def test_agent_tokens_follow_buckets(self):
        default = {x.key: x for x in QUESTIONS}["agent_tokens"]
        self.assertEqual(list(default.options), ["<200K", "200K-1M", "1M-3M", "3M-10M", ">10M"])
        custom = q.question_set(Settings(agent_token_buckets=parse_token_buckets("500K,2.5M")))
        self.assertEqual(list({x.key: x for x in custom}["agent_tokens"].options), ["<500K", "500K-2.5M", ">2.5M"])

    def test_scorer_version(self):
        v1 = q.scorer_version(QUESTIONS, MODEL)
        self.assertEqual(v1, q.scorer_version(q.question_set(Settings()), MODEL))
        self.assertLessEqual(len(v1), 16)
        self.assertNotEqual(v1, q.scorer_version(QUESTIONS, MODEL + "-v2"))
        changed = [q.Question(x.key, x.type, x.instructions,
                              {**x.options, "yes": "changed"} if x.key == "spec_clear" else x.options)
                   for x in QUESTIONS]
        self.assertNotEqual(v1, q.scorer_version(changed, MODEL))
        buckets = q.question_set(Settings(agent_token_buckets=parse_token_buckets("100K,1M")))
        self.assertNotEqual(v1, q.scorer_version(buckets, MODEL))


class DeciderTest(unittest.TestCase):
    def test_request_shape_and_normalization(self):
        seen = []

        def handler(request):
            seen.append(request)
            return ok()

        answers = decide(handler, state="Fix the login bug")
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/systemone"))
        body = json.loads(request.content)
        self.assertEqual(body["state"], "Fix the login bug")
        self.assertEqual(list(body["questions"]), [x.key for x in QUESTIONS])
        noul = body["questions"]["spec_clear"]
        self.assertEqual(noul["type"], "noul")
        self.assertEqual(set(noul["criteria"]), {"true", "false"})
        choice = body["questions"]["implement_hours"]
        self.assertEqual(choice["type"], "choice")
        self.assertEqual(list(choice["criteria"]), ["<1h", "1-4h", "4h-1d", "1-3d", ">3d"])
        self.assertTrue(all(choice["criteria"].values()))

        self.assertEqual(answers.model, MODEL)
        self.assertEqual(answers.input_tokens, 1234)
        self.assertEqual(set(answers.probs), {x.key for x in QUESTIONS})
        self.assertAlmostEqual(answers.probs["spec_clear"]["yes"], 0.8)
        self.assertAlmostEqual(answers.probs["spec_clear"]["no"], 0.2)
        self.assertAlmostEqual(answers.probs["implement_hours"]["<1h"], 0.6)
        self.assertEqual(set(answers.probs["agent_tokens"]), {"<200K", "200K-1M", "1M-3M", "3M-10M", ">10M"})

    def test_model_override_sent(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return ok()

        decide(handler, model="other-model")
        self.assertEqual(seen[0]["model"], "other-model")
        decide(handler)
        self.assertNotIn("model", seen[1])

    def test_missing_key(self):
        answers = good_answers()
        del answers["needs_tests"]
        with self.assertRaisesRegex(DeciderError, "needs_tests"):
            decide(lambda r: ok(answers))

    def test_wrong_options(self):
        answers = good_answers()
        probs = answers["verification"]["probabilities"]
        probs["maybe"] = probs.pop("manual")
        with self.assertRaisesRegex(DeciderError, "verification"):
            decide(lambda r: ok(answers))

    def test_bad_sum(self):
        answers = good_answers()
        answers["human_tier"]["probabilities"]["1"] = 0.9
        with self.assertRaisesRegex(DeciderError, "human_tier"):
            decide(lambda r: ok(answers))

    def test_bad_noul_and_type(self):
        for bad in ({"type": "noul", "noul": 1.5}, {"type": "noul"}, {"type": "choice", "probabilities": {}}):
            answers = good_answers()
            answers["env_setup"] = bad
            with self.assertRaises(DeciderError):
                decide(lambda r: ok(answers))

    def test_malformed_body(self):
        for response in (httpx.Response(200, text="not json"), httpx.Response(200, json={"answers": []}),
                         httpx.Response(200, json=[1])):
            with self.assertRaises(DeciderError):
                decide(lambda r, response=response: response)

    def test_context_too_long(self):
        detail = ("prompt of 4156 tokens (4074 state + 82 question) exceeds the context window of 4096 tokens")
        with self.assertRaises(ContextTooLong) as cm:
            decide(lambda r: httpx.Response(422, json={"detail": detail}))
        err = cm.exception
        self.assertIsInstance(err, DeciderError)
        self.assertEqual((err.prompt_tokens, err.state_tokens, err.question_tokens, err.limit),
                         (4156, 4074, 82, 4096))

    def test_context_too_long_without_counts(self):
        with self.assertRaises(ContextTooLong) as cm:
            decide(lambda r: httpx.Response(422, json={"detail": "input exceeds the context window"}))
        self.assertIsNone(cm.exception.prompt_tokens)

    def test_other_422(self):
        with self.assertRaises(DeciderError) as cm:
            decide(lambda r: httpx.Response(422, json={"detail": [{"msg": "field required"}]}))
        self.assertNotIsInstance(cm.exception, ContextTooLong)

    def test_other_http_error(self):
        with self.assertRaises(DeciderError) as cm:
            decide(lambda r: httpx.Response(500, text="boom"))
        self.assertNotIsInstance(cm.exception, DeciderUnavailable)  # a bad answer, not an unreachable decider

    def test_transport_error(self):
        for error in (httpx.ConnectError("refused"), httpx.ReadTimeout("slow")):
            def handler(request, error=error):
                raise error
            with self.assertRaises(DeciderUnavailable):
                decide(handler)

    def test_503_retried_then_success(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(503, json={"detail": "busy"}) if len(calls) < 3 else ok()

        answers = decide(handler, retries=3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(answers.model, MODEL)

    def test_503_exhausted(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(503, json={"detail": "busy"})

        with self.assertRaisesRegex(DeciderUnavailable, "503"):
            decide(handler, retries=2)
        self.assertEqual(len(calls), 3)

    def test_health(self):
        def handler(request):
            self.assertEqual((request.method, request.url.path), ("GET", "/health"))
            return httpx.Response(200, json={"model": MODEL, "max_length": 4096})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                return await Decider("http://decider:8080/", http).health()
        self.assertEqual(asyncio.run(run())["model"], MODEL)

    def test_health_failure_is_unavailable(self):
        async def run(handler):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                return await Decider("http://decider:8080/", http).health()

        def refused(request):
            raise httpx.ConnectError("refused")
        for handler in (refused, lambda r: httpx.Response(503, json={"detail": "warming up"})):
            with self.assertRaises(DeciderUnavailable):
                asyncio.run(run(handler))


if __name__ == "__main__":
    unittest.main()
