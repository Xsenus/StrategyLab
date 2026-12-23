"""Restore reports from simulated inputs with the original detail files missing."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
from recover_report import restore, verify_restored  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from research import NIGHT  # noqa: E402
from search import FIXED, search  # noqa: E402

SMALL = dict(mode="explore", symbol="BTC", family="sma", min=20, max=20, step=1)


class RestoreReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.backup = cls.root / "backup"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.dev = dataset.sync(cls.backup)
            cls.validation = dataset.sync(cls.backup / "validation", validation=True)
        for directory in (cls.backup, cls.backup / "validation"):
            (directory / "latest").write_text("wrong", encoding="ascii")

    def test_rebuild_detail_files_including_night_exclusions_and_bootstrap(self):
        # This test removes detail files. Keep the shared source intact.
        backup = self.root / "no-details"
        shutil.copytree(self.backup, backup, ignore=shutil.ignore_patterns("search"))
        for spec in (SMALL, dict(NIGHT, day="2026-02-01"), FIXED):
            with self.subTest(mode=spec["mode"]), patch.object(
                    vision.Client, "get", side_effect=AssertionError("network")):
                out = self.root / spec["mode"]
                version = self.validation if spec == FIXED else self.dev
                previous = ["BTC-sma-and-momentum-25"] if spec["mode"] == "research" else []
                key = search(backup, spec, version, previous=previous)
                report = Path("search") / key
                original = {x.name: x.read_bytes() for x in (backup / report).iterdir()}
                for name in set(original) - {"summary.json"}:
                    (backup / report / name).unlink()
                result = restore(backup, key, out)
                self.assertEqual((result["status"], result["digest"]), ("RESTORED", key))
                self.assertEqual(verify_restored(out, key), dict(result, status="VERIFIED"))
                self.assertEqual(dataset.read_dataset(out / "validation" if spec == FIXED else out,
                                                      version, validation=spec == FIXED).keys(),
                                 set(vision.SYMBOLS))
                self.assertEqual({x.name: x.read_bytes() for x in (out / report).iterdir()}, original)
                self.assertEqual(list((backup / report).iterdir()),
                                 [backup / report / "summary.json"])
                self.assertFalse((out / "latest").exists())
                self.assertFalse((out / "validation/latest").exists())
                if spec == FIXED:
                    bootstrap = out / report / "bootstrap.json"
                    bootstrap.write_bytes(bootstrap.read_bytes() + b"bad")
                    with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                        verify_restored(out, key)
                with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
                    restore(backup, key, out)

    def test_damage_during_export_never_reports_restored(self):
        key = search(self.backup, SMALL, self.dev)
        copy = shutil.copytree
        for index, pattern in enumerate(("versions/*/quality.json", "versions/*/manifest.json",
                                         "snapshots/*/manifest.json", "snapshots/*/source.csv",
                                         "snapshots/*/bars.csv", "search/*/summary.json",
                                         "search/*/BTC-sma-20.json")):
            out = self.root / f"corrupted-{index}"

            def damage(src, dest, *args, **kwargs):
                result = copy(src, dest, *args, **kwargs)
                if Path(dest).parts[-2:] == ("search", key):
                    self.assertFalse(out.exists())
                    file = next(Path(dest).parents[1].glob(pattern))
                    file.write_bytes(file.read_bytes() + b"bad")
                return result

            with self.subTest(pattern=pattern), patch("recover_report.shutil.copytree", damage):
                with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                    restore(self.backup, key, out)
            self.assertFalse(out.exists())
            self.assertFalse(list(self.root.glob(".restore-*")))

    def test_interrupted_copy_leaves_same_path_ready_for_retry(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "retry"
        copy = shutil.copytree

        def interrupt(src, dest, *args, **kwargs):
            if Path(dest).name == "snapshots":
                Path(dest).mkdir()
                (Path(dest) / "partial").write_bytes(b"unfinished")
                raise OSError("copy interrupted")
            return copy(src, dest, *args, **kwargs)

        with patch("recover_report.shutil.copytree", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            restore(self.backup, key, out)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob(".restore-*")))
        self.assertEqual(restore(self.backup, key, out)["status"], "RESTORED")
        self.assertEqual(verify_restored(out, key)["status"], "VERIFIED")

    def test_publication_race_preserves_first_complete_copy(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "shared"
        barrier = Barrier(2, timeout=30)

        def ready(stage, digest):
            result = verify_restored(stage, digest)
            barrier.wait()
            return result

        def publish():
            try:
                return restore(self.backup, key, out)["status"]
            except vision.DataError as error:
                return str(error)

        with patch("recover_report.verify_restored", ready), ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(publish) for _ in range(2)]
            self.assertCountEqual([task.result() for task in tasks], ["RESTORED", "DESTINATION"])
        self.assertEqual(verify_restored(out, key)["variants"], 1)
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_reservation_at_the_last_publication_step_is_preserved(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "reserved-at-publication"
        reserved = []

        def reserve(stage, path, conflict):
            path.mkdir()
            reserved.append(path.stat())
            publish_new(stage, path, conflict)

        with patch("recover_report.publish_new", reserve), self.assertRaisesRegex(
                vision.DataError, "DESTINATION"):
            restore(self.backup, key, out)
        self.assertEqual(reserved[0].st_ino, out.stat().st_ino)
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_existing_destination_created_during_replay_is_never_replaced(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "reserved"

        def reserve(stage, digest):
            result = verify_restored(stage, digest)
            out.mkdir()
            return result

        with patch("recover_report.verify_restored", reserve), self.assertRaisesRegex(
                vision.DataError, "DESTINATION"):
            restore(self.backup, key, out)
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_verify_moved_export_read_only_and_cli_failures(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "original"
        result = restore(self.backup, key, out)
        moved = out.rename(self.root / "moved")

        def inventory():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in moved.rglob("*") if p.is_file()}

        def run(*extra):
            return subprocess.run([sys.executable, "-B", str(Path(__file__).resolve().parents[1] /
                                   "checks/recover_report.py"), "--digest", key, "--verify-restored",
                                   str(moved), *extra], capture_output=True, timeout=30)

        before = inventory()
        with patch("recover_report.search", side_effect=AssertionError("unexpected replay")):
            self.assertEqual(verify_restored(moved, key), dict(result, status="VERIFIED"))
        checked = run()
        self.assertEqual((checked.returncode, checked.stderr), (0, b""))
        self.assertEqual(json.loads(checked.stdout), dict(result, status="VERIFIED"))
        self.assertEqual(inventory(), before)
        self.assertEqual(run("--destination", str(out)).returncode, 2)
        self.assertFalse(out.exists())
        extra = moved / "latest"
        extra.write_bytes(b"unexpected")
        denied = run()
        self.assertEqual((denied.returncode, denied.stdout), (3, b""))
        self.assertEqual(json.loads(denied.stderr)["error"], "RESTORE_CONTENTS")
        extra.unlink()
        (moved / "search" / key / "BTC-sma-20.json").unlink()
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS"):
            verify_restored(moved, key)
        missing = self.root / "missing"
        with self.assertRaises(FileNotFoundError):
            verify_restored(missing, key)
        self.assertFalse(missing.exists())

    def test_digest_errors_identify_the_exact_snapshot_in_both_cli_modes(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "private-directory"
        restore(self.backup, key, out)
        destination = self.root / "no-publication"
        tool = Path(__file__).resolve().parents[1] / "checks/recover_report.py"
        bars = sorted(out.glob("snapshots/*/bars.csv"))
        self.assertEqual(len(bars), 2)
        for file in bars:
            original = file.read_bytes()
            try:
                file.write_bytes(original + b"PRIVATE")
                for args in (["--verify-restored", out], ["--backup", out, "--destination", destination]):
                    run = subprocess.run([sys.executable, "-B", tool, "--digest", key, *args],
                                         capture_output=True, timeout=30)
                    self.assertEqual((run.returncode, run.stdout), (3, b""))
                    self.assertEqual(json.loads(run.stderr), {
                        "error": "DIGEST_MISMATCH bars.csv", "member": file.relative_to(out).as_posix()})
                    self.assertEqual(file.read_bytes(), original + b"PRIVATE")
                    self.assertFalse(destination.exists())
                    self.assertFalse(list(self.root.glob(".restore-*")))
            finally:
                file.write_bytes(original)
        self.assertEqual(verify_restored(out, key)["status"], "VERIFIED")

    def test_missing_extra_and_wrong_kind_never_echo_unknown_names(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "layout"
        restore(self.backup, key, out)
        folder = Path("search") / key
        extra = out / folder / "private-name"
        extra.write_bytes(b"private contents")
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, folder.as_posix())
        missing = folder / "BTC-sma-20.json"
        (out / missing).unlink()
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, missing.as_posix())
        extra.unlink()
        (out / missing).mkdir()
        with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, missing.as_posix())

    def test_reparse_point_is_rejected_before_descending_into_the_backup(self):
        key = search(self.backup, SMALL, self.dev)
        suspect = self.backup / "search" / key
        lstat = Path.lstat

        def inspect(path):
            if path == suspect:
                return SimpleNamespace(st_mode=lstat(path).st_mode, st_file_attributes=0x400)
            if suspect in path.parents:
                self.fail("descended into a reparse point")
            return lstat(path)

        with patch.object(Path, "lstat", inspect), patch("recover_report.verified", side_effect=AssertionError):
            with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                verify_restored(self.backup, key)
        self.assertEqual(error.exception.member, "search/" + key)

    @unittest.skipIf(sys.platform == "win32", "Unix symlink and FIFO")
    def test_link_inside_backup_and_fifo_are_rejected_before_reading(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "special"
        restore(self.backup, key, out)
        real = out / "search"
        saved = real.rename(out / "still-inside")
        real.symlink_to(saved, target_is_directory=True)
        destination = self.root / "linked"
        with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
            restore(out, key, destination)
        self.assertEqual(error.exception.member, "search")
        self.assertFalse(destination.exists())
        real.unlink()
        saved.rename(real)
        summary = real / key / "summary.json"
        summary.unlink()
        os.mkfifo(summary)
        with patch("recover_report.verified", side_effect=AssertionError):
            with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                verify_restored(out, key)
        self.assertEqual(error.exception.member, summary.relative_to(out).as_posix())

    def test_bad_id_or_path_cannot_publish(self):
        with self.assertRaisesRegex(vision.DataError, "INVALID_ID"):
            restore(self.backup, "../latest", self.root / "bad")
        with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
            restore(self.backup, "b" * 64, self.backup / "overwrite")

    def test_input_damage_or_changed_environment_does_not_publish(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "absent"
        with patch("search.np.__version__", "different"):
            with self.assertRaisesRegex(vision.DataError, "REPLAY_ENVIRONMENT_CHANGED"):
                restore(self.backup, key, out)
        self.assertFalse(out.exists())
        for path in (self.backup / "search" / key / "summary.json",
                     next((self.backup / "snapshots").glob("*/bars.csv"))):
            original = path.read_bytes()
            try:
                path.write_bytes(original + b"bad")
                with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                    restore(self.backup, key, out)
            finally:
                path.write_bytes(original)
            self.assertFalse(out.exists())
