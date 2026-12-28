"""Synthetic tests for delay, costs and frozen period perturbations."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capital as lab
import capital_stress as stress
from search_checkpoint import compact
from test_intraday import series
from test_verify_evolution_matrix import snapshot
from vision import sha


actual_replay = lab.replay


def synthetic():
    bars = series()
    bars.append(dict(bars[-1]))
    for i, bar in enumerate(bars):
        bar["time_utc"] = f"{date(2020, 2, 1) + timedelta(days=i)}T00:00:00Z"
    return bars


class CapitalStressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bars = synthetic()
        plan = lab.plan("BTC/USDT", "1d", "2020-12", "a" * 64, 7321, 4, 2, 2, 5)
        with patch.object(lab, "load", return_value=cls.bars):
            cls.source = lab.evaluate(None, plan)
        cls.digest = sha(compact(cls.source))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "1"}))
        self.saved = deepcopy(self.source)
        self.replay = self.enterContext(patch.object(lab, "replay", return_value=self.saved))
        self.load = self.enterContext(patch.object(lab, "load", return_value=deepcopy(self.bars)))
        for name in ("sync", "run", "replace", "optimize", "fit", "select"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))

    def invoke(self, *args, error=None, digest=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = stress.main(["--root", str(self.root), digest or self.digest, *args])
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()),
                             (2, "", "CAPITAL_STRESS_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def test_calendar_day_is_added_to_existing_lag_on_every_frame(self):
        for frame, day in (("5m", 288), ("15m", 96), ("30m", 48), ("1h", 24), ("4h", 6), ("1d", 1)):
            cases = stress.scenarios(dict(self.saved["plan"], frame=frame))
            self.assertEqual(cases["dayLater"]["extraBars"], day)
            self.assertEqual(cases["dayLaterCosts"]["extraBars"], day)
            n = day + 4
            targets = [10000] * n
            metrics, rows = lab.simulate(
                [100] * n, [True] * n, stress.delayed(targets, day), 1, 0, 0, audit=True
            )
            self.assertEqual([r["action"] for r in rows], ["NONE"] * day + ["BUY", "NONE", "MARK"])
            self.assertEqual(metrics["fills"], 1)
            self.assertEqual(stress.delayed(targets, 0), targets)

    def test_no_wrap_no_future_and_no_queued_buy_after_block(self):
        targets = [10000, 0, 10000, 0, 0, 10000]
        shifted = stress.delayed(targets, 1)
        self.assertEqual(shifted, [0, 10000, 0, 10000, 0, 0])
        self.assertEqual(shifted, stress.delayed(targets[:-1] + [0], 1))
        metrics, rows = lab.simulate([100] * 6, [True, True, False, True, True, True], shifted, 1, audit=True)
        self.assertEqual([r["action"] for r in rows], ["NONE", "BLOCKED", "NONE", "BUY", "MARK"])
        self.assertEqual((metrics["blocked"], metrics["cycles"]), (1, 0))
        for bad in (-1, len(targets)):
            with self.assertRaisesRegex(stress.StressError, "DELAY_RANGE"):
                stress.delayed(targets, bad)

    def test_period_rounding_and_domain_limits(self):
        for n, lower, upper in ((5, 5, 6), (6, 5, 8), (10, 8, 13), (80, 60, 100), (120, 90, 120)):
            self.assertEqual((stress.period(n, 75), stress.period(n, 125)), (lower, upper))

    def test_periods_change_without_reweighting_or_refitting(self):
        gene = ["momentum", 10, "all", 7500, 200, 150]
        second = ["ema", 120, "all", 2500, 500, 50]
        group = dict(cashBps=0, members=[
            dict(candidate=gene, weightBps=5000, score=1),
            dict(candidate=second, weightBps=5000, score=2),
        ])
        fold = dict(selection=dict(winner=gene, randomWinner=second), allocation=dict(up=group))
        before = deepcopy(fold)
        choice, allocation = stress.neighbors(fold, 125)
        self.assertEqual(fold, before)
        self.assertEqual(choice["winner"], ["momentum", 13, "all", 7500, 200, 150])
        self.assertEqual(choice["randomWinner"], second)
        self.assertEqual(allocation["up"], dict(cashBps=0, members=[
            dict(candidate=choice["winner"], weightBps=5000), dict(candidate=second, weightBps=5000),
        ]))

    def test_all_windows_preserve_verified_reference_and_count_distinct_variants(self):
        with patch.object(lab, "simulate", wraps=lab.simulate) as simulate:
            data = self.invoke()
        self.assertEqual(data["status"], "CAPITAL_STRESS_COMPUTED")
        report = data["report"]
        self.assertFalse(report["accepted"])
        self.assertEqual((report["sourceSha256"], sha(compact(report))), (self.digest, data["stressSha256"]))
        self.assertEqual(report["checks"], 84)
        self.assertEqual(report["simulations"], simulate.call_count)
        self.assertEqual(report["simulations"] + report["reused"], 84)
        self.assertGreater(report["additionalSimulations"], 0)
        self.assertTrue(all(call.kwargs["audit"] for call in simulate.call_args_list))
        self.replay.assert_called_once_with(self.root, self.digest)
        self.load.assert_called_once_with(self.root, "BTC/USDT", "a" * 64, "1d")
        self.assertEqual(snapshot(self.root), {})
        self.assertEqual(self.saved, self.source)
        for row, fold in zip(report["windows"], self.source["folds"], strict=True):
            self.assertEqual((row["month"], row["checks"]), (fold["month"], 28))
            self.assertNotIn("hold", row["results"]["period75"])
            self.assertNotIn("hold", row["results"]["period125"])
            for name in stress.ARMS:
                base = row["results"]["base"][name]
                self.assertEqual(base["netPct"], fold["results"][name]["netPct"])
                self.assertEqual(base["deltaPp"], 0)
                self.assertEqual(row["results"]["costs"][name]["netPct"], fold["results"][name]["stressPct"])

    def test_delayed_hold_matches_hand_calculation_at_both_cost_levels(self):
        # Hold enters at the first test close, or the second after a one-day
        # delay. The last close marks the position without a closing fee.
        report = self.invoke()["report"]
        for fold, row in zip(self.saved["folds"], report["windows"], strict=True):
            month = [float(b["close"]) for b in self.bars if b["time_utc"].startswith(fold["month"])]
            for name, offset, fee, slip in (("base", 0, 10, 5), ("costs", 0, 20, 10),
                                            ("dayLater", 1, 10, 5), ("dayLaterCosts", 1, 20, 10)):
                with self.subTest(month=fold["month"], case=name):
                    entry = month[offset] * (1 + slip / 10000) * (1 + fee / 10000)
                    metrics = row["results"][name]["hold"]
                    self.assertEqual((metrics["fills"], metrics["cycles"]), (1, 0))
                    self.assertAlmostEqual(metrics["netPct"], 100 * (month[-1] / entry - 1), places=10)

    def test_each_fold_uses_its_own_warmup_and_disjoint_test_month(self):
        starts, tests = [], []
        for fold, train, test in stress.windows(self.bars, self.saved["plan"], self.saved["folds"]):
            starts.append(train[0]["time_utc"][:7])
            self.assertLess(train[-1]["time_utc"], test[0]["time_utc"])
            self.assertEqual({bar["time_utc"][:7] for bar in test}, {fold["month"]})
            tests.extend(bar["time_utc"] for bar in test)
        self.assertEqual(starts, ["2020-02", "2020-03", "2020-04"])
        self.assertEqual(len(tests), 92)
        self.assertEqual(len(set(tests)), 92)

    def test_incomplete_or_modified_source_report_rejected_by_real_replay(self):
        # Temporarily exercise the real report reader. Only market decoding
        # stays synthetic, and malformed bytes must stop before that point.
        path = self.root / "capital" / "studies" / self.digest
        path.mkdir(parents=True)
        (path / "report.json").write_bytes(compact(dict(self.saved, summary={})))
        self.replay.side_effect = actual_replay
        self.invoke("--save", error="INVALID_INPUT")
        self.load.assert_not_called()
        (path / "report.json").write_bytes(compact(self.saved))
        self.invoke("--save", error="INVALID_INPUT")
        self.load.assert_not_called()
        self.assertFalse((self.root / "capital" / "stress").exists())

    def test_scope_and_calendar_are_checked_before_scenarios(self):
        with patch.object(lab, "simulate", side_effect=AssertionError):
            last = self.saved["folds"][-1]
            last["month"] = self.saved["folds"][0]["month"]
            self.invoke(error="WINDOW_SCOPE")
            self.saved["folds"].pop()
            self.invoke(error="WINDOW_COUNT")
            self.saved["folds"] = self.source["folds"]
            self.load.return_value[0]["time_utc"] = "2020-02-02T00:00:00Z"
            self.invoke(error="CALENDAR")
            self.load.return_value.pop()
            self.invoke(error="CALENDAR")

    def test_reference_mismatch_cannot_be_saved(self):
        reference = self.saved["folds"][0]["results"]["portfolio"]
        for field, scenario in (("feePaid", "base"), ("stressPct", "costs")):
            with patch.dict(reference, {field: reference[field] + 1}):
                self.invoke("--save", error="REFERENCE_MISMATCH portfolio " + scenario)
        self.assertEqual(snapshot(self.root), {})

    def test_all_cash_deduplicates_by_actual_inputs_and_costs(self):
        fold = self.saved["folds"][0]
        base = dict.fromkeys(("netPct", "ddPct", "cycles", "fills", "feePaid", "slipPaid",
                              "turnoverPct", "exposurePct", "blocked", "stressPct"), 0)
        fold["results"] = {name: base for name in stress.ARMS}
        arms = {name: [0] * 9 for name in stress.ARMS}
        fake = ([100] * 9, [True] * 9, ["up"] * 9, arms)
        with patch.object(lab, "decisions", return_value=fake), patch.object(lab, "Signals"):
            result = stress.assess(fold, [], [], stress.scenarios(self.saved["plan"]))
        self.assertEqual((result["checks"], result["simulations"], result["additionalSimulations"]), (28, 2, 0))
        summary = stress.summarize([result], "base", "portfolio")
        self.assertEqual(summary["idleMonths"], 1)
        self.assertIsNone(summary["largestPositiveSharePct"])

    def test_summary_separates_losing_months_from_deterioration(self):
        rows = [dict(results=dict(costs=dict(genetic=dict(
            netPct=n, deltaPp=d, ddPct=dd, fills=2
        )))) for n, d, dd in ((3, -1, 4), (1, 0, 1), (-1, 1, 2))]
        self.assertEqual(stress.summarize(rows, "costs", "genetic"), dict(
            meanPct=1.0, worstPct=-1, worstDdPct=4, meanDeltaPp=0.0, idleMonths=0,
            positiveMonths=2, worseMonths=1, largestPositiveSharePct=75.0,
        ))

    def test_storage_is_separate_idempotent_and_replay_is_read_only(self):
        saved = self.invoke("--save")
        pin = saved["stressSha256"]
        self.assertEqual(saved["status"], "CAPITAL_STRESS_SAVED")
        path = self.root / "capital" / "stress" / pin / "stress.json"
        self.assertEqual(path.read_bytes(), compact(saved["report"]))
        before = snapshot(self.root)
        self.assertEqual(self.invoke("--save"), saved)
        self.assertEqual(self.invoke("--expect", pin), dict(saved, status="CAPITAL_STRESS_VERIFIED"))
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.root / "capital" / "latest").exists())

    def test_corrupt_or_unrelated_copy_stops_before_source_replay(self):
        pin = self.invoke("--save")["stressSha256"]
        self.replay.reset_mock()
        self.invoke("--expect", pin, digest="f" * 64, error="STORED_MISMATCH")
        path = self.root / "capital" / "stress" / pin / "stress.json"
        path.write_bytes(b"{}")
        self.invoke("--expect", pin, error="STORED_MISMATCH")
        self.invoke("--expect", "../invalid", error="INVALID_INPUT")
        self.replay.assert_not_called()
        self.assertEqual(path.read_bytes(), b"{}")

    def test_changed_stress_version_fails_reproduction(self):
        saved = self.invoke("--save")
        before = snapshot(self.root)
        with patch.object(stress, "SCHEMA", "changed"):
            self.invoke("--expect", saved["stressSha256"], error="REPLAY_MISMATCH")
        self.assertEqual(snapshot(self.root), before)

    def test_disk_reserve_and_missing_history_leave_no_publication(self):
        with patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "9999999999"}):
            self.invoke("--save", error="DISK_LIMIT")
        self.replay.side_effect = FileNotFoundError("private path")
        self.invoke("--save", error="INVALID_INPUT")
        self.assertEqual(snapshot(self.root), {})


if __name__ == "__main__":
    unittest.main()
