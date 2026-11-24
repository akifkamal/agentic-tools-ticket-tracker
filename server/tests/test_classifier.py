"""Classifier core tests (pure, no DB): inputs, quartile buckets, training, prediction, hold-out evaluation and
model blobs."""
import math
import random
import statistics
import unittest
from datetime import datetime, timedelta, timezone

import sklearn

from app import classifier as clf
from app import estimates as est
from app.config import Settings
from app.questions import question_set

QUESTIONS = question_set(Settings())
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
TIER_TOKENS = {"1": 50_000, "2": 200_000, "3": 800_000, "4": 3_000_000, "5": 12_000_000}


def tier_answers(tier, rng):
    """The decider's answers for an issue whose agent tier is `tier`, with mild noise on the probabilities and
       an `agent_tokens` guess that ignores the tier (so the decider guess is uninformative)."""
    main = 0.7 + rng.random() * 0.2
    rest = (1 - main) / 4
    return {
        "agent_tier": {t: (main if t == tier else rest) for t in "12345"},
        "human_tier": {"3": 1.0},
        "implement_hours": {"1-4h": 1.0},
        "review_hours": {"<1h": 1.0},
        "agent_tokens": {"200K-1M": 1.0},
        "spec_clear": {"yes": 0.8, "no": 0.2},
    }


def make_rows(n, *, seed=1, noise=False):
    rng = random.Random(seed)
    rows = []
    for i in range(n):
        tier = "12345"[i % 5]
        if noise:
            tokens = math.exp(rng.uniform(math.log(50_000), math.log(12_000_000)))
        else:
            tokens = TIER_TOKENS[tier] * math.exp(rng.uniform(-0.2, 0.2))
        rows.append({"answers": tier_answers(tier, rng), "features": {"n_named_files": rng.randint(0, 3)},
                     "tokens": tokens, "review_hours": None, "finished_at": T0 + timedelta(days=i)})
    rng.shuffle(rows)
    return rows


def decider_guess(row):
    return est.decider_tokens(row["answers"].get("agent_tokens"), Settings().agent_token_buckets)[0]


class InputsTest(unittest.TestCase):
    def test_order_from_question_set_and_missing_indicators(self):
        values, names = clf.inputs({"agent_tier": {"3": 0.6, "5": 0.4}, "bogus": {"x": 1.0}},
                                   {"n_named_files": 2, "callers_max": None, "codegraph": "ok", "flag": True},
                                   QUESTIONS, ["callers_max", "n_named_files", "n_repo_files"])
        expected_names = [f"{q.key}={o}" for q in QUESTIONS for o in q.options]
        expected_names += ["callers_max", "callers_max:missing", "n_named_files", "n_named_files:missing",
                           "n_repo_files", "n_repo_files:missing"]
        self.assertEqual(names, expected_names)
        self.assertEqual(len(values), len(names))
        got = dict(zip(names, values))
        self.assertEqual(got["agent_tier=3"], 0.6)
        self.assertEqual(got["agent_tier=5"], 0.4)
        self.assertEqual(got["agent_tier=1"], 0.0)
        self.assertEqual(got["human_tier=1"], 0.0)
        self.assertEqual((got["callers_max"], got["callers_max:missing"]), (0.0, 1.0))
        self.assertEqual((got["n_named_files"], got["n_named_files:missing"]), (2.0, 0.0))
        self.assertEqual((got["n_repo_files"], got["n_repo_files:missing"]), (0.0, 1.0))

    def test_feature_names_numeric_only_sorted(self):
        rows = [{"features": {"n_repo_files": 10, "codegraph": "ok", "retrieval_scores": [1.0], "flag": True}},
                {"features": {"callers_max": 3.5, "callers_sum": None}}, {"features": None}]
        self.assertEqual(clf.feature_names(rows), ["callers_max", "n_repo_files"])

    def test_same_order_for_every_call(self):
        a = clf.inputs({}, {}, QUESTIONS, ["x"])[1]
        b = clf.inputs({"agent_tier": {"1": 1.0}}, {"x": 1}, QUESTIONS, ["x"])[1]
        self.assertEqual(a, b)


