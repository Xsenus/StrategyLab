"""Synthetic-only integration checks for the rolling island search."""

from datetime import date, timedelta
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import intraday as lab
from intraday_genes import FILTERS
from intraday_signals import Signals, GATES, ema, screen
from strategy_catalog import SINGLE, strategy, _ema


def series():
    start = date(2026, 1, 1)
    rng = random.Random(18)
    bars = []
    for i in range(334):
        price = 600 + rng.randrange(50) + int(i / 15)
        bars.append(
            dict(
                time_utc=f"{start + timedelta(days=i)}T00:00:00Z",
                high=str(price + 2),
                low=str(price - 2),
                open=str(price - 1),
                close=str(price),
                volume=str(i % 13 + 1),
                tradable="false" if i in (11, 180, 291) else "true",
                missing_minutes=0,
                inactive_minutes=5 if i in (11, 180, 291) else 0,
                irregular_minutes=0,
            )
        )
    return bars


class Intraday(unittest.TestCase):
    def test_period_rules_apply_before_any_io(self):
        with patch.object(lab, "sync") as fetch:
            for asset, frame, end in (
                ("SOL", "1d", "2026-10"),
                ("TRX", "1d", "2019-04"),
                ("NEAR", "15m", "2020-12"),
                ("BTC", "5m", "2021-01"),
                ("BTC", "5m", "2026-05"),
                ("BTC", "5m", "2026-12"),
                ("BTC", "5m", "2025-11"),
                ("XRP", "1m", "2026-11"),
            ):
                with (
                    self.subTest(asset=asset, frame=frame, end=end),
                    self.assertRaises(ValueError),
                ):
                    lab.run(None, asset + "/USDT", frame, end)
            fetch.assert_not_called()
        for asset, frame, end, start in (
            ("TRX", "5m", "2018-12", "2018-07"),
            ("BTC", "1d", "2019-05", "2018-07"),
            ("LINK", "30m", "2026-06", "2026-01"),
            ("NEAR", "1d", "2026-11", "2026-01"),
        ):
            config = lab.plan(asset + "/USDT", frame, end, "1" * 64, 0, 5, 3, 2)
            self.assertEqual(config["start"], start)

    def test_cached_components_match_originals_including_flat_ema(self):
        bars = series()
        signals = Signals(bars)
        for name in (*SINGLE, "bollinger-and-ema", "volume-and-obv"):
            self.assertEqual(
                list(signals.target(name, 25, "all")), strategy(bars, name, 25)
            )
        for n in [5, 120]:
            values = [99] * 200 + [101] + [100] * 4200 + [102, 100, 99]
            self.assertEqual(list(ema(values, n)), _ema(values, n))
        self.assertEqual(set(FILTERS), set(GATES))

    def test_filtered_signals_exclude_unobserved_and_future_regimes(self):
        bars = series()
        signals = Signals(bars)
        for gate in FILTERS:
            target = signals.target("momentum", 5, gate)
            self.assertEqual(
                target[:260], Signals(bars[:260]).target("momentum", 5, gate)
            )
            for i in range(5, len(bars)):
                allowed = gate == "all" or signals.states[i] in GATES[gate]
                self.assertEqual(
                    target[i],
                    int(allowed and signals.prices[i] > signals.prices[i - 5]),
                )

    def test_fast_dual_cost_matches_trades_including_blocked_and_mark(self):
        prices, tradable = lab.inputs(series())
        for targets in (
            [1] * len(prices),
            [i % 2 for i in range(len(prices))],
            [0] * len(prices),
        ):
            actual = screen(prices, tradable, targets)
            base, stress = (
                lab.audited(prices, tradable, targets, lab.WARMUP, cost)
                for cost in (10, 20)
            )
            self.assertEqual(
                actual,
                dict(
                    netPct=base["net_pct"],
                    stressPct=stress["net_pct"],
                    ddPct=base["max_dd_pct"],
                    cycles=base["cycles"],
                ),
            )

    def test_attribution_and_replay_without_network(self):
        bars = series()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            patch.object(lab, "sync", return_value="a" * 64) as network,
            patch.object(lab, "load", return_value=bars),
        ):
            digest, report = lab.run(
                root, "SOL/USDT", "1d", population=4, generations=2
            )
            self.assertEqual(
                [f["month"] for f in report["folds"]], ["2026-09", "2026-10", "2026-11"]
            )
            for fold in report["folds"]:
                self.assertEqual(fold["selection"]["evaluated"], 14)
                self.assertEqual(fold["selection"]["randomEvaluated"], 14)
                self.assertEqual(len(fold["timeline"]), fold["testBars"])
                for arm in fold["results"].values():
                    self.assertLessEqual(arm["stressPct"], arm["netPct"] + 1e-9)
                    self.assertAlmostEqual(
                        sum(x["contributionPp"] for x in arm["byRegime"].values()),
                        arm["netPct"],
                    )
                    self.assertEqual(
                        sum(x["bars"] for x in arm["byRegime"].values()),
                        fold["testBars"],
                    )
            states = Signals(bars[:273]).states[242:-1]
            self.assertEqual(
                states,
                [
                    report["timelineKeys"][int(c)]
                    for c in report["folds"][0]["timeline"]
                ],
            )
            self.assertEqual(report, lab.replay(root, digest))
            network.assert_called_once()
            (root / "intraday" / "studies" / digest / "report.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "INTRADAY_DIGEST"):
                lab.replay(root, digest)

    def test_change_in_last_month_cannot_change_any_selected_candidate(self):
        bars = series()
        config = lab.plan("BTC/USDT", "1d", "2026-11", "a" * 64, 9, 4, 2, 2)
        first = lab.walk(bars, config)
        bars[-1].update(close="1001", high="1001")
        second = lab.walk(bars, config)
        self.assertEqual(first[:2], second[:2])
        self.assertEqual(first[2]["selection"], second[2]["selection"])
        self.assertEqual(first[2]["timeline"], second[2]["timeline"])
        self.assertNotEqual(first[2]["results"]["hold"], second[2]["results"]["hold"])
        with self.assertRaisesRegex(ValueError, "INTRADAY_GRID"):
            lab.walk(bars[1:], config)
