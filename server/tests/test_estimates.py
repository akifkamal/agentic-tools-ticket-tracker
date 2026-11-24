"""Estimate engine tests (pure functions, no DB)."""
import math
import unittest

from app import estimates as est
from app.config import parse_token_buckets

BOUNDS = parse_token_buckets("200K,1M,3M,10M")   # edges used: 100K, 200K, 1M, 3M, 10M, 20M


def gm(a, b):
    return math.sqrt(a * b)


def answers(agent_tier="3", human_tier="2", implement=None, review=None, tokens=None):
    return {
        "human_tier": {human_tier: 0.7, "1": 0.3} if human_tier != "1" else {"1": 1.0},
        "agent_tier": {agent_tier: 0.6, "5": 0.4} if agent_tier != "5" else {"5": 1.0},
        "implement_hours": implement or {"1-4h": 1.0},
        "review_hours": review or {"<1h": 1.0},
        "agent_tokens": tokens or {"200K-1M": 1.0},
    }


def run(ans=None, *, late=False, hp=None, hg=None, rate=3.0, rate_source="default", hourly=100.0,
        hourly_source="project setting", bounds=BOUNDS):
    return est.estimate(answers() if ans is None else ans, late=late, history_project=hp or {}, history_global=hg or {},
                        rate=rate, rate_source=rate_source, hourly=hourly, hourly_source=hourly_source,
                        bounds=bounds)


class HoursTest(unittest.TestCase):
    def test_expected_hours_hand_computed(self):
        self.assertAlmostEqual(est.expected_hours({"<1h": 0.2, "1-4h": 0.5, "4h-1d": 0.3}), 3.15)
        self.assertAlmostEqual(est.expected_hours({"1-3d": 0.5, ">3d": 0.5}), 24.0)
        self.assertAlmostEqual(est.expected_hours({">3d": 1.0}), 32.0)

    def test_expected_hours_ignores_unknown_and_empty(self):
        self.assertAlmostEqual(est.expected_hours({"<1h": 1.0, "bogus": 0.0}), 0.5)
        self.assertIsNone(est.expected_hours({}))
        self.assertIsNone(est.expected_hours(None))

    def test_midpoints_cover_every_hours_option(self):
        from app.questions import HOURS
        self.assertEqual(list(est.HOUR_MIDPOINTS), list(HOURS))


TIERS = est.options_for("agent_tier", BOUNDS)


class MostProbableTest(unittest.TestCase):
    def test_picks_max(self):
        self.assertEqual(est.most_probable({"1": 0.1, "3": 0.6, "2": 0.3}, TIERS), ("3", 0.6))

    def test_ties_are_deterministic(self):
        self.assertEqual(est.most_probable({"4": 0.5, "2": 0.5}, TIERS), ("2", 0.5))
        self.assertEqual(est.most_probable({"2": 0.5, "4": 0.5}, TIERS), ("2", 0.5))

    def test_ties_go_to_the_smallest_option_in_order_not_string_order(self):
        tokens = est.options_for("agent_tokens", BOUNDS)
        self.assertEqual(est.most_probable({"<200K": 0.5, "1M-3M": 0.5}, tokens), ("<200K", 0.5))
        self.assertEqual(est.most_probable({"1M-3M": 0.5, ">10M": 0.5}, tokens), ("1M-3M", 0.5))
        hours = est.options_for("implement_hours", BOUNDS)
        self.assertEqual(est.most_probable({"1-4h": 0.5, "<1h": 0.5}, hours), ("<1h", 0.5))
        self.assertEqual(est.most_probable({">3d": 0.5, "4h-1d": 0.5}, hours), ("4h-1d", 0.5))

    def test_empty(self):
        self.assertEqual(est.most_probable({}, TIERS), (None, None))
        self.assertEqual(est.most_probable(None, TIERS), (None, None))


