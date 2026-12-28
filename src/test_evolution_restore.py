"""Transferred and interrupted study batches. Synthetic inputs only."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import evolution as lab
import evolution_batch as batch
from search_checkpoint import compact
import test_evolution_batch as fixture
from test_verify_evolution_matrix import report, snapshot
from vision import sha


class RestoredBatchTests(unittest.TestCase):
    def setUp(self):
        # Reuse the same isolated archive, deterministic evaluator and network
        # guards as the original restart tests without inheriting their cases.
        case = fixture.BatchTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.invoke = case.invoke
        self.pin = case.plan()
        self.path = case.path

    def audit(self, *args, error=None):
        before = snapshot(self.case.work)
        with (
            patch.object(lab, "locked", side_effect=AssertionError("writer")),
            patch.object(batch, "publish", side_effect=AssertionError("publication")),
            patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
        ):
            result = self.invoke("audit", self.pin, *args, error=error)
        self.assertEqual(snapshot(self.case.work), before)
        return result

    def test_empty_batch_audits_only_markets_and_keeps_first_study_pending(self):
        self.case.load.reset_mock()
        result = self.audit()
        self.assertEqual(result["status"], "BATCH_AUDITED")
        self.assertFalse(result["accepted"])
        self.assertEqual((result["verifiedMarkets"], result["verifiedStudies"]), (6, 0))
        self.assertEqual(result["nextStudy"], dict(symbol="BTC/USDT", frame="1h"))
        self.assertIsNone(result["indexSha256"])
        self.assertEqual(self.case.load.call_count, 6)
        self.case.calc.assert_not_called()

    def test_receipt_allows_progress_and_replay_stops_at_first_unfinished_cell(self):
        first = self.invoke("run", self.pin)
        expected = first["progressSha256"]
        second = self.invoke("run", self.pin, "--limit", 2, "--expect", expected)
        self.assertNotEqual(second["progressSha256"], expected)
        self.assertEqual(self.invoke("status", self.pin, "--expect", expected), dict(second, computed=0))
        self.case.calc.reset_mock()
        result = self.audit("--expect", expected)
        self.assertEqual(result["progressSha256"], second["progressSha256"])
        self.assertEqual(result["verifiedStudies"], 3)
        self.assertEqual(result["nextStudy"], dict(symbol="ETH/USDT", frame="1h"))
        self.assertEqual([call.args[1]["frame"] for call in self.case.calc.call_args_list],
                         ["1h", "4h", "1d"])

    def test_lost_last_checkpoint_is_detected_before_work(self):
        prior = self.invoke("run", self.pin, "--limit", 3)
        (self.path / "parts" / "03").rename(self.case.work / "absent")
        self.assertEqual(self.invoke("status", self.pin)["completed"], 2)
        self.case.load.reset_mock()
        self.case.calc.reset_mock()
        before = snapshot(self.case.work)
        for cmd in ("status", "run", "audit"):
            self.invoke(cmd, self.pin, "--expect", prior["progressSha256"], error="PROGRESS_MISMATCH")
        self.assertEqual(snapshot(self.case.work), before)
        self.case.load.assert_not_called()
        self.case.calc.assert_not_called()

    def test_even_an_empty_receipt_is_bound_to_the_batch_plan(self):
        mark = self.invoke("status", self.pin)["progressSha256"]
        other = self.case.plan(seed=8)
        self.invoke("run", other, "--expect", mark, error="PROGRESS_MISMATCH")
        self.case.calc.assert_not_called()

    def test_bad_receipt_never_falls_back_to_unchecked_run(self):
        for receipt in ("", "x" * 64, "a" * 63):
            self.invoke("run", self.pin, "--expect", receipt, error="INVALID_INPUT")
        self.case.calc.assert_not_called()

    def test_missing_market_of_last_pending_study_stops_before_any_replay(self):
        self.invoke("run", self.pin)
        self.case.load.side_effect = [[], [], [], [], [], OSError("private path")]
        self.case.calc.reset_mock()
        self.audit(error="MARKET_INVALID ADA/USDT")
        self.case.calc.assert_not_called()

    def test_rewritten_study_with_matching_local_digest_needs_external_receipt_or_replay(self):
        old = self.invoke("run", self.pin)["progressSha256"]
        marker = self.path / "parts" / "01" / "digest"
        studies = self.case.folder / "studies"
        saved = json.loads((studies / marker.read_text() / "report.json").read_bytes())
        saved["folds"][0]["result"]["genetic"]["netPct"] += 1
        data = compact(saved)
        lab.publish(studies / sha(data), {"report.json": data})
        marker.write_text(sha(data), encoding="ascii")
        self.assertEqual(self.invoke("status", self.pin)["completed"], 1)
        self.audit("--expect", old, error="PROGRESS_MISMATCH")
        self.audit(error="REPLAY_FAILED BTC/USDT 1h")

    def test_last_mismatch_is_not_reported_as_partial_success(self):
        self.invoke("run", self.pin, "--limit", 3)

        def changed(_, plan):
            value = report(plan)
            if plan["frame"] == "1d":
                value["summary"]["genetic"]["wins"] += 1
            return value

        self.case.calc.side_effect = changed
        self.audit(error="REPLAY_FAILED BTC/USDT 1d")

    def test_concurrent_checkpoint_change_does_not_issue_a_receipt(self):
        self.invoke("run", self.pin)
        observed = batch.checkpoint(self.case.folder, self.path, batch.read_plans(self.path, self.pin))
        with patch.object(batch, "checkpoint", side_effect=[observed, (0, b"", False)]):
            self.audit(error="CHECKPOINT_CHANGED")

    def test_finishing_series_keeps_old_receipt_and_distinct_index_pin(self):
        progress = self.invoke("run", self.pin, "--limit", 2)["progressSha256"]
        done = self.invoke("run", self.pin, "--limit", 18, "--expect", progress)
        result = self.audit("--expect", progress)
        self.assertEqual(result["verifiedStudies"], 18)
        self.assertIsNone(result["nextStudy"])
        self.assertEqual(result["indexSha256"], done["indexSha256"])
        self.assertEqual(result["progressSha256"], done["progressSha256"])
        self.assertEqual(len({self.pin, result["progressSha256"], result["indexSha256"]}), 3)
        self.audit("--expect", result["indexSha256"], error="PROGRESS_MISMATCH")


if __name__ == "__main__":
    unittest.main()
