"""Exercise the recovery CLI with real files and deterministic study outcomes."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import intraday as lab
import intraday_batch as batch
import intraday_recovery as recovery
from search_checkpoint import compact
from test_intraday_batch import BatchFixture, synthetic
from test_verify_evolution_matrix import snapshot
from verify_intraday_matrix import compare
from vision import sha


class IntradayRecoveryTests(BatchFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.pin = self.prepare()
        self.kit = self.work / "recovery kit"
        self.copy = self.work / "restored series"
        self.empty = self.invoke("status", self.pin)
        self.mark = self.empty["progressSha256"]

    def advance(self, limit):
        result = self.invoke("run", self.pin, "--limit", limit)
        self.mark = result["progressSha256"]
        self.calc.reset_mock()
        return result

    def command(self, action, *, source=None, target=None, mark=None, seconds=None, error=None):
        packing = action == "pack"
        source = source or (self.root if packing else self.kit)
        target = target or (self.kit if packing else self.copy)
        args = ["--root", str(source), action, self.pin, str(target), "--expect",
                self.mark if mark is None else mark]
        if seconds is not None:
            args.extend(["--seconds", str(seconds)])
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = recovery.main(args)
        self.assertEqual(list(self.work.glob(".intraday-*")), [])
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()),
                             (2, "", "INTRADAY_RECOVERY_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def test_partial_series_rebuilt_without_source_or_backup_at_resume(self):
        first = self.advance(2)
        (self.folder / "cache").mkdir()
        (self.folder / "cache" / "unrelated").write_bytes(b"not part of this study")
        (self.folder / "latest").write_bytes(b"also unrelated")
        before = snapshot(self.root)
        packed = self.command("pack")
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(packed["status"], "INTRADAY_PACKED")
        self.assertEqual((packed["files"], packed["verifiedStudies"]), (25, 0))
        self.assertEqual({p.name for p in self.kit.iterdir()}, set(self.full) | {"batch.json", "index.json"})
        self.assertEqual(sum(p.stat().st_size for p in self.kit.iterdir()), packed["bytes"])
        self.calc.assert_not_called()
        self.root.rename(self.work / "detached")
        kit = snapshot(self.kit)
        recovered = self.command("restore")
        self.assertEqual(recovered["status"], "INTRADAY_RESTORED")
        self.assertFalse(recovered["accepted"])
        self.assertEqual((recovered["verifiedStudies"], recovered["nextFrame"]), (2, "30m"))
        self.assertEqual(snapshot(self.kit), kit)
        self.assertEqual(batch.resume(self.copy, self.pin), dict(first, computed=0))
        for path, (_, digest) in snapshot(self.copy).items():
            self.assertEqual(before[path][1], digest)
        self.kit.rename(self.work / "offline")
        done = batch.resume(self.copy, self.pin, 6, expected=self.mark)
        self.assertEqual(done["computed"], 4)
        self.assertEqual(batch.resume(self.copy, self.pin, 6), dict(done, computed=0))
        self.assertEqual([call.args[1]["frame"] for call in self.calc.call_args_list], list(lab.FRAMES))
        self.assertFalse(self.root.exists() or self.kit.exists())

    def test_empty_batch_needs_no_reports_or_evaluations(self):
        self.command("pack")
        self.assertEqual((self.kit / "index.json").read_bytes(), b"{}")
        self.assertEqual(self.command("restore")["verifiedStudies"], 0)
        self.assertEqual(batch.resume(self.copy, self.pin), self.empty)
        self.assertFalse((self.copy / "intraday" / "studies").exists())
        self.calc.assert_not_called()

    def test_complete_recovery_has_identical_final_index_for_verifier(self):
        done = self.advance(6)
        self.command("pack")
        self.root.rename(self.work / "unavailable")
        result = self.command("restore")
        self.assertEqual((result["verifiedStudies"], result["remaining"]), (6, 0))
        path = self.copy / "intraday" / "batches" / self.pin / "steps" / "06" / "index.json"
        self.assertEqual(sha(path.read_bytes()), done["indexSha256"])
        self.assertEqual(compare(self.copy, path, done["indexSha256"])["pairedWindows"], 18)

    def test_exact_receipt_required_for_pack_and_restore(self):
        early = self.advance(1)["progressSha256"]
        self.advance(1)
        self.command("pack", mark=early, error="PROGRESS_MISMATCH")
        self.assertFalse(self.kit.exists())
        self.command("pack")
        self.command("restore", mark=early, error="PROGRESS_MISMATCH")
        self.command("restore", mark="", error="INVALID_INPUT")
        self.assertFalse(self.copy.exists())
        self.calc.assert_not_called()

    def test_broken_future_and_committed_inputs_block_pack(self):
        self.advance(1)
        proof = self.source / "BTCUSDT-5m-2020-02.zip.CHECKSUM"
        old = proof.rename(self.work / "missing")
        self.command("pack", error="ARCHIVE_INVALID 1d 2020-02")
        old.rename(proof)
        next((self.folder / "plans").glob("*/plan.json")).unlink()
        self.command("pack", error="CHECKPOINT_INVALID 5m")
        self.assertFalse(self.kit.exists())
        self.calc.assert_not_called()

    def test_torn_or_noncanonical_index_never_starts_replay(self):
        self.advance(2)
        self.command("pack")
        index = self.kit / "index.json"
        value = b'"' + b"1" * 64 + b'"'
        for raw in (b"[]", b"{", b'{"1d":' + value + b"}", b'{"5m":' + value + b',"5m":' + value + b"}",
                    b"{} ", compact({"5m": "../bad"}), compact(dict.fromkeys([*lab.FRAMES, "extra"], "d" * 64))):
            index.write_bytes(raw)
            self.command("restore", error="INDEX_INVALID")
        index.write_bytes(compact({"5m": "1" * 64}))
        self.command("restore", error="PROGRESS_MISMATCH")
        self.calc.assert_not_called()
        self.assertFalse(self.copy.exists())

    def test_changed_plan_or_calculation_code_fails_before_replay(self):
        self.advance(1)
        self.command("pack")
        with patch.object(lab, "SCHEMA", "different"):
            self.command("restore", error="PLAN_VERSION")
        (self.kit / "batch.json").write_bytes(b"{}")
        self.command("restore", error="BATCH_DIGEST")
        self.calc.assert_not_called()

    def test_damaged_daily_inputs_cannot_fall_back_to_source(self):
        self.advance(1)
        self.command("pack")
        (self.kit / "BTCUSDT-5m-2020-02.zip").write_bytes(b"changed")
        self.command("restore", error="SOURCE_INVALID")
        (self.kit / "manifest.json").write_bytes(b"{}")
        self.command("restore", error="MANIFEST_DIGEST 1d")
        self.assertFalse(self.copy.exists())
        self.calc.assert_not_called()

    def test_first_different_result_stops_without_partial_directory(self):
        self.advance(4)
        self.command("pack")
        before = snapshot(self.work)

        def drift(root, plan):
            result = synthetic(root, plan)
            if plan["frame"] == "15m":
                result["summary"]["changed"] = True
            return result

        self.calc.side_effect = drift
        self.command("restore", error="REPLAY_MISMATCH 15m")
        self.assertEqual(self.calc.call_count, 2)
        self.assertEqual(snapshot(self.work), before)

    def test_progress_change_during_pack_prevents_publication(self):
        self.advance(1)
        with patch.object(batch, "resume", return_value=self.empty):
            self.command("pack", error="CHECKPOINT_CHANGED")
        self.assertFalse(self.kit.exists())
        self.calc.assert_not_called()

    def test_staged_bytes_and_membership_checked_after_checkpoint(self):
        self.advance(1)
        resume = batch.resume

        for name in ("manifest.json", "extra"):
            def drift(*args, **kwargs):
                state = resume(*args, **kwargs)
                staged = next(self.work.glob(".intraday-*/copy"))
                (staged / name).write_bytes(b"{}")
                return state

            with self.subTest(name=name), patch.object(batch, "resume", side_effect=drift):
                target = self.work / ("packed-" + name)
                self.command("pack", target=target, error="COPY_MISMATCH")
                self.assertFalse(target.exists())

    def test_input_archive_removed_during_pack(self):
        resume = batch.resume

        def drift(*args, **kwargs):
            state = resume(*args, **kwargs)
            (self.source / "BTCUSDT-5m-2020-02.zip").unlink()
            return state

        with patch.object(batch, "resume", side_effect=drift):
            self.command("pack", error="COPY_MISMATCH")
        self.assertFalse(self.kit.exists())

    def test_restore_rechecks_original_kit_after_last_calculation(self):
        self.advance(1)
        self.command("pack")
        for name in ("index.json", "batch.json", "BTCUSDT-5m-2020-02.zip.CHECKSUM"):
            path = self.kit / name
            original = path.read_bytes()

            def drift(root, plan):
                result = synthetic(root, plan)
                path.write_bytes(b"!" * len(original))
                return result

            with self.subTest(name=name):
                self.calc.side_effect = drift
                target = self.work / ("restored-" + name)
                try:
                    self.command("restore", target=target, error="COPY_MISMATCH")
                    self.assertFalse(target.exists())
                finally:
                    path.write_bytes(original)

    def test_denied_publication_never_reports_invalid_input_or_a_path(self):
        with patch.object(recovery, "publish_new", side_effect=PermissionError(errno.EACCES, "private")):
            self.command("pack", error="COPY_ACCESS")
        self.assertFalse(self.kit.exists())

    def test_existing_or_nested_target_is_preserved(self):
        existing = self.work / "used"
        existing.mkdir()
        (existing / "keep").write_text("unchanged")
        self.command("pack")
        before = snapshot(self.work)
        for action, source in (("pack", self.root), ("restore", self.kit)):
            for target in (existing, existing / "keep", source / "nested", source / ".."):
                self.command(action, target=target, error="COPY_TARGET")
        self.assertEqual(snapshot(self.work), before)

    def test_concurrent_empty_destination_wins_for_both_actions(self):
        original = recovery.publish_new

        def race(staged, target, reason):
            target.mkdir()
            original(staged, target, reason)

        for action in ("pack", "restore"):
            target = self.work / ("racing " + action)
            if action == "restore":
                self.command("pack")
            with patch.object(recovery, "publish_new", side_effect=race):
                self.command(action, target=target, error="COPY_TARGET")
            self.assertEqual(list(target.iterdir()), [])

    def test_reserve_and_disk_full_fail_without_leaving_files(self):
        self.advance(1)
        with patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.command("pack", error="DISK_LIMIT")
        self.assertFalse(self.kit.exists())
        self.command("pack")
        with patch.object(batch.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.command("restore", error="DISK_LIMIT")
        with patch.object(batch, "publish", side_effect=OSError(errno.ENOSPC, "private")):
            self.command("restore", error="DISK_LIMIT")
        self.assertFalse(self.copy.exists())
        self.calc.assert_not_called()

    def test_timeout_removes_staging_and_keeps_recovery_kit(self):
        self.advance(2)
        self.command("pack")
        before = snapshot(self.work)
        for seconds in (0, 901):
            self.command("restore", seconds=seconds, error="TIME_CONFIG")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("private", 2)):
            self.command("restore", seconds=90, error="TIME_LIMIT 5m")
        self.assertEqual(snapshot(self.work), before)
        self.calc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