class QuartileTest(unittest.TestCase):
    def test_edges_and_medians(self):
        tokens = [100, 200, 300, 400, 500, 600, 700, 800, 900]
        edges, medians = clf.quartile_buckets(tokens)
        self.assertEqual(edges, [100, 300, 500, 700, 900])
        # buckets: [100,200] [300,400] [500,600] [700,800,900]; a value on an edge belongs to the bucket above
        self.assertEqual(medians, [150, 350, 550, 800])
        self.assertEqual([clf.token_label(t, edges) for t in (100, 299, 300, 700, 900)], [0, 0, 1, 3, 3])

    def test_duplicates(self):
        edges, medians = clf.quartile_buckets([1000] * 6 + [5000, 9000])
        self.assertEqual(edges[0], 1000)
        self.assertEqual(edges[-1], 9000)
        self.assertEqual(edges, sorted(edges))
        self.assertEqual(len(medians), 4)
        # empty buckets get the geometric midpoint of their edges, so every median is positive and finite
        for lo, hi, m in zip(edges, edges[1:], medians):
            self.assertTrue(lo <= m <= hi, (lo, m, hi))

    def test_single_value(self):
        edges, medians = clf.quartile_buckets([2000, 2000])
        self.assertEqual(edges, [2000] * 5)
        self.assertEqual(medians, [2000] * 4)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            clf.quartile_buckets([])


class HoldoutTest(unittest.TestCase):
    def test_sizes_and_newest(self):
        for n, size in ((50, 10), (100, 20), (51, 11), (30, 10)):
            rows = make_rows(n)
            train, hold = clf.holdout_split(rows)
            self.assertEqual((len(train), len(hold)), (n - size, size), n)
            self.assertLess(max(r["finished_at"] for r in train), min(r["finished_at"] for r in hold))

    def test_log_error(self):
        self.assertAlmostEqual(clf.log_error(200, 100), math.log(2))
        self.assertAlmostEqual(clf.log_error(50, 100), math.log(2))
        self.assertEqual(clf.log_error(7, 7), 0.0)


class EvaluateTest(unittest.TestCase):
    def test_none_rows_excluded_from_both(self):
        hold = [{"tokens": 100.0}, {"tokens": 100.0}, {"tokens": 100.0}]
        cand = iter([100.0, 400.0, 100.0])
        cur = iter([200.0, None, 200.0])
        c, k, promote = clf.evaluate(lambda r: next(cand), lambda r: next(cur), hold)
        self.assertAlmostEqual(c, 0.0)                 # the 400 row is left out with the current's None
        self.assertAlmostEqual(k, math.log(2))
        self.assertTrue(promote)

    def test_equal_error_not_promoted(self):
        hold = [{"tokens": 100.0}] * 3
        self.assertFalse(clf.evaluate(lambda r: 200.0, lambda r: 50.0, hold)[2])

    def test_nothing_comparable(self):
        self.assertEqual(clf.evaluate(lambda r: None, lambda r: 1.0, [{"tokens": 5.0}]), (None, None, False))

    def test_review_kind_uses_review_hours(self):
        hold = [{"tokens": None, "review_hours": 2.0}]
        c, k, promote = clf.evaluate(lambda r: 2.0, lambda r: 4.0, hold, kind="review")
        self.assertEqual((c, promote), (0.0, True))
        self.assertAlmostEqual(k, math.log(2))


