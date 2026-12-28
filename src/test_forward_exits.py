"""Synthetic tests for stop, target, trailing and time settlement."""

import unittest

import numpy as np

from forward_exits import simulate


def flat(n=12):
    return dict(
        time=np.arange(n) * 3600,
        volume=np.ones(n),
        **{k: np.full(n, 100.0) for k in ("open", "high", "low", "close")},
    )


def put(bars, i, o, h, low, c):
    for k, x in zip(("open", "high", "low", "close"), (o, h, low, c)):
        bars[k][i] = x


def one(bars, side=1, stop=2, take=3, trail=0, hold=12, cost=0):
    row = simulate(bars, [0], [2.0], side, stop, take, trail, hold, cost)
    return {k: v.item() for k, v in row.items()}


class Exits(unittest.TestCase):
    def test_zero_volume_blocks_entry_and_never_sets_trailing_extrema(self):
        bars = flat()
        bars["volume"][0] = 0
        with self.assertRaisesRegex(ValueError, "FORWARD_ENTRY"):
            one(bars)
        bars["volume"][0] = 1
        bars["volume"][1] = 0
        put(bars, 1, 70, 400, 1, 150)
        for side in (1, -1):
            result = one(bars, side, trail=1.5)
            self.assertEqual(result["reason"], "time")
            self.assertEqual(result["exit"], 100)
            self.assertEqual(result["adverse"], 0)
        del bars["volume"]
        self.assertEqual(one(bars)["reason"], "stop")

    def test_missing_time_exit_waits_for_next_open_and_includes_gap_costs(self):
        bars = flat()
        bars["volume"][7:9] = 0
        put(bars, 9, 90, 120, 75, 102)
        for hold in (8, 9):
            result = one(bars, hold=hold, cost=2)
            self.assertEqual((result["bars"], result["reason"]), (10, "time"))
            self.assertEqual(result["exit"], 90)
            fees = 0.25 * 2 * (0.0015 * 1.9 + 0.0006)
            self.assertAlmostEqual(result["costs"], fees)
            self.assertAlmostEqual(result["net"], -0.025 - fees)
            self.assertAlmostEqual(result["adverse"], 0.025 + fees)

    def test_exit_cannot_cross_slot_and_later_outage_ignores_closed_positions(self):
        bars = flat(24)
        bars["volume"][8:12] = 0
        with self.assertRaisesRegex(ValueError, "FORWARD_EXIT"):
            one(bars, hold=9)
        put(bars, 7, 100, 110, 99, 103)
        result = one(bars, hold=9)
        self.assertEqual(result["reason"], "take")
        self.assertEqual(result["bars"], 8)
        with self.assertRaisesRegex(ValueError, "FORWARD_WINDOW"):
            simulate(bars, [24], [1], 1, 2, 4, 2, 12)

    def test_entry_on_open_and_costs_on_both_notionals_and_started_blocks(self):
        for hold in (1, 8, 9, 12):
            bars = flat()
            put(bars, hold - 1, 100, 104, 99, 104)
            for side in (-1, 1):
                r = one(bars, side, stop=4, hold=hold, cost=2)
                self.assertEqual((r["entry"], r["exit"]), (100, 104))
                self.assertEqual((r["bars"], r["reason"]), (hold, "time"))
                reserve = 0.0003 if hold <= 8 else 0.0006
                fees = 0.25 * 2 * (0.0015 * 2.04 + reserve)
                self.assertAlmostEqual(r["costs"], fees)
                self.assertAlmostEqual(r["net"], side * 0.01 - fees)
                low = 0.99 if side == 1 else 1.04
                loss = side * (1 - low) + 2 * (0.0015 * (1 + low) + reserve)
                self.assertAlmostEqual(r["adverse"], 0.25 * loss)

    def test_same_candle_stop_beats_target_and_time_on_last_bar(self):
        bars = flat()
        put(bars, 1, 100, 109, 88, 105)
        for side in (-1, 1):
            r = one(bars, side, hold=2)
            self.assertEqual((r["bars"], r["reason"]), (2, "stop"))
            self.assertEqual(r["exit"], 100 - side * 4)
            self.assertAlmostEqual(r["net"], -0.01)
            self.assertAlmostEqual(r["adverse"], 0.01)

    def test_adverse_gap_slips_past_stop_and_good_gap_is_capped(self):
        for side in (-1, 1):
            bars = flat()
            bad = 100 - side * 10
            put(bars, 1, bad, bad + 1, bad - 1, bad)
            r = one(bars, side)
            self.assertEqual((r["exit"], r["reason"]), (bad, "stop"))
            self.assertAlmostEqual(r["adverse"], 0.025)
            good = 100 + side * 10
            put(bars, 1, good, max(good, 103), min(good, 97), 100)
            r = one(bars, side)
            self.assertEqual((r["exit"], r["reason"]), (100 + side * 6, "take"))
            self.assertAlmostEqual(r["adverse"], 0.0)

    def test_trailing_uses_only_completed_hours_and_never_loosens(self):
        bars = flat()
        # A stop raised by the current high would close this trade immediately.
        put(bars, 0, 100, 108, 99, 107)
        put(bars, 1, 107, 107, 106, 106)
        put(bars, 2, 106, 107, 104, 105)
        long = one(bars, stop=2, take=6, trail=1.5)
        self.assertEqual(
            (long["exit"], long["bars"], long["reason"]), (105, 3, "trail")
        )
        self.assertAlmostEqual(long["adverse"], 0.0025)
        bars = flat()
        put(bars, 0, 100, 101, 92, 93)
        put(bars, 1, 93, 94, 93, 94)
        put(bars, 2, 97, 105, 96, 104)
        short = one(bars, -1, stop=2, take=6, trail=1.5)
        self.assertEqual(
            (short["exit"], short["bars"], short["reason"]), (97, 3, "trail")
        )
        self.assertAlmostEqual(short["adverse"], 0.0025)

    def test_target_only_includes_possible_loss_before_hit_not_later_bars(self):
        bars = flat()
        put(bars, 1, 100, 106, 97, 104)
        before = one(bars, cost=1)
        put(bars, 2, 100, 1000, 1, 20)
        self.assertEqual(before, one(bars, cost=1))
        self.assertEqual(
            (before["exit"], before["bars"], before["reason"]), (106, 2, "take")
        )
        self.assertAlmostEqual(
            before["adverse"], 0.25 * (0.03 + 0.0015 * 1.97 + 0.0003)
        )
        self.assertAlmostEqual(before["costs"], 0.25 * (0.0015 * 2.06 + 0.0003))

    def test_distinct_atr_per_entry_and_full_capital_loss_is_bounded(self):
        bars = flat(24)
        put(bars, 0, 100, 107, 100, 102)
        put(bars, 12, 100, 107, 100, 102)
        put(bars, 14, 600, 602, 600, 601)
        out = simulate(bars, [0, 12], [2, 4], -1, 2, 3, 0, 12)
        np.testing.assert_array_equal(out["exit"], [104, 600])
        np.testing.assert_array_equal(out["bars"], [1, 3])
        self.assertEqual(out["net"][1], -1)
        self.assertEqual(out["adverse"][1], 1)

    def test_batched_matches_sequential_barrier_oracle(self):
        rng = np.random.default_rng(427)
        bars = flat(12 * 128)
        opens = rng.uniform(95, 105, len(bars["open"]))
        bars.update(open=opens, high=opens + 2, low=opens - 2, close=opens + 0.2)
        ids = np.arange(0, len(opens), 12)
        atr = rng.uniform(0.5, 4, len(ids))
        for side in (-1, 1):
            r = simulate(bars, ids, atr, side, 2, 3, 1.5, 12)
            for j, (i, a) in enumerate(zip(ids, atr)):
                entry = opens[i]
                bound = entry - side * 2 * a
                goal = entry + side * 3 * a
                reason = "stop"
                for k in range(i, i + 12):
                    o, h, low = opens[k], bars["high"][k], bars["low"][k]
                    if low <= bound if side == 1 else h >= bound:
                        fill = min(o, bound) if side == 1 else max(o, bound)
                        break
                    if h >= goal if side == 1 else low <= goal:
                        reason, fill = "take", goal
                        break
                    candidate = h - 1.5 * a if side == 1 else low + 1.5 * a
                    if side * (candidate - bound) > 0:
                        reason, bound = "trail", candidate
                else:
                    reason, fill = "time", bars["close"][k]
                self.assertEqual(r["reason"][j], reason)
                self.assertEqual(r["bars"][j], k - i + 1)
                self.assertAlmostEqual(r["exit"][j], fill)

    def test_reject_invalid_or_incomplete_windows_and_support_empty_selection(self):
        bars = flat()
        empty = simulate(bars, [], [], 1, 2, 3, 0, 12)
        self.assertTrue(all(v.shape == (0,) for v in empty.values()))
        for kwargs in (
            dict(side=True),
            dict(side=0),
            dict(hold=13),
            dict(hold=0),
            dict(hold=2.5),
            dict(stop=0),
            dict(take=-1),
            dict(trail=-1),
            dict(cost=-1),
            dict(cost=float("inf")),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                one(bars, **kwargs)
        for ids, a in (
            ([1], [2]),
            ([0, 0], [2, 2]),
            ([-1], [2]),
            ([True], [2]),
            ([0.5], [2]),
            ([0], [0]),
            ([0], [np.nan]),
            ([0], [1, 2]),
        ):
            with self.subTest(ids=ids, atr=a), self.assertRaises(ValueError):
                simulate(bars, ids, a, 1, 2, 3, 0, 12)
        for high in (99, np.inf, np.nan):
            bars["high"][0] = high
            with self.assertRaisesRegex(ValueError, "FORWARD_OHLC"):
                one(bars)
