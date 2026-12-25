"""Replaying a prefix may reuse past window statistics, never a signal or position."""

from contextvars import Context
import math
import unittest
from unittest.mock import patch

import indicators
import night_verifier as audit
from test_indicators import candles
from vision import DataError


class ReplayWindowTests(unittest.TestCase):
    def test_all_prefixes_run_with_one_calculation_per_distinct_window(self):
        bars = candles([120 + (i * 13) % 29 + i / 1024 for i in range(160)])
        expected = indicators.strategy(bars, "bollinger", 20)
        lengths = []

        def observe(rows, family, period):
            lengths.append(len(rows))
            return indicators.strategy(rows, family, period)

        with patch.object(audit, "TRAIN_END", 120), patch.object(audit, "strategy", observe), \
                patch.object(indicators.math, "fsum", wraps=math.fsum) as sums:
            actual = audit.causal_targets(bars, "bollinger", 20)
        self.assertEqual(actual, expected)
        self.assertEqual(lengths, [160, *range(120, 160)])
        # Two sums per window. Full history is evaluated separately from prefixes.
        self.assertEqual(sums.call_count, 2 * ((160 - 20) + (159 - 20)))

    def test_same_length_and_changed_prices_cannot_reuse_a_decision(self):
        base = candles([100] * 4 + [105, 105])
        above = candles([100] * 4 + [105, math.nextafter(105, math.inf)])
        changed = candles([100] * 5 + [105])
        with indicators.replay_windows():
            for rows, signal in ((base, 0), (above, 1), (changed, 1), (base, 0)):
                self.assertEqual(indicators.strategy(rows, "bollinger", 5)[-1], signal)
            with self.assertRaisesRegex(ValueError, "INVALID_PRICE"):
                indicators.strategy([*base[:-1], {"close": "nan"}], "bollinger", 5)

    def test_pairs_preserve_positions_across_all_cuts_and_periods(self):
        bars = candles([97.25 + (i % 7) + (18 if i % 23 == 0 else 0) for i in range(156)])
        for family in indicators.FAMILIES:
            if "bollinger" not in family:
                continue
            for n in (5, 23, 120):
                with self.subTest(family=family, period=n):
                    cuts = [bars[:i] for i in (0, n - 1, n, n + 1, 150, 156, 133)]
                    direct = [indicators.strategy(rows, family, n) for rows in cuts]
                    with indicators.replay_windows():
                        self.assertEqual([indicators.strategy(rows, family, n) for rows in cuts], direct)

    def test_cache_is_bounded_and_released_after_nested_checks(self):
        self.assertIsNone(indicators._band_cache.get())
        with indicators.replay_windows():
            outer = indicators._band_cache.get()
            indicators.strategy(candles(range(2, 1202)), "bollinger", 5)
            self.assertEqual(outer.cache_info().currsize, 1024)
            self.assertIsNone(Context().run(indicators._band_cache.get))
            with indicators.replay_windows():
                inner = indicators._band_cache.get()
                self.assertIsNot(outer, inner)
                self.assertEqual(inner.cache_info().currsize, 0)
                indicators.strategy(candles(range(2, 12)), "bollinger", 5)
                self.assertEqual(inner.cache_info().currsize, 5)
            self.assertEqual(inner.cache_info().currsize, 0)
            self.assertIs(indicators._band_cache.get(), outer)
        self.assertIsNone(indicators._band_cache.get())
        self.assertEqual(outer.cache_info().currsize, 0)

    def test_future_price_at_interior_cut_still_aborts_and_clears_windows(self):
        bars = candles(range(100, 160))
        seen = []

        def future(rows, family, period):
            result = indicators.strategy(rows, family, period)
            if len(rows) == len(bars):
                self.assertIsNone(indicators._band_cache.get())
                result[35] = 1 - result[35]
            else:
                seen.append(indicators._band_cache.get())
            return result

        with patch.object(audit, "TRAIN_END", 30), patch.object(audit, "strategy", future):
            with self.assertRaisesRegex(DataError, "AUDIT_SIGNAL_LEAK"):
                audit.causal_targets(bars, "sma-and-bollinger", 5)
        self.assertEqual(len(seen), 7)
        self.assertEqual(seen[-1].cache_info().currsize, 0)
        self.assertIsNone(indicators._band_cache.get())
        self.assertEqual(audit.causal_targets(bars, "bollinger", 5),
                         indicators.strategy(bars, "bollinger", 5))


if __name__ == "__main__":
    unittest.main()
