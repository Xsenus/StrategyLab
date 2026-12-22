"""Hand calculations and chronology checks for the development rule catalog."""

import unittest

from indicators import COMBOS, FAMILIES, SINGLE, _atr, _macd, _rsi, strategy
from lab import signals


def candles(prices):
    return [
        dict(open=str(p), high=str(p + 1), low=str(p - 1), close=str(p), volume="1")
        for p in prices
    ]


class IndicatorTests(unittest.TestCase):
    def test_catalog_exactly_one_order_for_each_pair(self):
        self.assertEqual(len(SINGLE), 7)
        self.assertEqual(len(COMBOS), 21)
        self.assertEqual(len(set(FAMILIES)), 28)
        for rule in COMBOS:
            a, b = rule.split("-and-")
            self.assertLess(SINGLE.index(a), SINGLE.index(b))

    def test_legacy_signals_unchanged(self):
        p = [90, 98, 95, 95, 100, 104, 96, 105]
        for rule in ("sma", "momentum"):
            self.assertEqual(strategy(candles(p), rule, 5), signals(p, rule, 5))

    def test_rsi_wilder_and_strict_threshold(self):
        p = [100, 111, 102, 102, 102, 102, 103, 101]
        # Initial average gain 11/5 and loss 9/5 give exactly 55.
        # Next bar: (11/5 * 4 + 1) / 5 = 1.96, loss = 1.44.
        scores = _rsi(p, 5)
        self.assertAlmostEqual(scores[0], 55)
        self.assertAlmostEqual(scores[1], 100 * 1.96 / 3.4)
        self.assertAlmostEqual(scores[2], 100 * 1.568 / 3.12)
        self.assertEqual(strategy(candles(p), "rsi", 5), [0] * 6 + [1, 0])
        self.assertEqual(_rsi([5] * 6, 5), [50])
        self.assertEqual(_rsi(list(range(1, 7)), 5), [100])
        self.assertEqual(_rsi(list(range(6, 0, -1)), 5), [0])

    def test_macd_two_five_nine(self):
        p = [100] * 12 + [106, 100]
        # At t=12 the fast and slow averages are 104 and 102. Eight
        # preceding MACD points are zero so the signal is 2/9.
        h = _macd(p, 5)
        self.assertAlmostEqual(h[0], 16 / 9)
        self.assertAlmostEqual(h[1], -8 / 45)
        self.assertEqual(strategy(candles(p), "macd", 5), [0] * 12 + [1, 0])
        self.assertEqual(
            strategy(candles([100] * 33 + [127]), "macd", 26), [0] * 33 + [1]
        )

    def test_bollinger_uses_previous_window_and_middle_band_exit(self):
        p = [98, 100, 100, 100, 102, 103, 102, 101.4]
        # Prior mean 100, upper band 100+2*sqrt(8/5). Final mean 101.4.
        self.assertEqual(strategy(candles(p), "bollinger", 5), [0] * 5 + [1, 1, 0])
        # Mean 101 and population sigma 2, so touching 105 is insufficient.
        p = [100] * 4 + [105, 105, 106]
        self.assertEqual(strategy(candles(p[:6]), "bollinger", 5), [0] * 6)
        self.assertEqual(
            strategy(candles([100] * 4 + [105, 105.1]), "bollinger", 5)[5], 1
        )

    def test_atr_uses_gaps_and_prior_day_threshold(self):
        p = [100] * 5 + [102, 105, 103, 100]
        tr = _atr(p, [c + 1 for c in p], [c - 1 for c in p], 5)
        for sample, expected in zip(tr, (2, 2.2, 2.56, 2.648, 2.9184), strict=True):
            self.assertAlmostEqual(sample, expected)
        self.assertEqual(strategy(candles(p), "atr", 5), [0] * 6 + [1, 1, 0])
        bars = candles(p)
        bars[6]["high"] = "200"
        self.assertEqual(strategy(bars, "atr", 5), [0] * 6 + [1, 1, 1])

    def test_breakout_uses_high_and_excludes_decision_candle(self):
        p = [100] * 5 + [101, 103, 102, 101.5]
        # 101 only touches the high. After the break, the midpoint is 101.5.
        self.assertEqual(strategy(candles(p), "breakout", 5), [0] * 6 + [1, 1, 0])

    def test_shared_warmup_covers_largest_window(self):
        bars = candles([100] * 127 + [110])
        for rule in FAMILIES:
            with self.subTest(rule=rule):
                self.assertEqual(strategy([], rule, 120), [])
                self.assertEqual(strategy(bars, rule, 120), [0] * 127 + [1])

    def test_and_on_each_close(self):
        bars = candles([100, 101, 100, 101, 100, 113, 112, 110, 101, 104, 112, 110] * 3)
        single = {k: strategy(bars, k, 5) for k in SINGLE}
        for rule in COMBOS:
            a, b = rule.split("-and-")
            expected = [min(i, j) for i, j in zip(single[a], single[b], strict=True)]
            self.assertEqual(strategy(bars, rule, 5), expected)

    def test_future_cannot_change_history(self):
        prefix = candles([100 + i % 7 + i // 9 for i in range(152)])
        future = candles([1200, 10, 900, 5, 700, 2])
        for rule in FAMILIES:
            for n in (5, 26, 120):
                with self.subTest(rule=rule, period=n):
                    past = strategy(prefix, rule, n)
                    later = strategy(prefix + future, rule, n)
                    self.assertEqual(past, later[: len(prefix)])
                    self.assertTrue(all(type(v) is int and v in (0, 1) for v in later))

    def test_reject_unsupported_or_corrupt_inputs(self):
        bars = candles([100] * 16)
        for period in (4, 121, True, 5.0, "5"):
            with self.assertRaisesRegex(ValueError, "INVALID_PERIOD"):
                strategy(bars, "sma", period)
        for rule in ("rsi-and-sma", "atr-and-atr", "sma or atr", "sma-and-close", None):
            with self.assertRaisesRegex(ValueError, "INVALID_FAMILY"):
                strategy(bars, rule, 5)
        for key, value in (
            ("close", "nan"),
            ("low", "0"),
            ("high", "inf"),
            ("low", "102"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                strategy(bars + [{**bars[-1], key: value}], "atr-and-breakout", 5)


if __name__ == "__main__":
    unittest.main()
