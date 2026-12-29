"""Synthetic reconciliation of L23 scenarios down to each individual close."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capital as lab
import capital_stress as stress
import capital_trace as trace
from search_checkpoint import compact
from test_capital_stress import synthetic
from test_verify_evolution_matrix import snapshot
from vision import sha


def calendar(n, minutes=1440):
    start = datetime(2020, 9, 30, tzinfo=timezone.utc)
    return [{"time_utc": (start + timedelta(minutes=minutes*i)).isoformat()} for i in range(n)]


class TraceAccounting(unittest.TestCase):
    def rows(self, prices, targets, extra=0, fee=0, slip=0, live=None):
        n = len(prices)
        live = live or [True] * n
        states = [f"state-{i}" for i in range(n)]
        times = trace.closes(calendar(n), 1440)
        expected, _ = lab.simulate(prices, live, stress.delayed(targets, extra), 1, fee, slip)
        spec = dict(extraBars=extra, feeBps=fee, slipBps=slip)
        return trace.ledger(prices, live, targets, states, times, spec, expected)

    def test_decision_is_timed_at_close_and_first_price_move_unavailable(self):
        prices = [100, 150, 165, 330]
        targets = [10000, 0, 10000, 0]
        base = self.rows(prices, targets)
        later = self.rows(prices, targets, 1)
        self.assertEqual([x["action"] for x in base], ["BUY", "SELL", "MARK"])
        self.assertEqual([x["action"] for x in later], ["NONE", "BUY", "MARK"])
        self.assertEqual(base[0]["decisionCloseUtc"], "2020-10-01T00:00:00Z")
        self.assertEqual(base[0]["equity"], 10000)
        self.assertIsNone(later[0]["decisionCloseUtc"])
        self.assertIsNone(later[0]["regime"])
        self.assertEqual(later[1]["regime"], "state-0")
        self.assertEqual(later[1]["decisionCloseUtc"], base[0]["decisionCloseUtc"])
        self.assertEqual(later[-1]["quantityChange"], 0)
        rows, totals = trace.reconcile(prices, [True]*4, trace.closes(calendar(4), 1440), base, later, 90)
        self.assertEqual([round(x["priceMove"]) for x in rows], [0, -1000, 10000])
        self.assertAlmostEqual(totals["priceMove"], 9000)
        self.assertAlmostEqual(rows[-1]["equityGap"], 9000)

    def test_intraday_elapsed_time_at_all_frame_sizes(self):
        for minutes in lab.FRAMES.values():
            times = trace.closes(calendar(3, minutes), minutes)
            self.assertEqual(datetime.fromisoformat(times[1])-datetime.fromisoformat(times[0]),
                             timedelta(minutes=minutes))

    def test_missing_duplicate_or_non_utc_stamp_fails(self):
        for invalid in ("2020-09-30T00:00:00Z", "2020-10-02T00:00:00Z",
                        "2020-10-01T00:00:00", "2020-10-01T01:00:00+01:00"):
            grid = calendar(3)
            grid[1]["time_utc"] = invalid
            with self.assertRaisesRegex(trace.TraceError, "CALENDAR"):
                trace.closes(grid, 1440)

    def test_flat_price_round_trip_only_charges_fees_and_slippage_once(self):
        prices = [100]*5
        signals = [5000, 5000, 0, 0, 0]
        base = self.rows(prices, signals)
        costly = self.rows(prices, signals, fee=10, slip=5)
        entry = 5000 / (1 + 0.5*((1.001*1.0005)-1))
        gap = -entry * ((1.001*1.0005) - (0.999*0.9995))
        rows, totals = trace.reconcile(prices, [True]*5, trace.closes(calendar(5), 1440), base, costly, gap/100)
        self.assertEqual(totals["priceMove"], 0)
        self.assertAlmostEqual(totals["fees"], -entry*0.002)
        self.assertAlmostEqual(totals["slippage"], -entry*0.001)
        self.assertAlmostEqual(rows[-1]["equityGap"], gap)
        self.assertEqual(costly[-1]["quantity"], 0)

    def test_blocked_order_is_not_queued_and_final_mark_does_not_execute(self):
        live = [True, False, True, True, True, True]
        rows = self.rows([100]*6, [10000, 0, 2500, 2500, 0, 0], live=live, fee=10, slip=5)
        self.assertEqual([x["action"] for x in rows], ["BLOCKED", "NONE", "BUY", "NONE", "MARK"])
        for i in (0, 1, 3, 4):
            self.assertEqual([rows[i][key] for key in ("quantityChange", "feePaid", "slipPaid")], [0]*3)
        self.assertGreater(rows[-1]["quantity"], 0)

    def test_intermediate_mismatch_fails_even_if_last_equity_matches(self):
        prices = [100, 100, 102, 102]
        base = self.rows(prices, [10000]*4)
        other = deepcopy(base)
        other[0]["equity"] -= 1
        with self.assertRaisesRegex(trace.TraceError, "BALANCE_MISMATCH"):
            trace.reconcile(prices, [True]*4, trace.closes(calendar(4), 1440), base, other, 0)

    def test_tampered_target_or_cash_rejected(self):
        args = ([100]*4, [True]*4, [5000]*4, ["up"]*4, trace.closes(calendar(4), 1440))
        data = dict(extraBars=0, feeBps=10, slipBps=5)
        for key, reason in (("cash", "BALANCE_MISMATCH"), ("targetBps", "TARGET_MISMATCH")):
            metrics, rows = lab.simulate(*args[:3], 1, 10, 5, audit=True)
            rows[0][key] += 1
            with patch.object(lab, "simulate", return_value=(metrics, rows)):
                with self.assertRaisesRegex(trace.TraceError, reason):
                    trace.ledger(*args, data, metrics)


class TraceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bars = synthetic()
        plan = lab.plan("BTC/USDT", "1d", "2020-12", "a" * 64, 7321, 4, 2, 2, 5)
        with patch.object(lab, "load", return_value=cls.bars):
            cls.report = lab.evaluate(None, plan)
        cls.digest = sha(compact(cls.report))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "1"}))
        self.enterContext(patch.object(lab, "load", return_value=self.bars))
        for name in ("sync", "run", "replace"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))
        source = self.root / "capital"
        plan = compact(self.report["plan"])
        lab.publish(source / "plans" / sha(plan), {"plan.json": plan})
        self.path = source / "studies" / self.digest
        lab.publish(self.path, {"report.json": compact(self.report)})
        self.verified = stress.run(self.root, self.digest, save=True)
        self.mark = self.verified["stressSha256"]
        self.folder = source / "traces"

    def invoke(self, *args, error=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = trace.main(["--root", str(self.root), self.digest, self.mark, *args])
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()),
                             (2, "", "CAPITAL_TRACE_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def test_all_scenarios_reconcile_to_the_original_stress_report(self):
        before = snapshot(self.root)
        for name, arm in (("dayLater", "portfolio"), ("costs", "hold"), ("dayLaterCosts", "genetic"),
                          ("period75", "fixed"), ("period125", "random")):
            actual = self.invoke("--scenario", name, "--arm", arm)
            expected = self.verified["report"]["summary"][name][arm]
            self.assertEqual(actual["status"], "CAPITAL_TRACE_COMPUTED")
            self.assertFalse(actual["accepted"])
            self.assertEqual(actual["meanDeltaPp"], expected["meanDeltaPp"])
            self.assertAlmostEqual(sum(actual["meanEffectsPp"].values()), expected["meanDeltaPp"], places=10)
            self.assertEqual([m["bars"] for m in actual["windows"]], [31, 30, 31])
            for month in actual["windows"]:
                self.assertNotIn("rows", month)
                self.assertAlmostEqual(sum(month["effects"].values())/100, month["deltaPp"], places=10)
        self.assertEqual(snapshot(self.root), before)

    def test_save_and_read_only_verification_preserve_inputs(self):
        saved = self.invoke("--save")
        pin = saved["traceSha256"]
        path = self.folder / pin / "trace.json"
        raw = path.read_bytes()
        self.assertEqual(sha(raw), pin)
        report = json.loads(raw)
        self.assertEqual(report["stressSha256"], self.mark)
        self.assertEqual(report["sourceSha256"], self.digest)
        self.assertEqual(saved["status"], "CAPITAL_TRACE_SAVED")
        for window in report["windows"]:
            self.assertEqual(len(window["rows"]), window["bars"])
            self.assertEqual(window["rows"][-1]["base"]["action"], "MARK")
            self.assertIsNone(window["rows"][0]["scenario"]["decisionCloseUtc"])
        before = snapshot(self.root)
        self.assertEqual(self.invoke("--save"), saved)
        self.assertEqual(self.invoke("--expect", pin), dict(saved, status="CAPITAL_TRACE_VERIFIED"))
        self.invoke("--arm", "hold", "--expect", pin, error="REPLAY_MISMATCH")
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.root / "capital" / "latest").exists())

    def test_hold_has_no_period_variant(self):
        with patch.object(stress, "run", side_effect=AssertionError):
            for name in ("period75", "period125"):
                self.invoke("--arm", "hold", "--scenario", name, error="SCENARIO")

    def test_stored_trace_is_checked_before_any_expensive_replay(self):
        pin = self.invoke("--save")["traceSha256"]
        (self.folder / pin / "trace.json").write_bytes(b"{}")
        with patch.object(stress, "run", side_effect=AssertionError):
            self.invoke("--expect", pin, error="STORED_MISMATCH")
            self.invoke("--expect", "../bad", error="INVALID_INPUT")

    def test_damaged_stress_or_missing_plan_cannot_publish(self):
        stored = self.root / "capital" / "stress" / self.mark / "stress.json"
        raw = stored.read_bytes()
        stored.write_bytes(b"{}")
        self.invoke("--save", error="STORED_MISMATCH")
        stored.write_bytes(raw)
        next((self.root / "capital" / "plans").glob("*/plan.json")).unlink()
        self.invoke("--save", error="INVALID_INPUT")
        self.assertFalse(self.folder.exists())

    def test_changed_source_between_verified_and_second_read_is_rejected(self):
        with patch.object(stress, "run", return_value=self.verified):
            (self.path / "report.json").write_bytes(b"{}")
            self.invoke("--save", error="SOURCE_CHANGED")
        self.assertFalse(self.folder.exists())

    def test_wrong_window_metrics_or_average_cannot_be_published(self):
        data = self.verified["report"]
        with patch.object(stress, "run", return_value=self.verified):
            month = data["windows"][0]
            with patch.dict(month, month="2020-01"):
                self.invoke("--save", error="MONTH_MISMATCH")
            with patch.dict(month["results"]["base"]["portfolio"], fills=-1):
                self.invoke("--save", error="METRIC_MISMATCH")
            with patch.dict(data["summary"]["dayLater"]["portfolio"], meanDeltaPp=10000):
                self.invoke("--save", error="BALANCE_MISMATCH")
        self.assertFalse(self.folder.exists())

    def test_reserve_and_size_limit_leave_no_partial_trace(self):
        with patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "9999999999"}):
            self.invoke("--save", error="DISK_LIMIT")
        with patch.object(trace, "LIMIT", 16):
            self.invoke("--save", error="TRACE_SIZE")
        self.assertFalse(self.folder.exists())


if __name__ == "__main__":
    unittest.main()
