"""Offline integration checks for risk-aware walk-forward research."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capital as lab
from test_intraday import series


class CapitalResearch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bars = series()
        self.cfg = lab.plan("SOL/USDT", "1d", "2026-11", "a" * 64, 7321, 4, 2, 2, 5)

    def test_settings_validated_before_download(self):
        with patch.object(lab, "sync") as network:
            for value in (-1, 101, False, 2.5):
                with self.assertRaisesRegex(ValueError, "CAPITAL_SLIP"):
                    lab.run(self.root, "BTC/USDT", "15m", slip_bps=value)
            for frame, end in (
                ("1d", "2026-10"),
                ("15m", "2024-12"),
                ("1h", "2021-01"),
                ("5m", "2026-05"),
            ):
                with self.assertRaises(ValueError):
                    lab.run(self.root, "BTC/USDT", frame, end)
            network.assert_not_called()

    def test_offline_replay_pins_slippage_and_code_without_moving_old_pointer(self):
        market = self.root / "intraday" / "latest" / "SOL-1d-2026-11"
        market.parent.mkdir(parents=True)
        market.write_text("existing")
        with (
            patch.object(lab, "sync", return_value="a" * 64) as network,
            patch.object(lab, "load", return_value=self.bars),
        ):
            studies = self.root / "capital"
            versions = []
            for slip in (0, 5):
                digest, report = lab.run(
                    self.root,
                    "SOL/USDT",
                    "1d",
                    population=4,
                    generations=2,
                    slip_bps=slip,
                )
                versions.append(digest)
                self.assertEqual(
                    (studies / "latest" / f"SOL-1d-2026-11-s{slip}").read_text(), digest
                )
                self.assertEqual(report["plan"]["stressSlipBps"], 2 * slip)
                self.assertEqual(report, lab.replay(self.root, digest))
                if slip == 0:
                    for fold in report["folds"]:
                        for arm in fold["results"].values():
                            self.assertEqual(arm["netPct"], arm["noSlipPct"])
                            self.assertEqual(arm["slipPaid"], 0)
            self.assertNotEqual(*versions)
            self.assertEqual(network.call_count, 2)
            self.assertEqual(market.read_text(), "existing")
            raw = lab.compact(report["plan"])
            (studies / "plans" / lab.sha(raw) / "plan.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "CAPITAL_PLAN_MISMATCH"):
                lab.replay(self.root, digest)
            (studies / "studies" / digest / "report.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "CAPITAL_DIGEST"):
                lab.replay(self.root, digest)

    def test_future_prices_do_not_change_sizing_or_mix(self):
        first = lab.walk(self.bars, self.cfg)
        self.bars[-1].update(close="1010", high="1010")
        second = lab.walk(self.bars, self.cfg)
        self.assertEqual(first[:2], second[:2])
        for key in ("selection", "allocation"):
            self.assertEqual(first[-1][key], second[-1][key])
        for arm, old in first[-1]["results"].items():
            new = second[-1]["results"][arm]
            for key in ("fills", "slipPaid", "feePaid", "cycles"):
                self.assertEqual(old[key], new[key])
            self.assertEqual(old["dailyPct"][:-1], new["dailyPct"][:-1])
        self.assertNotEqual(
            first[-1]["results"]["hold"]["netPct"],
            second[-1]["results"]["hold"]["netPct"],
        )
        with self.assertRaisesRegex(ValueError, "CAPITAL_GRID"):
            lab.walk(self.bars[1:], self.cfg)

    def test_mixed_targets_are_netted_once_and_lagged(self):
        # One sleeve gets half the budget, then deploys half of that budget.
        for i, b in enumerate(self.bars):
            b.update(
                close=str(500 + i),
                open=str(500 + i),
                low=str(499 + i),
                high=str(501 + i),
                tradable="true",
            )
        training = lab.Signals(self.bars[:243])
        gene = ["momentum", 5, "all", 5000, 0, 0]
        metrics = dict(netPct=4.0, stressPct=2.0, ddPct=1.0, cycles=5, fills=10)
        plan = lab.fit(
            [dict(candidate=gene, metrics=metrics, score=2)],
            lambda c, state: (
                metrics if state == "up" else dict(metrics, stressPct=-1.0)
            ),
        )
        choice = dict(winner=gene, randomWinner=gene)
        f = lab.assess(training, self.bars[243:273], choice, plan, self.cfg)
        m = f["results"]["portfolio"]
        self.assertFalse(f["noAllocation"])
        self.assertEqual(m["fills"], 1)
        self.assertAlmostEqual(
            m["slipPaid"], 2500 * 0.0005 / (1 + 0.25 * (1.001 * 1.0005 - 1))
        )
        self.assertGreater(m["netPct"], 0)
        self.assertLess(m["netPct"], m["noSlipPct"])
        self.assertLess(m["stressPct"], m["netPct"])
        self.assertGreater(f["results"]["genetic"]["netPct"], m["netPct"])
        self.assertGreater(
            f["results"]["fixed"]["netPct"], f["results"]["genetic"]["netPct"]
        )

    def test_fixed_and_full_size_share_gap_policy(self):
        # A continuous long signal across a blocked close must clear both
        # targets. The next usable close executes the reset, not a stale buy.
        for i, bar in enumerate(self.bars):
            bar.update(
                close=str(800 + i),
                open=str(800 + i),
                high=str(801 + i),
                low=str(799 + i),
                tradable="false" if i == 252 else "true",
            )
        training = lab.Signals(self.bars[:243])
        full = ["momentum", 5, "all", 10000, 0, 0]
        choice = dict(winner=full, randomWinner=full)
        allocation = lab.fit([], lambda *_: self.fail("empty pool must stay cash"))
        test = self.bars[243:273]
        *_, arms = lab.decisions(training, test, choice, allocation)
        self.assertEqual(arms["fixed"][9:12], [10000, 0, 10000])
        self.assertEqual(arms["genetic"], arms["fixed"])
        results = lab.assess(training, test, choice, allocation, self.cfg)["results"]
        self.assertEqual(results["genetic"], results["fixed"])
        self.assertEqual(results["fixed"]["fills"], 3)

    def test_flat_market_stays_cash_and_charges_only_score_penalty(self):
        for bar in self.bars:
            bar.update(open="1", close="1", low="1", high="1")
        with patch.object(lab, "load", return_value=self.bars):
            report = lab.evaluate(self.root, self.cfg)
        for f in report["folds"]:
            self.assertTrue(f["noAllocation"])
            s = f["selection"]
            self.assertEqual(s["noFillCount"], s["evaluated"])
            self.assertEqual(s["randomEvaluated"], s["evaluated"])
            self.assertEqual(s["score"], -20 - lab.NO_FILL_PENALTY)
            self.assertEqual(f["results"]["portfolio"]["netPct"], 0)
            self.assertEqual(f["results"]["genetic"]["slipPaid"], 0)
            self.assertLess(f["results"]["hold"]["netPct"], 0)
        self.assertEqual(report["summary"]["portfolio"]["idleMonths"], 3)

    def test_costs_daily_marks_and_regime_totals_reconcile(self):
        folds = lab.walk(self.bars, self.cfg)
        self.assertEqual([f["month"] for f in folds], ["2026-09", "2026-10", "2026-11"])
        for f in folds:
            self.assertEqual(f["selection"]["evaluated"], 14)
            self.assertEqual(f["selection"]["randomEvaluated"], 14)
            for state, row in f["allocation"].items():
                self.assertEqual(
                    row["cashBps"] + sum(m["weightBps"] for m in row["members"]), 10000
                )
                if state == "unknown":
                    self.assertEqual(row["cashBps"], 10000)
            for result in f["results"].values():
                self.assertEqual(len(result["dailyPct"]), f["testBars"] + 1)
                self.assertAlmostEqual(result["dailyPct"][-1], result["netPct"])
                self.assertAlmostEqual(
                    sum(x["contributionPp"] for x in result["byRegime"].values()),
                    result["netPct"],
                )
                self.assertEqual(
                    sum(x["bars"] for x in result["byRegime"].values()), f["testBars"]
                )