class DeciderTokensTest(unittest.TestCase):
    def test_single_bucket(self):
        self.assertEqual(est.decider_tokens({"200K-1M": 1.0}, BOUNDS), (gm(200e3, 1e6), 200_000, 1_000_000))

    def test_open_ends(self):
        e, lo, hi = est.decider_tokens({">10M": 1.0}, BOUNDS)
        self.assertAlmostEqual(e, gm(10e6, 20e6))
        self.assertEqual((lo, hi), (10_000_000, 20_000_000))
        e, lo, hi = est.decider_tokens({"<200K": 1.0}, BOUNDS)
        self.assertAlmostEqual(e, gm(100e3, 200e3))
        self.assertEqual((lo, hi), (100_000, 200_000))

    def test_two_halves_need_both_buckets(self):
        e, lo, hi = est.decider_tokens({"<200K": 0.5, "200K-1M": 0.5}, BOUNDS)
        self.assertAlmostEqual(e, (gm(100e3, 200e3) + gm(200e3, 1e6)) / 2)
        self.assertEqual((lo, hi), (100_000, 1_000_000))

    def test_smallest_span_covering_80_percent(self):
        probs = {"<200K": 0.05, "200K-1M": 0.4, "1M-3M": 0.35, "3M-10M": 0.15, ">10M": 0.05}
        e, lo, hi = est.decider_tokens(probs, BOUNDS)
        self.assertAlmostEqual(e, 0.05 * gm(100e3, 200e3) + 0.4 * gm(200e3, 1e6) + 0.35 * gm(1e6, 3e6)
                               + 0.15 * gm(3e6, 10e6) + 0.05 * gm(10e6, 20e6))
        # three-bucket spans cover 0.8 (from <200K) and 0.9 (from 200K-1M); the larger mass wins
        self.assertEqual((lo, hi), (200_000, 10_000_000))

    def test_one_bucket_at_80_percent(self):
        self.assertEqual(est.decider_tokens({"1M-3M": 0.8, "3M-10M": 0.2}, BOUNDS)[1:], (1_000_000, 3_000_000))

    def test_custom_bounds(self):
        bounds = parse_token_buckets("50K,500K")
        self.assertEqual(est.decider_tokens({"50K-500K": 1.0}, bounds), (gm(50e3, 500e3), 50_000, 500_000))
        e, lo, hi = est.decider_tokens({">500K": 0.5, "<50K": 0.5}, bounds)
        self.assertAlmostEqual(e, (gm(25e3, 50e3) + gm(500e3, 1e6)) / 2)
        self.assertEqual((lo, hi), (25_000, 1_000_000))

    def test_empty(self):
        self.assertEqual(est.decider_tokens({}, BOUNDS), (None, None, None))


class BucketQuantileTest(unittest.TestCase):
    def test_prd_example(self):
        probs = {"<200K": 0.10, "200K-1M": 0.40, "1M-3M": 0.30, "3M-10M": 0.15, ">10M": 0.05}
        # cumulative 0.10, 0.50, 0.80: the 0.75 point is 5/6 of the way through 1M-3M, on a log scale
        self.assertAlmostEqual(est.decider_quantile(probs, BOUNDS, 0.75), 1e6 * 3 ** (5 / 6))
        self.assertAlmostEqual(est.decider_quantile(probs, BOUNDS, 0.75), 2_498_050, delta=1)

    def test_all_mass_in_one_bucket(self):
        self.assertAlmostEqual(est.decider_quantile({"1M-3M": 1.0}, BOUNDS, 0.75), 1e6 * 3 ** 0.75)
        self.assertAlmostEqual(est.decider_quantile({"1M-3M": 1.0}, BOUNDS, 0.5), gm(1e6, 3e6))  # = the midpoint
        self.assertAlmostEqual(est.decider_quantile({"1M-3M": 1.0}, BOUNDS, 0.0), 1e6)
        self.assertAlmostEqual(est.decider_quantile({"1M-3M": 1.0}, BOUNDS, 1.0), 3e6)

    def test_open_ended_buckets(self):
        self.assertAlmostEqual(est.decider_quantile({">10M": 1.0}, BOUNDS, 0.75), 10e6 * 2 ** 0.75)
        self.assertAlmostEqual(est.decider_quantile({"<200K": 0.5, ">10M": 0.5}, BOUNDS, 0.75), 10e6 * 2 ** 0.5)
        self.assertAlmostEqual(est.decider_quantile({"<200K": 1.0}, BOUNDS, 0.75), 100e3 * 2 ** 0.75)

    def test_normalized_over_known_options(self):
        self.assertAlmostEqual(est.decider_quantile({"1M-3M": 0.4, "bogus": 0.6}, BOUNDS, 0.75), 1e6 * 3 ** 0.75)
        self.assertIsNone(est.decider_quantile({}, BOUNDS, 0.75))
        self.assertIsNone(est.decider_quantile(None, BOUNDS, 0.75))

    def test_generic_weights_and_edges(self):
        self.assertAlmostEqual(est.bucket_quantile([1, 1], [10, 100, 1000], 0.25), 10 * 10 ** 0.5)
        self.assertAlmostEqual(est.bucket_quantile([0.5, 0, 0.5], [1, 2, 4, 8], 0.5), 2)   # ends exactly at an edge
        self.assertAlmostEqual(est.bucket_quantile([0, 1, 0], [1, 2, 4, 8], 0.9), 2 * 2 ** 0.9)
        self.assertIsNone(est.bucket_quantile([0, 0], [1, 2, 4], 0.5))


class HistoryTest(unittest.TestCase):
    def test_quartiles(self):
        self.assertEqual(est.history_tokens([50, 10, 40, 20, 30]), (30, 20, 40, 5))
        self.assertEqual(est.history_tokens([4, 1, 3, 2]), (2.5, 1.75, 3.25, 4))
        self.assertEqual(est.history_tokens([7]), (7, 7, 7, 1))
        self.assertEqual(est.history_tokens([]), (None, None, None, 0))


