"""Synthetic UTC bars only, with a visible index to detect leakage."""

from datetime import UTC, datetime, timedelta
import unittest

from evolution_folds import walk


def candles(hours=24):
    start = datetime(2019, 1, 1, tzinfo=UTC)
    return [
        dict(
            time_utc=(start + timedelta(hours=h)).isoformat().replace("+00:00", "Z"),
            close=str(h),
            tradable="false" if h == 400 * 24 else "true",
        )
        for h in range(0, 731 * 24, hours)
    ]


def select(train, index):
    return dict(
        winner=["ema", index + 10],
        randomWinner=["obv", index + 5],
        score=sum(int(row["close"]) for row in train),
        history=[],
    )


def metrics(net=0, stress=0, cycles=0, dd=0):
    return dict(netPct=net, stressPct=stress, ddPct=dd, cycles=cycles)


def assess(train, test, selection):
    return dict(genetic=metrics(), random=metrics(), hold=metrics())


class WalkForwardTests(unittest.TestCase):
    def test_quarter_boundaries_refit_and_complete_calendar(self):
        for frame, hours in (("1h", 1), ("4h", 4), ("1d", 24)):
            with self.subTest(frame=frame):
                bars = candles(hours)
                daily = 24 // hours
                calls = []
                tested = []
                windows = (
                    (0, 365, 456),
                    (90, 456, 547),
                    (181, 547, 639),
                    (273, 639, 731),
                )

                def choose(train, index):
                    calls.append(("select", index))
                    a, b, _ = windows[index - 1]
                    self.assertEqual(train, bars[a * daily : b * daily])
                    return select(train, index)

                def score(train, test, choice):
                    index = choice["winner"][1] - 10
                    calls.append(("assess", index))
                    a, b, c = windows[index - 1]
                    self.assertEqual(train, bars[a * daily : b * daily])
                    self.assertEqual(test, bars[b * daily : c * daily])
                    tested.extend(test)
                    return assess(train, test, choice)

                report = walk(bars, frame, choose, score)
                self.assertEqual(tested, bars[365 * daily :])
                self.assertEqual(
                    calls,
                    [(phase, i) for i in range(1, 5) for phase in ("select", "assess")],
                )
                self.assertEqual(len(report["folds"]), 4)
                for index, fold in enumerate(report["folds"], 1):
                    a, b, c = windows[index - 1]
                    self.assertEqual(fold["index"], index)
                    self.assertEqual(
                        fold["trainStart"], bars[a * daily]["time_utc"][:10]
                    )
                    self.assertEqual(fold["trainEnd"], bars[b * daily]["time_utc"][:10])
                    self.assertEqual(fold["trainEnd"], fold["testStart"])
                    end = bars[c * daily]["time_utc"][:10] if c < 731 else "2021-01-01"
                    self.assertEqual(fold["testEnd"], end)

    def test_future_price_affects_only_later_refits(self):
        bars = candles()
        before = walk(bars, "1d", select, assess)["folds"]
        bars[547]["close"] = "7777777"  # First candle in the third test quarter.
        after = walk(bars, "1d", select, assess)["folds"]
        self.assertEqual(before[:3], after[:3])
        self.assertNotEqual(before[3]["selection"], after[3]["selection"])

    def test_callbacks_cannot_rewrite_prior_choices_or_reusable_bars(self):
        bars = candles()
        shared = assess(None, None, None)

        def choose(train, index):
            train[-1]["close"] = "changed"
            self.assertNotIn("changed", (row["close"] for row in train[:-1]))
            return {"winner": ["ema", index + 8], "randomWinner": ["obv", 8]}

        def score(train, test, selection):
            self.assertNotEqual(train[-1]["close"], "changed")
            shared["genetic"]["netPct"] = selection["winner"][1]
            selection["winner"][1] = 999
            test[0]["close"] = "changed"
            return shared

        folds = walk(bars, "1d", choose, score)["folds"]
        self.assertEqual(
            [f["result"]["genetic"]["netPct"] for f in folds], [9, 10, 11, 12]
        )
        self.assertEqual([f["selection"]["winner"][1] for f in folds], [9, 10, 11, 12])
        self.assertEqual(bars, candles())

    def test_unweighted_summary_includes_losses_and_ties(self):
        def score(train, test, selection):
            i = selection["winner"][1] - 11
            return dict(
                genetic=metrics([100, -50, 0, 2][i], [-10, -1, 0, 1][i], i, 80 - i),
                random=metrics(-4, -5, 1, 12),
                hold=metrics([80, -40, 0, 1][i], -1),
            )

        summary = walk(candles(), "1d", select, score)["summary"]
        self.assertEqual(
            summary["genetic"],
            dict(
                meanPct=13.0,
                wins=2,
                stressWins=2,
                cycles=6,
                worstPct=-50,
                worstDdPct=80,
            ),
        )
        self.assertEqual(summary["hold"]["wins"], 0)
        self.assertEqual(summary["random"]["wins"], 1)
        self.assertEqual(summary["random"]["meanPct"], -4)

    def test_all_timestamps_checked_before_training(self):
        bars = candles(4)

        def never(*args):
            self.fail("selection on invalid calendar")

        for data in (
            bars[:-1],
            bars + bars[-1:],
            bars[:-1] + [bars[-2]],
            bars[:-1] + [{"time_utc": "2020-12-31T20:00:00+00:00"}],
            bars[:-1] + [{"time_utc": "2021-01-01T00:00:00Z"}],
            bars[:-1] + [None],
            bars[:3500] + bars[3500:3502][::-1] + bars[3502:],
        ):
            with self.assertRaisesRegex(ValueError, "INVALID_WALK_CALENDAR"):
                walk(data, "4h", never, never)
        for frame in ("1m", "24h", "4H", 4, None, []):
            with self.assertRaisesRegex(ValueError, "INVALID_WALK_FRAME"):
                walk(bars, frame, never, never)

    def test_incomplete_or_nonfinite_results_stop_the_walk(self):
        bars = candles()
        with self.assertRaisesRegex(ValueError, "INVALID_WALK_SELECTION"):
            walk(bars, "1d", lambda *_: {"winner": ["sma", 8]}, assess)
        with self.assertRaisesRegex(ValueError, "INVALID_WALK_ARMS"):
            walk(bars, "1d", select, lambda *_: {"genetic": metrics()})
        for bad in (
            None,
            {},
            metrics(float("nan")),
            metrics(stress=float("inf")),
            metrics(dd=-1),
            metrics(cycles=True),
            metrics(cycles=46),
        ):
            with self.assertRaisesRegex(ValueError, "INVALID_WALK"):
                walk(
                    bars,
                    "1d",
                    select,
                    lambda *_: dict(genetic=metrics(), random=bad, hold=metrics()),
                )
