"""Synthetic fixtures for the two offline models. No price files or network."""

import copy
import json
import unittest

import numpy as np

from agents_lab import MONTHS_2020, critique, propose


def idea(symbol, family, period):
    return dict(
        id=f"{symbol}-{family}-{period}",
        symbol=symbol + "/USDT",
        family=family,
        period=period,
    )


def sample(row, value=1):
    return dict(
        row, edge=value, stress=value, late=value, dd=20, holdDD=30, cycles=15, net=4
    )


def two_regimes(quiet=4, volatile=6, noise=0.1):
    days = []
    for month, n in enumerate(MONTHS_2020):
        mean = quiet if month < 6 else volatile
        sigma = noise if month < 6 else noise * 10
        days += [mean - sigma] * (n // 2) + [mean] * (n % 2) + [mean + sigma] * (n // 2)
    return days


class ProposalTests(unittest.TestCase):
    def setUp(self):
        families = ("sma", "momentum", "atr-and-breakout", "rsi")
        self.pool = [
            idea(s, f, n)
            for n in (5, 25, 60, 120)
            for f in families
            for s in ("BTC", "ETH")
        ]
        self.training = [
            sample(idea(s, f, 20), 5 if s == "BTC" else -5)
            for s in ("BTC", "ETH")
            for f in families
        ]

    def test_equal_blind_control_budget_diversity_and_determinism(self):
        before = copy.deepcopy((self.pool, self.training))
        rows = propose(self.pool, self.training, 20, 3)
        self.assertEqual(before, (self.pool, self.training))
        self.assertEqual(rows, propose(self.pool[::-1], self.training[::-1], 20, 3))
        self.assertEqual(len({r["id"] for r in rows}), 6)
        self.assertEqual(
            [r["arm"] for r in rows], ["researcher"] * 3 + ["baseline"] * 3
        )
        source = {r["id"]: r for r in self.pool}
        for group in (rows[:3], rows[3:]):
            self.assertEqual(len({source[r["id"]]["symbol"] for r in group}), 2)
            self.assertEqual(len({source[r["id"]]["family"] for r in group}), 3)
        self.assertTrue(all(r["prediction"] is None for r in rows[3:]))
        self.assertTrue(all(r["rationale"] for r in rows))
        self.assertNotEqual(rows[3:], propose(self.pool, self.training, 21, 3)[3:])
        self.assertEqual(json.loads(json.dumps(rows, allow_nan=False)), rows)

    def test_learns_from_results_and_keeps_baseline_blind(self):
        a = propose(self.pool, self.training, 13, 3)
        reversed_fit = [sample(r, -r["edge"]) for r in self.training]
        b = propose(self.pool, reversed_fit, 13, 3)
        self.assertEqual(a[3:], b[3:])
        self.assertTrue(a[0]["id"].startswith("BTC-"))
        self.assertTrue(b[0]["id"].startswith("ETH-"))
        self.assertGreater(a[0]["prediction"], 0)
        self.assertGreater(b[0]["prediction"], 0)

    def test_intercept_and_minimum_of_cost_delay_and_base(self):
        for ceiling in (0, -3.5):
            singular = [dict(r, edge=6, stress=2, late=ceiling) for r in self.training]
            rows = propose(self.pool, singular, 234, 3)
            self.assertEqual([r["prediction"] for r in rows[:3]], [ceiling] * 3)

    def test_reject_malformed_ideas_and_future_outcomes(self):
        for patch in (
            dict(id="../file"),
            dict(family="rsi-and-rsi"),
            dict(family="eval()"),
            dict(symbol="ETH/USD"),
            dict(family="sma-and-rsi-and-atr"),
            dict(period=True),
            dict(period=121),
            dict(period=4),
            dict(edge=7.5),
        ):
            rows = [dict(self.pool[0], **patch)] + self.pool[1:]
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                propose(rows, self.training, 95, 3)

    def test_reject_id_duplicates_reversed_combos_and_training_overlap(self):
        for r in (
            dict(self.pool[0], period=19),
            idea("BTC", "breakout-and-atr", 5),
            dict(idea("BTC", "rsi", 20), id="other"),
        ):
            with self.assertRaisesRegex(ValueError, "DUPLICATE_IDEA"):
                propose(self.pool + [r], self.training, 88, 3)

    def test_limits_and_malformed_training(self):
        for n in (0, False, 17):
            with self.assertRaisesRegex(ValueError, "INVALID_BUDGET"):
                propose(self.pool, self.training, 11, n)
        with self.assertRaisesRegex(ValueError, "INVALID_SEED"):
            propose(self.pool, self.training, -1, 3)
        with self.assertRaisesRegex(ValueError, "INSUFFICIENT_TRAINING"):
            propose(self.pool, self.training[:2], 11, 3)
        self.training[0]["late"] = float("nan")
        with self.assertRaisesRegex(ValueError, "INVALID_METRICS"):
            propose(self.pool, self.training, 11, 3)


class CriticTests(unittest.TestCase):
    def setUp(self):
        self.daily = two_regimes()
        self.row = sample(idea("BTC", "sma-and-atr", 10), float(np.mean(self.daily)))

    def test_reproduces_two_means_and_block_resampling(self):
        a = critique(self.row, self.daily, 10)
        self.assertEqual(a["verdict"], "INVESTIGATE")
        self.assertTrue(a["reasons"])
        self.assertAlmostEqual(a["quietBps"], 4)
        self.assertAlmostEqual(a["volatileBps"], 6)
        starts = np.random.default_rng(10).integers(366, size=(999, 27))
        indices = (starts[:, :, None] + np.arange(14)).reshape(999, -1)[:, :366] % 366
        direct = np.array(self.daily)[indices].mean(axis=1)
        self.assertAlmostEqual(a["lowerBps"], float(np.sort(direct)[49]))
        self.assertEqual(
            a, critique(dict(self.row, prediction=-999, arm="baseline"), self.daily, 10)
        )
        self.assertEqual(json.loads(json.dumps(a, allow_nan=False)), a)

    def test_concentration_or_stress_failure(self):
        for patch in (dict(net=0), dict(dd=31), dict(stress=0), dict(late=-1)):
            with self.subTest(patch=patch):
                a = critique(dict(self.row, **patch), self.daily, 12)
                self.assertEqual(a["verdict"], "REJECT")
                self.assertTrue(a["reasons"])
        fragile = two_regimes(quiet=8, volatile=-1)
        row = dict(self.row, edge=float(np.mean(fragile)))
        self.assertGreater(row["edge"], 0)
        result = critique(row, fragile, 3)
        self.assertEqual(result["verdict"], "REJECT")
        self.assertAlmostEqual(result["volatileBps"], -1)

    def test_never_promote_sparse_flat_or_noisy_results(self):
        for data, cycles in (
            (self.daily, 9),
            (self.daily[:-1], 15),
            ([1.0] * 366, 20),
            (two_regimes(1, 1, 100), 20),
        ):
            row = dict(self.row, cycles=cycles, edge=float(np.mean(data)))
            result = critique(row, data, 77)
            self.assertEqual(result["verdict"], "INSUFFICIENT")
            self.assertTrue(result["reasons"])
        null = critique(dict(self.row, edge=0), [0.0] * 366, 55)
        self.assertEqual(null["verdict"], "REJECT")
        self.assertIsNone(null["quietBps"])
        self.assertEqual(null["lowerBps"], 0)

    def test_invalid_daily_and_tampered_summary(self):
        for data in (
            self.daily + [1],
            [[1.0] * 366],
            [float("inf")] * 366,
            [float("nan")] * 366,
        ):
            with self.assertRaisesRegex(ValueError, "INVALID_DAILY"):
                critique(self.row, data, 10)
        with self.assertRaisesRegex(ValueError, "EDGE_MISMATCH"):
            critique(dict(self.row, edge=self.row["edge"] + 0.01), self.daily, 10)


if __name__ == "__main__":
    unittest.main()