class RateTest(unittest.TestCase):
    def test_precedence(self):
        self.assertEqual(est.pick_rate(5, 4, 3, 2, 1), (5, "project setting"))
        self.assertEqual(est.pick_rate(None, 4, 3, 2, 1), (4, "global setting"))
        self.assertEqual(est.pick_rate(None, None, 3, 2, 1), (3, "observed (project)"))
        self.assertEqual(est.pick_rate(None, None, None, 2, 1), (2, "observed (all projects)"))
        self.assertEqual(est.pick_rate(None, None, None, None, 1), (1, "default"))

    def test_hourly(self):
        self.assertEqual(est.pick_hourly(80, 60), (80, "project setting"))
        self.assertEqual(est.pick_hourly(None, 60), (60, "global setting"))
        self.assertEqual(est.pick_hourly(None, None), (None, "not set"))


class EstimateTest(unittest.TestCase):
    def test_fields_and_costs(self):
        e = run(answers(implement={"1-4h": 0.5, "4h-1d": 0.5}, review={"<1h": 1.0}), rate=4.0, hourly=100.0)
        self.assertEqual((e.human_tier, e.human_tier_p), ("2", 0.7))
        self.assertEqual((e.agent_tier, e.agent_tier_p), ("3", 0.6))
        self.assertAlmostEqual(e.implement_hours, 4.25)
        self.assertAlmostEqual(e.review_hours, 0.5)
        self.assertAlmostEqual(e.tokens, gm(200e3, 1e6))
        self.assertEqual((e.tokens_low, e.tokens_high, e.tokens_source), (200_000, 1_000_000, "decider guess"))
        self.assertAlmostEqual(e.agent_cost, gm(200e3, 1e6) / 1e6 * 4.0)
        self.assertAlmostEqual(e.human_cost, 425.0)
        self.assertAlmostEqual(e.review_cost, 50.0)
        self.assertAlmostEqual(e.net_saving, 425.0 - e.agent_cost - 50.0)
        self.assertEqual((e.rate, e.rate_source, e.hourly, e.hourly_source), (4.0, "default", 100.0,
                                                                              "project setting"))
        self.assertFalse(e.late)
        self.assertAlmostEqual(e.tokens_suggested, 200e3 * 5 ** 0.75)
        self.assertEqual(e.suggested_pct, 75)

    def test_late_passthrough(self):
        self.assertTrue(run(late=True).late)

    def test_hourly_unset(self):
        e = run(hourly=None, hourly_source="not set")
        self.assertIsNone(e.human_cost)
        self.assertIsNone(e.review_cost)
        self.assertIsNone(e.net_saving)
        self.assertAlmostEqual(e.agent_cost, gm(200e3, 1e6) / 1e6 * 3.0)
        self.assertEqual(e.hourly_source, "not set")

    def test_project_history_threshold(self):
        e = run(hp={"3": [1, 2, 3, 4]})
        self.assertEqual(e.tokens_source, "decider guess")
        e = run(hp={"3": [100, 200, 300, 400, 500], "5": [1] * 9})
        self.assertEqual((e.tokens, e.tokens_low, e.tokens_high), (300, 200, 400))
        self.assertEqual(e.tokens_source, "history n=5 (project)")
        self.assertAlmostEqual(e.agent_cost, 300 / 1e6 * 3.0)
        self.assertEqual((e.tokens_suggested, e.suggested_pct), (400, 75))   # the history p75

    def test_global_history_threshold(self):
        e = run(hp={"3": [1, 2, 3, 4]}, hg={"3": [10, 20, 30, 40]})
        self.assertEqual(e.tokens_source, "decider guess")
        e = run(hp={"3": [1, 2, 3, 4]}, hg={"3": [10, 20, 30, 40, 50]})
        self.assertEqual((e.tokens, e.tokens_source), (30, "history n=5 (all projects)"))

    def test_history_uses_most_probable_agent_tier(self):
        e = run(answers(agent_tier="5"), hp={"3": [1, 2, 3, 4, 5]})
        self.assertEqual(e.tokens_source, "decider guess")

    def test_custom_bounds(self):
        e = run(answers(tokens={">500K": 1.0}), bounds=parse_token_buckets("50K,500K"))
        self.assertAlmostEqual(e.tokens, gm(500e3, 1e6))
        self.assertEqual((e.tokens_low, e.tokens_high), (500_000, 1_000_000))

    def test_missing_answers(self):
        e = run({}, hourly=100.0)
        self.assertIsNone(e.agent_tier)
        self.assertIsNone(e.implement_hours)
        self.assertIsNone(e.tokens)
        self.assertIsNone(e.tokens_suggested)
        self.assertIsNone(e.suggested_pct)
        self.assertIsNone(e.agent_cost)
        self.assertIsNone(e.human_cost)
        self.assertIsNone(e.net_saving)


class TokenBucketTest(unittest.TestCase):
    def test_bucket_of_actual_tokens(self):
        self.assertEqual(est.token_bucket(50_000, BOUNDS), "<200K")
        self.assertEqual(est.token_bucket(200_000, BOUNDS), "200K-1M")  # a boundary belongs to the bucket above
        self.assertEqual(est.token_bucket(999_999, BOUNDS), "200K-1M")
        self.assertEqual(est.token_bucket(2_000_000, BOUNDS), "1M-3M")
        self.assertEqual(est.token_bucket(10_000_000, BOUNDS), ">10M")


if __name__ == "__main__":
    unittest.main()
