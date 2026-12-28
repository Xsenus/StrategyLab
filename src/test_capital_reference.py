"""Synthetic reference checks independent of the production execution loop."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Context, Decimal as D, localcontext
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capital as lab
import capital_reference as ref
import capital_stress as stress
import capital_trace as trace
from search_checkpoint import compact
from test_capital_stress import synthetic
from test_verify_evolution_matrix import snapshot
import verify_capital_trace as verify
from vision import sha


class DecimalAccountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(localcontext(Context(prec=50)))
        self.account = ref.Account(dict(feeBps=0, slipBps=0))

    def test_increasing_target_can_require_sale_after_price_drift(self):
        a = self.account
        self.assertEqual(a.step(D(10), True, 5000, False)["action"], "BUY")
        self.assertEqual(a.step(D(20), True, 5000, False)["action"], "NONE")
        row = a.step(D(40), True, 6000, False)
        self.assertEqual(row["action"], "SELL")
        self.assertAlmostEqual(row["quantityChange"], D(-125), places=28)
        self.assertAlmostEqual(row["cash"], D(10000), places=28)
        self.assertAlmostEqual(row["equity"], D(25000), places=28)

    def test_all_in_and_full_exit_pay_each_cost_once(self):
        a = ref.Account(dict(feeBps=100, slipBps=200))
        entry = a.step(D(100), True, 10000, False)
        exit_row = a.step(D(150), True, 0, False)
        amount = D(10000) / D("103.02")
        self.assertEqual(entry["cash"], 0)
        self.assertEqual(exit_row["quantity"], 0)
        self.assertAlmostEqual(exit_row["cash"], amount * D("145.53"), places=30)
        self.assertAlmostEqual(a.slippage, amount * 5, places=30)
        self.assertAlmostEqual(a.fees, amount * D("2.49"), places=30)
        self.assertEqual((a.fills, a.cycles), (2, 1))

    def test_skip_missing_target_and_do_not_trade_on_the_final_close(self):
        a = self.account
        rows = [a.step(D(50), ok, target, i == 4) for i, (ok, target) in enumerate(
            [(False, 9000), (False, 5000), (True, 0), (True, 10000), (False, 0)]
        )]
        self.assertEqual([r["action"] for r in rows], ["BLOCKED", "BLOCKED", "NONE", "BUY", "MARK"])
        self.assertEqual((a.blocked, a.fills, a.cycles), (2, 1, 0))
        self.assertEqual(rows[-1]["quantity"], 200)

    def test_no_fill_if_price_already_gives_new_share(self):
        a = self.account
        a.step(D(10), True, 5000, False)
        self.assertEqual(a.step(D(30), True, 7500, False)["action"], "NONE")
        self.assertEqual(a.step(D(40), True, 7500, False)["action"], "NONE")
        self.assertEqual(a.fills, 1)

    def test_tiny_instruments_and_zero_balances_keep_strict_checks(self):
        for key, actual, expected in (("fillPrice", 2e-9, "1e-9"), ("fillPrice", 1e-11, "0"),
                                      ("cash", -1e-12, "0"), ("quantity", 1e-15, "0")):
            with self.subTest(field=key), self.assertRaises(ref.Difference):
                ref.compare({key: actual}, key, D(expected))

    def test_return_threshold_is_strict_and_uses_fractions(self):
        self.assertLess(ref.compare({"netPct": 9.99e-9}, "netPct", D(0)), D("1e-8"))
        for bad in (1e-8, -1e-8, True, float("inf"), float("nan")):
            with self.subTest(value=bad), self.assertRaises(ref.Difference):
                ref.compare({"netPct": bad}, "netPct", D(0))


class CapitalReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bars = synthetic()
        plan = lab.plan("BTC/USDT", "1d", "2020-12", "a" * 64, 7321, 4, 2, 2, 5)
        with tempfile.TemporaryDirectory() as tmp, patch.object(lab, "load", return_value=bars):
            root = Path(tmp).resolve()
            cls.study = lab.evaluate(None, plan)
            cls.digest = sha(compact(cls.study))
            lab.publish(root / "capital" / "studies" / cls.digest, {"report.json": compact(cls.study)})
            lab.publish(root / "capital" / "plans" / sha(compact(plan)), {"plan.json": compact(plan)})
            with patch.object(stress, "disk_limit", return_value=0):
                saved = stress.run(root, cls.digest, save=True)
            cls.stress = saved["report"]
            cls.mark = saved["stressSha256"]
            cls.traces = {}
            with patch.object(stress, "run", return_value=saved):
                for arm, case in (("hold", "dayLater"), ("portfolio", "costs"), ("fixed", "period75"),
                                  ("random", "period125"), ("genetic", "dayLaterCosts")):
                    cls.traces[case] = trace.trace(root, cls.digest, cls.mark, arm, case)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.put("studies", "report", self.study)
        self.put("stress", "stress", self.stress)
        self.ledger = deepcopy(self.traces["dayLater"])
        for module, name in ((lab, "load"), (lab, "simulate"), (lab, "replay"), (lab, "decisions"),
                             (trace, "run"), (stress, "run")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))

    def put(self, group, name, data):
        raw = compact(data)
        pin = sha(raw)
        folder = self.root / "capital" / group / pin
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".json")).write_bytes(raw)
        return pin

    def invoke(self, error=None, *, pin=None, mark=None):
        pin = pin or self.put("traces", "trace", self.ledger)
        before = snapshot(self.root)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = verify.main(["--root", str(self.root), self.digest, mark or self.mark, pin])
        self.assertEqual(before, snapshot(self.root))
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()), (2, "", "CAPITAL_REFERENCE_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def test_all_scenario_types_from_three_pinned_files_without_snapshot_or_engine(self):
        for case, report in self.traces.items():
            with self.subTest(case=case):
                self.ledger = report
                result = self.invoke()
                self.assertEqual(result["status"], "CAPITAL_REFERENCE_MATCH")
                self.assertFalse(result["accepted"])
                self.assertEqual(result["pairs"], 92)
                self.assertEqual(result["traceSha256"], sha(compact(report)))
                self.assertLess(result["maxReturnError"], 1e-10)
                self.assertAlmostEqual(result["meanDeltaPp"], report["meanDeltaPp"], places=9)

    def test_stored_file_tampering_is_rejected_before_recalculation(self):
        pin = self.put("traces", "trace", self.ledger)
        (self.root / "capital" / "traces" / pin / "trace.json").write_bytes(b"{}")
        self.invoke("DIGEST trace", pin=pin)

    def test_other_study_or_stress_is_not_accepted(self):
        for key in ("sourceSha256", "stressSha256"):
            self.ledger = dict(self.traces["dayLater"], **{key: "b"*64})
            self.invoke("SOURCE")

    def test_rehashed_intermediate_values_fail_despite_identical_final_returns(self):
        for key in ("cash", "quantityChange", "quantity", "feePaid", "slipPaid", "fillPrice", "equity"):
            with self.subTest(field=key):
                self.ledger = deepcopy(self.traces["dayLater"])
                self.ledger["windows"][0]["rows"][1]["scenario"][key] += 1
                self.invoke("2020-10-03T00:00:00Z scenario " + key)

    def test_calendar_missing_close_or_reordered_window(self):
        self.ledger["windows"].reverse()
        self.invoke("MONTH 2020-10")
        self.ledger["windows"].reverse()
        self.ledger["windows"][0]["rows"][0]["closeUtc"] = "2020-10-03T00:00:00Z"
        self.invoke("CALENDAR 2020-10-02T00:00:00Z")
        self.ledger["windows"][0]["rows"].pop()
        self.invoke("LENGTH 2020-10")

    def test_lag_never_wraps_at_month_boundary_and_signal_time_is_checked(self):
        rows = self.ledger["windows"][1]["rows"]
        rows[0]["scenario"]["targetBps"] = 10000
        self.invoke("2020-11-02T00:00:00Z scenario WARMUP")
        rows[0]["scenario"]["targetBps"] = 0
        rows[1]["scenario"]["decisionCloseUtc"] = rows[1]["base"]["decisionCloseUtc"]
        self.invoke("2020-11-03T00:00:00Z scenario decisionCloseUtc")

    def test_delayed_target_even_when_no_trade_can_execute(self):
        self.ledger["windows"][0]["rows"][-1]["scenario"]["targetBps"] = 0
        self.invoke("2020-11-01T00:00:00Z scenario targetBps")

    def test_changed_action_or_attribution_rejected(self):
        row = self.ledger["windows"][0]["rows"][0]
        action = row["base"]["action"]
        row["base"]["action"] = "MARK"
        self.invoke("2020-10-02T00:00:00Z base action")
        row["base"]["action"] = action
        row["priceMove"] += 1
        row["fees"] -= 1
        self.invoke("2020-10-02T00:00:00Z priceMove")

    def test_inconsistent_month_and_mean_detected(self):
        self.ledger["windows"][1]["baseFills"] += 1
        self.invoke("2020-11 baseFills")
        self.ledger["windows"][1]["baseFills"] -= 1
        self.ledger["meanDeltaPp"] += 0.001
        self.invoke("TRACE meanDeltaPp")

    def test_rehashed_stress_counts_cannot_override_decimal_result(self):
        version = deepcopy(self.stress)
        version["windows"][0]["results"]["dayLater"]["hold"]["blocked"] += 1
        mark = self.put("stress", "stress", version)
        self.ledger["stressSha256"] = mark
        self.invoke("2020-10 dayLater blocked", mark=mark)

    def test_identical_wrong_delay_in_both_files_rejected(self):
        version = deepcopy(self.stress)
        version["scenarios"]["dayLater"]["extraBars"] = 2
        self.ledger["scenarioSpec"]["extraBars"] = 2
        mark = self.put("stress", "stress", version)
        self.ledger["stressSha256"] = mark
        self.invoke("SPEC dayLater", mark=mark)

    def test_original_cost_reference_is_checked_even_if_stress_and_trace_agree(self):
        study = deepcopy(self.study)
        study["folds"][1]["results"]["portfolio"]["stressPct"] += 0.1
        self.digest = self.put("studies", "report", study)
        version = dict(self.stress, sourceSha256=self.digest)
        self.mark = self.put("stress", "stress", version)
        self.ledger = dict(self.traces["costs"], sourceSha256=self.digest, stressSha256=self.mark)
        self.invoke("2020-11 study stressPct")

    def test_malformed_input_and_missing_file_do_not_leak_path(self):
        self.invoke("INVALID_INPUT", pin="x"*64)
        self.invoke("INVALID_INPUT", pin="0"*64)

    def test_decimal_context_does_not_depend_on_the_caller(self):
        with localcontext(Context(prec=6)):
            low = self.invoke()
        self.assertEqual(self.invoke(), low)
