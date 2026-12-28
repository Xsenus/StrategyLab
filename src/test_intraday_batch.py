"""Offline intraday batch with real manifests, publication, resume and index replay."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import intraday as lab
import intraday_batch as batch
import intraday_market as market
from search_checkpoint import compact
from test_verify_evolution_matrix import snapshot
from test_verify_intraday_matrix import report
from verify_intraday_matrix import compare
from vision import sha


def synthetic(_, plan):
    return dict(report(plan), summary={})


class BatchFixture:
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / "local study"
        self.folder = self.root / "intraday"
        self.enterContext(patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "1"}))
        for module, name in ((market, "_get"), (lab, "sync"), (lab, "run"), (lab, "replace")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))
        self.calc = self.enterContext(patch.object(lab, "evaluate", side_effect=synthetic))
        self.enterContext(patch.object(market, "_decode", return_value=(0, [(1, 2, 1, 1, 1, False)])))

        def read(month, name):
            raw = month.encode()
            return raw, f"{sha(raw)}  {name}\n".encode()

        self.full, self.short = [
            market._collect("BTC/USDT", start, "2020-12", read)[0]
            for start in ("2020-02", "2020-07")
        ]
        self.daily = sha(self.full["manifest.json"])
        self.source = self.folder / "markets" / self.daily
        lab.publish(self.source, self.full)
        self.args = ("plan", self.daily, "--population", 4, "--generations", 2)

    def invoke(self, *args, error=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = batch.main(["--root", str(self.root), *map(str, args)])
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()),
                             (2, "", "INTRADAY_BATCH_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def prepare(self):
        result = self.invoke(*self.args)
        self.assertEqual(result["status"], "INTRADAY_BATCH_PLANNED")
        self.assertEqual(result["dailySnapshot"], self.daily)
        self.assertEqual(result["shortSnapshot"], sha(self.short["manifest.json"]))
        self.assertEqual((result["studies"], result["evaluationsPerArm"]), (6, 252))
        pin = result["batchSha256"]
        self.path = self.folder / "batches" / pin
        return pin


class IntradayBatchTests(BatchFixture, unittest.TestCase):
    def test_one_snapshot_to_verified_index_without_latest_or_cache(self):
        before = snapshot(self.source)
        pin = self.prepare()
        self.calc.assert_not_called()
        start = self.invoke("status", pin)
        self.assertEqual((start["completed"], start["nextFrame"]), (0, "5m"))
        first = self.invoke("run", pin, "--limit", 2, "--expect", start["progressSha256"])
        self.assertEqual((first["computed"], first["remaining"], first["nextFrame"]), (2, 4, "30m"))
        self.assertIsNone(first["indexSha256"])
        self.assertEqual(self.prepare(), pin)
        done = self.invoke("run", pin, "--limit", 6, "--expect", first["progressSha256"])
        self.assertEqual(done["status"], "INTRADAY_BATCH_COMPLETE")
        self.assertFalse(done["accepted"])
        self.assertEqual((done["computed"], done["remaining"], done["nextFrame"]), (4, 0, None))
        self.assertEqual(self.invoke("run", pin, "--expect", first["progressSha256"]), dict(done, computed=0))
        self.assertEqual([c.args[1]["frame"] for c in self.calc.call_args_list], list(lab.FRAMES))
        index = self.path / "steps" / "06" / "index.json"
        verified = compare(self.root, index, done["indexSha256"])
        self.assertEqual((verified["verifiedStudies"], verified["pairedWindows"]), (6, 18))
        self.assertEqual(snapshot(self.source), before)
        self.assertFalse((self.folder / "cache").exists())
        self.assertFalse((self.folder / "latest").exists())

    def test_wrong_range_or_manifest_rejected_before_publication(self):
        raw = self.short["manifest.json"]
        lab.publish(self.folder / "markets" / sha(raw), self.short)
        self.invoke("plan", sha(raw), error="MARKET_SCOPE 1d")
        (self.source / "manifest.json").write_bytes(b"{}")
        self.invoke(*self.args, error="MANIFEST_DIGEST 1d")
        self.assertFalse((self.folder / "batches").exists())

    def test_failed_validation_cannot_leave_short_snapshot_or_batch(self):
        (self.source / "BTCUSDT-5m-2020-02.zip").write_bytes(b"changed")
        before = snapshot(self.root)
        self.invoke(*self.args, error="SOURCE_INVALID")
        self.assertEqual(snapshot(self.root), before)

    def test_no_space_cannot_create_output_or_start_work(self):
        before = snapshot(self.root)
        with patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.invoke(*self.args, error="DISK_LIMIT")
        self.assertEqual(snapshot(self.root), before)
        pin = self.prepare()
        with patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertEqual(self.prepare(), pin)
            self.invoke("run", pin, error="DISK_LIMIT 5m")
            self.assertEqual(self.invoke("status", pin)["completed"], 0)
        self.assertFalse((self.folder / "plans").exists())
        self.calc.assert_not_called()

    def test_lost_last_step_detected_by_receipt_on_both_paths(self):
        pin = self.prepare()
        first = self.invoke("run", pin, "--limit", 2)
        (self.path / "steps" / "02").rename(self.work / "missing")
        before = snapshot(self.root)
        self.calc.reset_mock()
        for cmd in ("status", "run"):
            self.invoke(cmd, pin, "--expect", first["progressSha256"], error="PROGRESS_MISMATCH")
        self.assertEqual(snapshot(self.root), before)
        self.calc.assert_not_called()

    def test_changed_seed_cannot_reuse_receipt_or_results(self):
        pin = self.prepare()
        mark = self.invoke("status", pin)["progressSha256"]
        other = self.invoke(*self.args, "--seed", 7)["batchSha256"]
        self.assertNotEqual(other, pin)
        self.invoke("run", other, "--expect", mark, error="PROGRESS_MISMATCH")
        self.invoke("run", pin, "--expect", "", error="INVALID_INPUT")
        self.calc.assert_not_called()

    def test_hole_and_rewritten_prefix_fail_before_work(self):
        pin = self.prepare()
        self.invoke("run", pin, "--limit", 3)
        self.calc.reset_mock()
        folder = self.path / "steps"
        old = (folder / "02").rename(self.work / "missing")
        self.invoke("run", pin, error="GAP 15m")
        old.rename(folder / "02")
        last = folder / "03" / "index.json"
        data = json.loads(last.read_bytes())
        last.write_bytes(compact(dict(data, **{"5m": "b" * 64})))
        self.invoke("run", pin, error="CHECKPOINT_INVALID 30m")
        self.calc.assert_not_called()

    def test_damaged_report_or_plan_cannot_be_skipped(self):
        pin = self.prepare()
        self.invoke("run", pin)
        self.calc.reset_mock()
        path = next((self.folder / "studies").glob("*/report.json"))
        raw = path.read_bytes()
        path.write_bytes(b"{}")
        self.invoke("status", pin, error="CHECKPOINT_INVALID 5m")
        path.write_bytes(raw)
        next((self.folder / "plans").glob("*/plan.json")).unlink()
        self.invoke("run", pin, error="CHECKPOINT_INVALID 5m")
        self.calc.assert_not_called()

    def test_future_daily_proof_required_before_first_study(self):
        pin = self.prepare()
        (self.source / "BTCUSDT-5m-2020-02.zip.CHECKSUM").unlink()
        self.invoke("run", pin, error="ARCHIVE_INVALID 1d 2020-02")
        self.calc.assert_not_called()

    def test_missing_last_commit_retries_only_the_last_frame(self):
        pin = self.prepare()
        publish = batch.publish

        def interrupted(path, files):
            if path == self.path / "steps" / "06":
                raise OSError(errno.ENOSPC, "private path")
            publish(path, files)

        with patch.object(batch, "publish", side_effect=interrupted):
            self.invoke("run", pin, "--limit", 6, error="DISK_LIMIT")
        state = self.invoke("status", pin)
        self.assertEqual((state["completed"], state["nextFrame"], state["indexSha256"]), (5, "1d", None))
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 6)
        self.calc.reset_mock()
        done = self.invoke("run", pin, "--limit", 6)
        self.assertEqual((done["completed"], done["computed"]), (6, 1))
        self.assertEqual(self.calc.call_args.args[1]["frame"], "1d")
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 6)

    def test_no_writer_needed_for_status_and_lock_is_shared_with_single_run(self):
        pin = self.prepare()
        before = snapshot(self.root)
        with lab.locked(self.folder / "locks" / "BTC"):
            self.assertEqual(self.invoke("status", pin)["nextFrame"], "5m")
            self.invoke("run", pin, error="BUSY_OR_DENIED")
        self.assertEqual(snapshot(self.root), before)
        self.calc.assert_not_called()

    def test_invalid_budget_or_plan_version_never_starts_search(self):
        pin = self.prepare()
        for option, value, reason in (("--limit", 0, "LIMIT"), ("--limit", 7, "LIMIT"),
                                      ("--seconds", 0, "TIME_CONFIG"), ("--seconds", 901, "TIME_CONFIG")):
            self.invoke("run", pin, option, value, error=reason)
        with patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "-1"}):
            self.invoke("run", pin, error="DISK_CONFIG")
        with patch.object(lab, "SCHEMA", "changed"):
            self.invoke("run", pin, error="PLAN_VERSION")
        (self.path / "input" / "batch.json").write_bytes(b"{}")
        self.invoke("run", pin, error="BATCH_DIGEST")
        self.calc.assert_not_called()

    def test_timeout_budget_does_not_restart_or_commit_late_output(self):
        pin = self.prepare()

        def run(*_, **kwargs):
            result = synthetic(None, json.loads(kwargs["input"]))
            return SimpleNamespace(returncode=0, stdout=compact(result))

        with patch.object(batch, "time") as clock, patch.object(subprocess, "run", side_effect=run) as worker:
            clock.monotonic.side_effect = [100, 100, 101, 106, 106, 107, 111]
            self.invoke("run", pin, "--limit", 3, "--seconds", 10, error="TIME_LIMIT 15m")
        self.assertEqual([c.kwargs["timeout"] for c in worker.call_args_list], [9, 3])
        self.assertEqual(self.invoke("status", pin)["completed"], 1)
        self.assertEqual(len(list((self.folder / "studies").iterdir())), 1)
        self.assertEqual(self.invoke("run", pin)["nextFrame"], "30m")

    def test_real_worker_rejects_noncanonical_plan_and_bad_archive_without_writes(self):
        pin = self.prepare()
        plan = batch.read_plans(self.path, pin)["5m"]
        before = snapshot(self.root)
        worker = Path(batch.__file__).with_name("intraday_batch_worker.py")
        for raw in (compact(dict(plan, extra=True)), compact(plan), b"x" * 4097):
            child = subprocess.run(
                [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(worker), str(self.root)],
                input=raw, capture_output=True, timeout=30,
            )
            self.assertEqual((child.returncode, child.stdout, child.stderr), (2, b"", b""))
        self.assertEqual(snapshot(self.root), before)

    def test_mismatched_or_oversized_result_cannot_advance_batch(self):
        pin = self.prepare()
        self.calc.side_effect = lambda _, p: synthetic(None, dict(p, seed=7))
        self.invoke("run", pin, error="STUDY_FAILED 5m")
        self.calc.side_effect = lambda _, p: dict(synthetic(None, p), extra="x" * lab.LIMIT)
        self.invoke("run", pin, error="STUDY_FAILED 5m")
        self.assertEqual(self.invoke("status", pin)["completed"], 0)
        self.assertFalse((self.folder / "studies").exists())

    def test_worker_timeout_and_failure_do_not_publish_any_report(self):
        pin = self.prepare()
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("private", 2)):
            self.invoke("run", pin, "--seconds", 2, error="TIME_LIMIT 5m")
        with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout=b"")):
            self.invoke("run", pin, "--seconds", 2, error="STUDY_FAILED 5m")
        self.assertFalse((self.folder / "studies").exists())
        self.assertEqual(self.invoke("status", pin)["completed"], 0)


if __name__ == "__main__":
    unittest.main()
