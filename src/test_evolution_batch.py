"""Exercise bounded offline batches on synthetic experiment records."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import evolution as lab
import evolution_batch as batch
import evolution_market as market
from search_checkpoint import compact
from test_evolution_market import SYMBOL, fixture
from test_verify_evolution_matrix import report, snapshot
from verify_evolution_matrix import compare
from vision import sha


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / "local history"
        self.folder = self.root / "evolution"
        self.source = self.work / "snapshots.json"
        self.ids = {symbol: sha(symbol.encode()) for symbol in lab.SYMBOLS}
        self.source.write_bytes(compact(self.ids))
        self.load = self.enterContext(patch.object(lab, "load", return_value=[]))
        self.calc = self.enterContext(patch.object(lab, "evaluate", side_effect=lambda _, p: report(p)))
        for name in ("sync", "run", "default_root", "replace"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))

    def invoke(self, *args, error=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = batch.main(["--root", str(self.root), *map(str, args)])
        if error:
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertEqual(err.getvalue().strip(), "BATCH_FAILED " + error)
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def plan(self, seed=7):
        result = self.invoke("plan", self.source, "--population", "4", "--generations", "2",
                             "--seed", seed)
        self.assertEqual(result["status"], "BATCH_PLANNED")
        self.assertEqual((result["studies"], result["evaluationsPerArm"]), (18, 504))
        pin = result["batchSha256"]
        self.path = self.folder / "batches" / pin
        return pin

    def test_limit_resume_replay_and_idempotent_completion(self):
        pin = self.plan()
        self.assertEqual(self.load.call_count, 6)
        self.source.unlink()
        self.assertEqual(self.invoke("run", pin)["completed"], 1)
        mid = self.invoke("run", pin, "--limit", 3)
        self.assertEqual((mid["completed"], mid["remaining"], mid["computed"]), (4, 14, 3))
        self.assertIsNone(mid["indexSha256"])
        self.assertFalse((self.path / "complete").exists())
        done = self.invoke("run", pin, "--limit", 18)
        self.assertEqual(done["status"], "BATCH_COMPLETE")
        self.assertEqual(done["computed"], 14)
        self.assertEqual(self.invoke("run", pin), dict(done, computed=0))
        self.assertEqual(self.calc.call_count, 18)
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 18)
        self.assertFalse((self.folder / "latest").exists())
        index = self.path / "complete" / "matrix.jsonl"
        before = snapshot(self.work)
        self.assertEqual(self.invoke("status", pin), dict(done, computed=0))
        self.assertEqual(compare(self.root, index, done["indexSha256"])["verifiedStudies"], 18)
        self.assertEqual(snapshot(self.work), before)

    def test_idempotent_plan_binds_settings_and_markets(self):
        pin = self.plan()
        self.source.write_bytes(json.dumps(self.ids, indent=2).encode("utf-16"))
        self.assertEqual(self.plan(), pin)
        self.assertNotEqual(self.plan(seed=8), pin)
        self.ids["ETH/USDT"] = "b" * 64
        self.source.write_bytes(compact(self.ids))
        self.assertNotEqual(self.plan(), pin)
        self.calc.assert_not_called()

    def test_bad_map_never_reaches_markets(self):
        self.source.write_bytes(b'{"x":1,"x":2}')
        self.invoke("plan", self.source, error="INVALID_INPUT")
        self.ids.pop("BTC/USDT")
        self.source.write_bytes(compact(self.ids))
        self.invoke("plan", self.source, error="SNAPSHOTS")
        self.load.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_missing_last_market_creates_no_plan(self):
        self.load.side_effect = [[], [], [], [], [], OSError("private path")]
        self.invoke("plan", self.source, error="MARKET_INVALID ADA/USDT")
        self.assertFalse(self.root.exists())

    def test_invalid_budget_or_pin_never_starts_calculation(self):
        pin = self.plan()
        for limit in (0, -1, 19):
            self.invoke("run", pin, "--limit", limit, error="LIMIT")
        self.invoke("run", "../bad", error="INVALID_INPUT")
        self.invoke("run", "a" * 64, error="INVALID_INPUT")
        self.calc.assert_not_called()

    def test_changed_batch_or_calculation_version_never_starts(self):
        pin = self.plan()
        with patch.object(lab, "FEE", lab.FEE + 1):
            self.invoke("run", pin, error="PLAN_VERSION")
        (self.path / "input" / "batch.json").write_bytes(b"{}")
        self.invoke("run", pin, error="BATCH_DIGEST")
        self.calc.assert_not_called()

    def test_interruption_after_second_report_only_repeats_uncommitted_work(self):
        pin = self.plan()
        publish = batch.publish

        def interrupted(path, content):
            if path == self.path / "parts" / "02":
                raise OSError("interrupted")
            publish(path, content)

        with patch.object(batch, "publish", side_effect=interrupted):
            self.invoke("run", pin, "--limit", 3, error="STUDY_FAILED BTC/USDT 4h")
        self.assertEqual(self.invoke("status", pin)["completed"], 1)
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 2)
        self.assertEqual(self.invoke("run", pin)["completed"], 2)
        self.assertEqual([c.args[1]["frame"] for c in self.calc.call_args_list], ["1h", "4h", "4h"])
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 2)

    def test_inconsistent_calculation_never_commits_a_checkpoint(self):
        pin = self.plan()
        self.calc.side_effect = lambda _, p: report(dict(p, seed=8))
        self.invoke("run", pin, error="STUDY_FAILED BTC/USDT 1h")
        self.assertFalse((self.folder / "studies").exists())
        self.assertEqual(self.invoke("status", pin)["completed"], 0)

    def test_published_index_detects_loss_of_last_checkpoint(self):
        pin = self.plan()
        self.invoke("run", pin, "--limit", 18)
        (self.path / "parts" / "18").rename(self.work / "lost")
        self.invoke("status", pin, error="INDEX_CONFLICT")
        self.invoke("run", pin, error="INDEX_CONFLICT")
        self.assertEqual(self.calc.call_count, 18)

    def space(self, free):
        return patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=free))

    def test_reserve_applies_before_planning_and_before_any_calculation(self):
        with self.space(0):
            self.invoke("plan", self.source, error="DISK_LIMIT")
        self.assertFalse((self.folder / "batches").exists())
        pin = self.plan()
        with patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "256"}):
            with self.space(256 * batch.storage.MIB + lab.LIMIT):
                self.invoke("run", pin, error="DISK_LIMIT BTC/USDT 1h")
        self.calc.assert_not_called()
        self.assertFalse((self.folder / "plans").exists())
        self.assertEqual(self.invoke("status", pin)["completed"], 0)

    def test_invalid_reserve_does_not_disable_readonly_status(self):
        pin = self.plan()
        self.invoke("run", pin)
        with patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "-1"}):
            self.invoke("run", pin, error="DISK_CONFIG BTC/USDT 4h")
            self.assertEqual(self.invoke("status", pin)["completed"], 1)
        self.assertEqual(self.calc.call_count, 1)

    def test_actual_disk_full_at_marker_is_recoverable(self):
        pin = self.plan()
        publish = batch.publish

        def full(path, files):
            if path.parent.name == "parts":
                raise OSError(errno.ENOSPC, "private path")
            publish(path, files)

        with patch.object(batch, "publish", side_effect=full):
            self.invoke("run", pin, error="DISK_LIMIT BTC/USDT 1h")
        self.assertEqual(self.invoke("status", pin)["completed"], 0)
        self.assertEqual(self.invoke("run", pin)["completed"], 1)
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 1)

    def test_disk_rechecked_after_calculation_before_report(self):
        pin = self.plan()
        with self.space(1024 * batch.storage.MIB) as disk:
            def consume(_, plan):
                disk.return_value.free = 0
                return report(plan)

            self.calc.side_effect = consume
            self.invoke("run", pin, error="DISK_LIMIT BTC/USDT 1h")
        self.assertFalse((self.folder / "studies").exists())
        self.assertEqual(self.invoke("status", pin)["completed"], 0)

    def test_full_volume_allows_completed_batch_and_defers_missing_index(self):
        pin = self.plan()
        done = self.invoke("run", pin, "--limit", 18)
        with self.space(0):
            self.assertEqual(self.invoke("run", pin), dict(done, computed=0))
            (self.path / "complete").rename(self.work / "saved")
            self.invoke("run", pin, error="DISK_LIMIT")
            status = self.invoke("status", pin)
            self.assertEqual((status["remaining"], status["indexSha256"]), (0, None))
        self.assertEqual(self.invoke("run", pin), dict(done, computed=0))
        self.assertEqual(self.calc.call_count, 18)

    def test_invalid_time_limit_performs_no_work(self):
        pin = self.plan()
        for seconds in (0, -1, 901):
            self.invoke("run", pin, "--seconds", seconds, error="TIME_CONFIG")
        self.calc.assert_not_called()
        self.assertFalse((self.folder / "plans").exists())

    def test_budget_is_shared_across_cells_and_resume_skips_successes(self):
        pin = self.plan()
        now = [100.0]
        budgets = []

        def worker(cmd, *, input, timeout, **kwargs):
            budgets.append(timeout)
            if len(budgets) == 2:
                raise subprocess.TimeoutExpired(cmd, timeout)
            now[0] += 3
            return subprocess.CompletedProcess(cmd, 0, compact(report(json.loads(input))))

        with (
            patch.object(batch.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(batch.subprocess, "run", side_effect=worker),
        ):
            self.invoke("run", pin, "--limit", 3, "--seconds", 5,
                        error="TIME_LIMIT BTC/USDT 4h")
        self.assertEqual(budgets, [5.0, 2.0])
        self.assertEqual(self.invoke("status", pin)["completed"], 1)
        result = self.invoke("run", pin)
        self.assertEqual((result["computed"], result["completed"]), (1, 2))
        self.assertEqual(self.calc.call_args.args[1]["frame"], "4h")

    def test_expired_before_first_study_never_starts_worker(self):
        pin = self.plan()
        with (
            patch.object(batch.time, "monotonic", side_effect=[100, 103]),
            patch.object(batch.subprocess, "run", side_effect=AssertionError),
        ):
            self.invoke("run", pin, "--seconds", 3, error="TIME_LIMIT BTC/USDT 1h")
        self.assertFalse((self.folder / "plans").exists())

    def test_late_worker_result_is_not_committed(self):
        pin = self.plan()
        with (
            patch.object(batch.time, "monotonic", side_effect=[15, 15, 15, 18]),
            patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}")),
        ):
            self.invoke("run", pin, "--seconds", 3, error="TIME_LIMIT BTC/USDT 1h")
        self.assertEqual(self.invoke("status", pin)["completed"], 0)

    def test_worker_failure_is_not_retried_without_deadline(self):
        pin = self.plan()
        for status, data in [(2, b"private path"), (0, b"{}"), (0, b"x" * (lab.LIMIT + 1))]:
            worker = subprocess.CompletedProcess([], status, data)
            with patch.object(batch.subprocess, "run", return_value=worker):
                self.invoke("run", pin, "--seconds", 900, error="STUDY_FAILED BTC/USDT 1h")
        self.calc.assert_not_called()
        self.assertFalse((self.folder / "studies").exists())

    def test_writer_lock_blocks_parallel_runs(self):
        pin = self.plan()
        with lab.locked(self.folder):
            self.invoke("run", pin, error="BUSY_OR_DENIED")
        self.calc.assert_not_called()
        self.assertEqual(self.invoke("run", pin)["completed"], 1)

    def test_gap_between_completed_cells_stops_before_new_work(self):
        pin = self.plan()
        self.invoke("run", pin, "--limit", 3)
        (self.path / "parts" / "02").rename(self.work / "missing")
        self.invoke("run", pin, error="GAP BTC/USDT 4h")
        self.assertEqual(self.calc.call_count, 3)

    def test_misplaced_report_cannot_replace_the_expected_cell(self):
        pin = self.plan()
        self.invoke("run", pin, "--limit", 2)
        first = self.path / "parts" / "01" / "digest"
        first.write_bytes((first.parent.parent / "02" / "digest").read_bytes())
        self.invoke("run", pin, error="CHECKPOINT_INVALID BTC/USDT 1h")
        self.assertEqual(self.calc.call_count, 2)

    def test_damaged_report_or_plan_cannot_be_skipped(self):
        pin = self.plan()
        self.invoke("run", pin)
        for group, filename in (("plans", "plan.json"), ("studies", "report.json")):
            path = next((self.folder / group).iterdir()) / filename
            raw = path.read_bytes()
            path.write_bytes(b"{}")
            self.invoke("run", pin, error="CHECKPOINT_INVALID BTC/USDT 1h")
            path.write_bytes(raw)
        self.assertEqual(self.calc.call_count, 1)

    def test_recover_before_final_index_and_never_overwrite_divergent_output(self):
        pin = self.plan()
        self.invoke("run", pin, "--limit", 18)
        complete = self.path / "complete"
        complete.rename(self.work / "original")
        status = self.invoke("status", pin)
        self.assertEqual((status["status"], status["remaining"]), ("BATCH_PENDING", 0))
        self.assertEqual(self.invoke("run", pin)["computed"], 0)
        index = complete / "matrix.jsonl"
        self.assertEqual(index.read_bytes(), (self.work / "original" / "matrix.jsonl").read_bytes())
        index.write_bytes(b"corrupt")
        self.invoke("run", pin, error="INDEX_CONFLICT")
        self.assertEqual(index.read_bytes(), b"corrupt")
        self.assertEqual(self.calc.call_count, 18)


class TimedWorkerTests(unittest.TestCase):
    def test_subprocess_repeats_a_real_daily_calculation_without_publishing(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with patch.object(market, "_get", side_effect=fixture):
            digest = market.sync(root, SYMBOL)
        plan = lab.plan(SYMBOL, "1d", digest, 7, 4, 2)
        expected = compact(lab.evaluate(root, plan))
        before = snapshot(root)
        result = batch.timed_evaluation(root, compact(plan), time.monotonic() + 90)
        self.assertEqual(compact(result), expected)
        self.assertEqual(snapshot(root), before)

    def test_worker_refuses_different_fee_on_an_available_market(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with patch.object(market, "_get", side_effect=fixture):
            digest = market.sync(root, SYMBOL)
        before = snapshot(root)
        plan = lab.plan(SYMBOL, "1d", digest, 7, 4, 2)
        plan["feeBps"] += 1
        with self.assertRaisesRegex(ValueError, "WORKER_FAILED"):
            batch.timed_evaluation(root, compact(plan), time.monotonic() + 90)
        self.assertEqual(snapshot(root), before)


if __name__ == "__main__":
    unittest.main()
