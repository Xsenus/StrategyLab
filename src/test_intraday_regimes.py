"""No market data, filesystem or network. All changes are synthetic."""

import unittest

from intraday_regimes import LABELS, WARMUP, detect


def bars(prices):
    return [dict(close=str(p), tradable="true") for p in prices]


def path(moves):
    prices = [100_000]
    for move in moves:
        prices.append(prices[-1] + move)
    return bars(prices)


class RegimeTests(unittest.TestCase):
    def test_first_usable_close_and_direction(self):
        self.assertEqual(detect([]), [])
        self.assertEqual(set(LABELS), {"up", "down", "volatile", "range", "unknown"})
        self.assertEqual(WARMUP, 48)
        for step, label in [(10, "up"), (-10, "down"), (0, "range")]:
            with self.subTest(step=step):
                actual = detect(path([step] * (WARMUP + 9)))
                self.assertEqual(actual, ["unknown"] * WARMUP + [label] * 10)

    def test_sideways_and_isolated_tiny_move(self):
        self.assertEqual(detect(path([10, -10] * 50))[WARMUP:], ["range"] * 53)
        self.assertEqual(detect(path([0] * 48 + [1] + [0] * 10))[-11:], ["range"] * 11)

    def test_direction_hysteresis_and_reversal(self):
        # Six down moves in the last 20 leave 40% efficiency. An existing
        # uptrend persists, but 40% cannot trigger a fresh opposite trend.
        actual = detect(path([10] * 48 + [-10] * 15))
        self.assertEqual(actual[WARMUP:], ["up"] * 8 + ["range"] * 7 + ["down"])

    def test_volatility_shock_overrides_direction_then_expires(self):
        for sign in (1, -1):
            moves = [10 * sign] * 48 + [100 * sign] + [10 * sign] * 8
            result = detect(path(moves))[WARMUP:]
            trend = "up" if sign > 0 else "down"
            self.assertEqual(result, [trend] + ["volatile"] * 8 + [trend])

    def test_disjoint_volatility_windows_and_hysteresis(self):
        # The eighth move gives a ratio just over 2. As the first three
        # shocks enter the 40-bar baseline, it dips below 2 and then 1.5.
        samples = [10, -10] * 24 + [25, -25, 25] + [-17, 17] * 4
        self.assertEqual(
            detect(path(samples))[WARMUP:], ["range"] * 8 + ["volatile"] * 3 + ["range"]
        )

    def test_blocked_bars_reset_warmup_and_prior_state(self):
        left = path([10] * 65)
        gap = [dict(close="100000", tradable="false")] * 3
        right = path([-10] * 64)
        combined = detect(left + gap + right)
        self.assertEqual(combined, detect(left) + ["unknown"] * 3 + detect(right))
        i = len(left) + len(gap)
        self.assertEqual(combined[i : i + WARMUP], ["unknown"] * WARMUP)
        self.assertEqual(combined[i + WARMUP], "down")

    def test_every_prefix_stable_even_with_late_spikes_and_holes(self):
        data = path([10] * 51 + [-10] * 25 + [100] + [0] * 8 + [-10, 10] * 42)
        data[90]["tradable"] = "false"
        original = [row.copy() for row in data]
        all_labels = detect(data)
        for stop in range(len(data) + 1):
            self.assertEqual(detect(data[:stop]), all_labels[:stop])
        self.assertEqual(data, original)
        self.assertEqual(set(all_labels), set(LABELS))

    def test_multiplying_all_prices_preserves_regimes(self):
        data = path([10] * 48 + [100] + [-10] * 25)
        scaled = bars("0." + row["close"].zfill(12) for row in data)
        self.assertEqual(detect(scaled), detect(data))

    def test_invalid_series_and_missing_or_bad_fields(self):
        for data in (None, "bars", {}, 10):
            with self.assertRaisesRegex(ValueError, "REGIME_SERIES"):
                detect(data)
        for item in (None, [], {}, {"close": "1"}, {"close": "1", "tradable": True}):
            with self.assertRaisesRegex(ValueError, "REGIME_BAR"):
                detect([item])
        for value in (
            "",
            "0",
            "0.000",
            "-0.1",
            "1e1",
            " 2",
            "NaN",
            "Inf",
            "0.1234567890123",
            12,
            True,
            None,
        ):
            for flag in ("false", "true"):
                with (
                    self.subTest(value=value, flag=flag),
                    self.assertRaisesRegex(ValueError, "REGIME_PRICE"),
                ):
                    detect([dict(close=value, tradable=flag)])
        with self.assertRaisesRegex(ValueError, "REGIME_PRICE"):
            detect([dict(tradable="false")])
