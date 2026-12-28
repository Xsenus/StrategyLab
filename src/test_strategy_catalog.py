"""Hand-calculated signals, precision and causal prefixes of the language catalog."""

from itertools import combinations
import unittest

import indicators
from strategy_catalog import COMBOS, FAMILIES, LABELS, RULES, SINGLE, strategy


def bars(prices):
    return [
        dict(close=str(p), high=str(p + 1), low=str(p - 1), volume=str(i % 9))
        for i, p in enumerate(prices)
    ]


def ranges(prices):
    return [dict(close=str(p), high="110", low="100") for p in prices]


class LanguageCatalog(unittest.TestCase):
    def test_catalog_is_closed(self):
        self.assertEqual((len(SINGLE), len(COMBOS), len(set(FAMILIES))), (12, 66, 78))
        self.assertEqual(FAMILIES, SINGLE + COMBOS)
        self.assertEqual(set(SINGLE), set(RULES))
        self.assertEqual(set(SINGLE), set(LABELS))
        for name in SINGLE:
            self.assertRegex(name, "^[a-z]{1,12}$")
            self.assertTrue(LABELS[name].strip() and RULES[name].strip())
        self.assertEqual(
            COMBOS, tuple(f"{a}-and-{b}" for a, b in combinations(SINGLE, 2))
        )
        for name in (
            "ema-and-rsi",
            "ema-and-ema",
            "ema OR volume",
            "ema ",
            "abc",
            [],
            None,
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "INVALID_FAMILY"),
            ):
                strategy([], name, 20)
        for n in (4, 121, True, 20.0, "20"):
            with (
                self.subTest(n=n),
                self.assertRaisesRegex(ValueError, "INVALID_PERIOD"),
            ):
                strategy([], "ema", n)

    def test_old_outputs_and_pair_order(self):
        sample = bars([100, 92, 104, 96, 102, 96, 118, 95, 96, 93, 97] * 3)
        for rule in indicators.FAMILIES:
            with self.subTest(rule=rule):
                self.assertEqual(
                    strategy(sample, rule, 5), indicators.strategy(sample, rule, 5)
                )
        singles = {k: strategy(sample, k, 5) for k in SINGLE}
        for rule in COMBOS:
            a, b = rule.split("-and-")
            with self.subTest(rule=rule):
                self.assertEqual(
                    strategy(sample, rule, 5),
                    [min(x, y) for x, y in zip(singles[a], singles[b], strict=True)],
                )

    def test_no_future_prices_or_volumes_and_warmup(self):
        prefix = bars([100 + i % 11 + i // 8 for i in range(131)])
        suffix = bars([500, 10, 700, 5, 1000])
        suffix[1]["volume"] = "9999999999999999"
        for rule in FAMILIES:
            self.assertEqual(strategy([], rule, 120), [])
            for n in (5, 120):
                with self.subTest(rule=rule, n=n):
                    before = strategy(prefix, rule, n)
                    long = strategy(prefix + suffix, rule, n)
                    self.assertEqual(len(long), len(prefix) + len(suffix))
                    self.assertEqual(before, long[: len(prefix)])
                    self.assertEqual(before[: n - 1], [0] * (n - 1))
                    self.assertTrue(all(type(x) is int and x in (0, 1) for x in long))

    def test_reversion_excludes_today_and_uses_strict_lower_band(self):
        # Previous mean 99, population sigma 2. The lower boundary is exactly 95.
        p = [95, 100, 100, 100, 100]
        self.assertEqual(strategy(bars(p + [95]), "reversion", 5), [0] * 6)
        self.assertEqual(
            strategy(bars(p + [94, 98, 105]), "reversion", 5), [0] * 5 + [1, 1, 0]
        )
        # Prior five prices now have mean 98.8. Touching it closes the position.
        self.assertEqual(strategy(bars(p + [94, 98.8]), "reversion", 5)[-2:], [1, 0])
        self.assertEqual(strategy(bars([100] * 7), "reversion", 5), [0] * 7)

    def test_stochastic_recovery_and_upper_bound(self):
        sample = ranges([105] * 4 + [102, 102, 103, 101, 108, 100, 109])
        # %K after warmup: 20, 20, 30, 10, 80, 0, 90.
        self.assertEqual(strategy(sample, "stochastic", 5), [0] * 6 + [1, 1, 0, 0, 0])
        flat = [dict(close=104, high=104, low=104)] * 5
        self.assertEqual(
            strategy(sample[:7] + flat, "stochastic", 5)[-5:], [1] * 4 + [0]
        )
        self.assertEqual(strategy(flat + ranges([105]), "stochastic", 5), [0] * 6)

    def test_ema_initial_sma_and_recursive_equality(self):
        # Ready EMA values: 100, 100, 101, 101.
        self.assertEqual(
            strategy(bars([99, 100, 100, 100, 101, 100, 103, 101]), "ema", 5),
            [0] * 4 + [1, 0, 1, 0],
        )
        sample = [dict(close="9999999999999999.000000000000")] * 5
        sample.append(dict(close="9999999999999999.000000000001"))
        self.assertEqual(strategy(sample, "ema", 5), [0] * 5 + [1])

    def test_volume_requires_price_and_strict_volume_growth(self):
        sample = bars([100] * 5 + [101, 102, 102, 100, 101])
        for row, value in zip(sample, [10] * 6 + [11, 100, 100, 0], strict=True):
            row["volume"] = str(value)
        self.assertEqual(strategy(sample, "volume", 5), [0] * 6 + [1, 0, 0, 0])
        sample[5]["volume"] = "10.000000000001"
        self.assertEqual(strategy(sample, "volume", 5)[5], 1)

    def test_obv_leaves_flat_days_unsigned_and_drops_old_flows(self):
        sample = bars([100, 101, 100, 100, 101, 100, 100, 100, 102])
        for row, value in zip(sample, [1, 5, 2, 1000, 1, 4, 3, 3, 4], strict=True):
            row["volume"] = str(value)
        # First balance is +5 -2 +0 +1 -4 = 0. Then -5, -3, +1.
        self.assertEqual(strategy(sample, "obv", 5), [0] * 8 + [1])
        sample[1]["volume"] = "5.000000000001"
        self.assertEqual(strategy(sample, "obv", 5)[5:7], [1, 0])

    def test_reject_malformed_bars_before_warmup(self):
        for invalid in (None, "abc", [None], {}):
            with (
                self.subTest(bars=invalid),
                self.assertRaisesRegex(ValueError, "INVALID_BARS"),
            ):
                strategy(invalid, "ema", 5)
        for rule, row in (
            ("ema", {}),
            ("ema", dict(close=True)),
            ("ema", dict(close="NaN")),
            ("ema", dict(close="1e3")),
            ("ema", dict(close="1.0000000000001")),
            ("ema", dict(close=0)),
            ("stochastic", dict(close=10, low=11, high=15)),
            ("atr-and-obv", dict(close=10, volume=1)),
            ("volume", dict(close=12, volume=-1)),
            ("obv", dict(close=10, volume="inf")),
            ("rsi-and-obv", dict(close=10)),
        ):
            with self.subTest(rule=rule, row=row), self.assertRaises(ValueError):
                strategy([row], rule, 5)
