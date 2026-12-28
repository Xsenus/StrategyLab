"""Offline diagnostics on synthetic returns; no API, credentials or market data."""

import json
from math import prod
from statistics import mean, stdev
import unittest
from unittest.mock import patch

import numpy as np

import pm_stats as stats


class BlockTests(unittest.TestCase):
    def test_blocks_wrap_and_truncate_at_horizon(self):
        rng = np.random.Generator(np.random.PCG64(17))
        draws = stats._indices(rng, 500, days=11, block=4)
        self.assertEqual(draws.shape, (500, 11))
        for start in (0, 4, 8):
            run = draws[:, start : start + 4]
            self.assertTrue((np.diff(run, axis=1) % 11 == 1).all())
            self.assertEqual(set(run[:, 0]), set(range(11)))

    def test_identical_rules_keep_ties_and_paired_benchmark_has_no_evidence(self):
        rule = [0, 0.01, -0.01, 0.01] * 5
        result = stats.assess([rule, rule], rule, 154, samples=250, block=3)
        a, b = result["rows"]
        self.assertEqual(a, b)
        self.assertTrue(a["cashValid"])
        self.assertEqual(a["pCash"], a["pCashAdj"])
        self.assertFalse(a["excessValid"])
        self.assertEqual((a["pExcess"], a["pExcessAdj"]), (1, 1))
        offset = [r + 0.001 for r in rule]
        result = stats.assess([offset], rule, 154, samples=250, block=3)
        self.assertFalse(result["rows"][0]["excessValid"])

    def test_hand_calculation_with_same_draws_for_all_trials_and_benchmark(self):
        daily = [[0.04, -0.05, -0.21, 0.3], [-0.005, 0.02, -0.008, 0.001]]
        basket = [0.021, -0.013, 0.007, 0.01]
        draws = [[0, 1, 2, 3], [3, 0, 3, 0], [1, 2, 0, 1], [0, 1, 0, 1], [3, 0, 2, 3]]
        with patch.object(stats, "_indices", return_value=np.array(draws)) as generate:
            rows = stats.assess(daily, basket, 8, samples=len(draws), block=2)["rows"]
        generate.assert_called_once()
        for i, data in enumerate(daily):
            final = [100 * (prod(1 + data[j] for j in draw) - 1) for draw in draws]
            self.assertAlmostEqual(rows[i]["medianPct"], sorted(final)[2])
            self.assertAlmostEqual(
                rows[i]["p05Pct"], 0.8 * min(final) + 0.2 * sorted(final)[1]
            )
            self.assertAlmostEqual(
                rows[i]["p95Pct"], 0.8 * max(final) + 0.2 * sorted(final)[-2]
            )
            self.assertEqual(
                rows[i]["lossProb"], sum(r < 0 for r in final) / len(draws)
            )
        self.assertEqual(rows[0]["drawdownProb"], 3 / 5)
        self.assertEqual(rows[1]["drawdownProb"], 0)
        for key, control in (("pCash", [0] * 4), ("pExcess", basket)):
            observed, centered = [], []
            for data in daily:
                diff = [a - b for a, b in zip(data, control)]
                simulations = [mean(diff[j] for j in draw) for draw in draws]
                spread = stdev(simulations)
                observed.append(mean(diff) / spread)
                centered.append([(r - mean(diff)) / spread for r in simulations])
            maximum = [max(column) for column in zip(*centered)]
            for i, value in enumerate(observed):
                for field, null in ((key, centered[i]), (key + "Adj", maximum)):
                    count = sum(v >= value - 1e-10 for v in null)
                    self.assertEqual(rows[i][field], (1 + count) / (len(draws) + 1))

    def test_peak_includes_initial_deposit_and_total_loss_is_absorbing(self):
        values = [[-0.2] * 14, [-1.0] * 14, [0.0] * 14, [0.1] * 14]
        rows = stats.assess(values, [0] * 14, 7, samples=50)["rows"]
        self.assertEqual([r["lossProb"] for r in rows], [1, 1, 0, 0])
        self.assertEqual([r["drawdownProb"] for r in rows], [1, 1, 0, 0])
        self.assertEqual(rows[1]["p95Pct"], -100.0)
        self.assertAlmostEqual(rows[3]["p05Pct"], 100 * (1.1**14 - 1))
        for row in rows:
            self.assertFalse(row["cashValid"])
            self.assertFalse(row["excessValid"])
            self.assertEqual(row["pCashAdj"], 1)
            self.assertEqual(row["pExcessAdj"], 1)

    def test_duplicate_block_sums_fail_closed_even_with_daily_variance(self):
        result = stats.assess([[0.02, -0.01] * 10], [0] * 20, 1, samples=200, block=2)
        self.assertFalse(result["rows"][0]["cashValid"])

    def test_one_correction_across_all_48_is_repeatable_and_order_independent(self):
        rng = np.random.Generator(np.random.PCG64(8))
        strategies = rng.normal(0.001, 0.011, (48, 90))
        basket = rng.normal(0, 0.012, 90)
        report = stats.assess(strategies, basket, 41, samples=500)
        repeat = stats.assess(strategies.tolist(), basket.tolist(), 41, samples=500)
        self.assertEqual(report, repeat)
        self.assertEqual(report, json.loads(json.dumps(report, allow_nan=False)))
        reversed_rows = stats.assess(strategies[::-1], basket, 41, samples=500)["rows"]
        self.assertEqual(report["rows"], reversed_rows[::-1])
        self.assertEqual((report["trials"], report["days"]), (48, 90))
        for key in ("pCash", "pExcess"):
            self.assertTrue(any(r[key + "Adj"] > r[key] for r in report["rows"]))
            for r in report["rows"]:
                self.assertTrue(0 < r[key] <= r[key + "Adj"] <= 1)
                self.assertTrue(r["p05Pct"] <= r["medianPct"] <= r["p95Pct"])

    def test_invalid_shape_config_bounds_and_overflow(self):
        base = [0.01] * 16
        for kwargs in (
            {"block": 0},
            {"block": 9},
            {"samples": 1},
            {"samples": True},
            {"seed": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                stats.assess([base], base, **{"seed": 6, **kwargs})
        for net in ([], [base, base[:-1]], [base[:-1]], base, [[base]]):
            with self.subTest(net=net), self.assertRaises(ValueError):
                stats.assess(net, base, seed=8)
        for bad in (float("nan"), float("inf"), -1.01, "1", None, True, 1e300):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                stats.assess([[bad] * 16], base, seed=8)
        with self.assertRaises(ValueError):
            stats.assess([base], [float("nan")] * 16, seed=8)
        with self.assertRaisesRegex(ValueError, "PM_STATS_BUDGET"):
            stats.assess([base] * 48, base, seed=8, samples=100_000)