class TrainTokensTest(unittest.TestCase):
    def test_separable_tiers_promoted(self):
        rows = make_rows(100)
        train, hold = clf.holdout_split(rows)
        trained = clf.train(train, "tokens", QUESTIONS)
        self.assertEqual(trained.kind, "tokens")
        self.assertEqual(len(trained.edges), 5)
        self.assertEqual(trained.feature_names, ["n_named_files"])
        cand = lambda r: clf.predict(trained, r["answers"], r["features"]).expected
        c, k, promote = clf.evaluate(cand, decider_guess, hold)
        self.assertLess(c, k)
        self.assertTrue(promote)
        # a tier-1 issue lands in the lowest bucket, a tier-5 issue in the highest
        rng = random.Random(9)
        low = clf.predict(trained, tier_answers("1", rng), {"n_named_files": 1})
        high = clf.predict(trained, tier_answers("5", rng), {"n_named_files": 1})
        self.assertEqual(max(range(4), key=lambda i: low.probs[i]), 0)
        self.assertEqual(max(range(4), key=lambda i: high.probs[i]), 3)
        self.assertLess(low.expected, high.expected)

    def test_noise_not_promoted(self):
        # Labels unrelated to the inputs. A pure-noise candidate can still win by chance on a 20-row hold-out
        # (about a third of seeds do), so this pins one seed as a deterministic check of the comparison.
        rows = make_rows(100, seed=3, noise=True)
        train, hold = clf.holdout_split(rows)
        trained = clf.train(train, "tokens", QUESTIONS)
        median = statistics.median(r["tokens"] for r in train)
        cand = lambda r: clf.predict(trained, r["answers"], r["features"]).expected
        self.assertFalse(clf.evaluate(cand, lambda r: median, hold)[2])

    def test_prediction_shape_and_p90(self):
        trained = clf.train(make_rows(60), "tokens", QUESTIONS)
        p = clf.predict(trained, tier_answers("3", random.Random(2)), {})
        self.assertEqual(len(p.probs), 4)
        self.assertAlmostEqual(sum(p.probs), 1.0)
        self.assertAlmostEqual(p.expected, sum(w * m for w, m in zip(p.probs, trained.medians)))
        self.assertEqual(p.suggested_pct, 90)
        self.assertAlmostEqual(p.suggested, est.bucket_quantile(p.probs, trained.edges, 0.9))
        self.assertIn(p.low, trained.edges)
        self.assertIn(p.high, trained.edges)
        self.assertLessEqual(p.low, p.expected)

    def test_p90_log_interpolation_and_range(self):
        trained = clf.Trained(model=None, kind="tokens", edges=[100.0, 1000.0, 10_000.0, 100_000.0, 1e6],
                              medians=[300.0, 3000.0, 30_000.0, 300_000.0], feature_names=[], questions=[])
        p = clf.from_probs(trained, [0.1, 0.4, 0.3, 0.2])
        # 0.9 lands in the last bucket at f = (0.9 - 0.8) / 0.2 = 0.5: 1e5 × 10^0.5
        self.assertAlmostEqual(p.suggested, 100_000 * 10 ** 0.5)
        self.assertAlmostEqual(p.expected, 0.1 * 300 + 0.4 * 3000 + 0.3 * 30_000 + 0.2 * 300_000)
        # smallest span covering 80 %: buckets 1-3 (0.9); 0-2 is 0.8, also three wide, but has less probability
        self.assertEqual((p.low, p.high), (1000.0, 1e6))

    def test_absent_class(self):
        # most tickets share one token count, so q1 = q2 = that count and buckets 0 and 1 stay empty
        rows = make_rows(40)
        for i, r in enumerate(rows):
            r["tokens"] = 5000 if i < 30 else 9000 + i
        trained = clf.train(rows, "tokens", QUESTIONS)
        self.assertEqual(sorted(int(c) for c in trained.model.classes_), [2, 3])
        p = clf.predict(trained, rows[0]["answers"], rows[0]["features"])
        self.assertEqual(len(p.probs), 4)
        self.assertEqual(p.probs[:2], [0.0, 0.0])
        self.assertAlmostEqual(sum(p.probs), 1.0)

    def test_one_class_rejected(self):
        rows = make_rows(20)
        for r in rows:
            r["tokens"] = 5000
        with self.assertRaises(ValueError):
            clf.train(rows, "tokens", QUESTIONS)


class TrainReviewTest(unittest.TestCase):
    def test_review_kind(self):
        rng = random.Random(5)
        hours = {"1": 0.5, "2": 2.0, "3": 6.0, "4": 16.0, "5": 40.0}
        rows = []
        for i in range(60):
            tier = "12345"[i % 5]
            rows.append({"answers": tier_answers(tier, rng), "features": {}, "tokens": 1000.0,
                         "review_hours": hours[tier], "finished_at": T0 + timedelta(days=i)})
        self.assertEqual([clf.hour_label(h) for h in (0.5, 1.0, 3.9, 4.0, 8.0, 24.0, 40.0)], [0, 1, 1, 2, 3, 4, 4])
        trained = clf.train(rows, "review", QUESTIONS)
        self.assertEqual(trained.kind, "review")
        p = clf.predict(trained, tier_answers("5", rng), {})
        self.assertEqual(len(p.probs), 5)
        self.assertAlmostEqual(p.expected, est.expected_hours(dict(zip(est.HOUR_MIDPOINTS, p.probs))))
        self.assertGreater(p.expected, 20)
        self.assertLess(clf.predict(trained, tier_answers("1", rng), {}).expected, 2)
        self.assertIsNone(p.suggested)


class BlobTest(unittest.TestCase):
    def test_round_trip_and_version_mismatch(self):
        trained = clf.train(make_rows(40), "tokens", QUESTIONS)
        blob = clf.dump(trained)
        self.assertIsInstance(blob, bytes)
        loaded = clf.load(blob, sklearn.__version__)
        ans = tier_answers("2", random.Random(1))
        self.assertEqual(clf.predict(loaded, ans, {}).probs, clf.predict(trained, ans, {}).probs)
        self.assertEqual(loaded.edges, trained.edges)
        self.assertIsNone(clf.load(blob, "0.0.1"))
        self.assertIsNone(clf.load(b"not a pickle", sklearn.__version__))


if __name__ == "__main__":
    unittest.main()
