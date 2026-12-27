"""Synthetic file checks. Never create a marker or receipt in the installation."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
import night_handoff as handoff  # noqa: E402

DAY = "2020-02-29"
RECEIPT = "2e63f09c-3a2b-3fa0-ed8c-610612d605d8.json"


class NightHandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs = self.root / "runs"
        self.marker = self.runs / "night-handoff" / f"{DAY}.ready"
        self.receipt = self.runs / "night-origin" / "strategylab_dev" / RECEIPT
        self.enterContext(patch.object(handoff, "ROOT", self.root))

    def check(self, marker, receipt):
        clear = marker == "EMPTY" and receipt == "VACANT"
        out = io.StringIO()
        with redirect_stdout(out), patch.object(Path, "open", side_effect=AssertionError):
            self.assertEqual(handoff.main(["--day", DAY]), 0 if clear else 1)
        self.assertEqual(json.loads(out.getvalue()),
                         dict(day=DAY, status="FILES_CLEAR" if clear else "BLOCKED",
                              marker=marker, receipt=receipt, databaseChecked=False, accepted=False))

    def prepare(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.touch()

    def test_requires_one_canonical_day_before_disk_access(self):
        invalid = [[], ["--day", DAY, "--day", DAY]]
        invalid += [["--day", s] for s in ("2021-02-29", "20200229", "2020-W09-6", "../private")]
        for args in invalid:
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(args=args), redirect_stdout(out), redirect_stderr(err), \
                    patch.object(Path, "lstat", side_effect=AssertionError), self.assertRaises(SystemExit) as exc:
                handoff.main(args)
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private", err.getvalue())

    def test_missing_paths_are_left_missing(self):
        self.check("MISSING", "VACANT")
        self.assertFalse(self.runs.exists())
        self.prepare()
        self.check("EMPTY", "VACANT")
        self.assertFalse(self.receipt.parent.parent.exists())
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_only_the_requested_dev_day_counts(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.with_name("2020-02-28.ready").touch()
        self.receipt.parent.mkdir(parents=True)
        self.receipt.with_name("64e8772b-356c-4be2-5060-cac901ec7c20.json").touch()
        other = self.receipt.parent.parent / "strategylab_test"
        other.mkdir()
        (other / RECEIPT).touch()
        self.check("MISSING", "VACANT")
        self.marker.touch()
        self.check("EMPTY", "VACANT")

    def test_existing_receipt_is_never_replaced_or_parsed(self):
        self.prepare()
        self.receipt.parent.mkdir(parents=True)
        self.receipt.touch()
        self.check("EMPTY", "OCCUPIED")
        self.receipt.write_bytes(b"private")
        self.check("EMPTY", "OCCUPIED")
        self.assertEqual(self.receipt.read_bytes(), b"private")
        self.receipt.unlink()
        self.receipt.mkdir()
        self.check("EMPTY", "OCCUPIED")

    def test_marker_must_be_empty_regular_and_single(self):
        self.prepare()
        self.marker.write_bytes(b"private")
        self.check("INVALID", "VACANT")
        self.assertEqual(self.marker.read_bytes(), b"private")
        self.marker.write_bytes(b"")
        (self.root / "alias").hardlink_to(self.marker)
        self.check("INVALID", "VACANT")
        self.marker.unlink()
        self.marker.mkdir()
        self.check("INVALID", "VACANT")

    def test_non_directory_and_redirected_parents_stop_before_children(self):
        self.runs.touch()
        self.check("INVALID", "INVALID")
        self.runs.unlink()
        self.prepare()
        self.receipt.parent.mkdir(parents=True)
        original = Path.lstat
        for parent in (self.runs, self.marker.parent, self.receipt.parent.parent, self.receipt.parent):
            def redirected(path):
                self.assertNotIn(parent, path.parents)
                if path == parent:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original(path)

            with self.subTest(parent=parent), patch.object(Path, "lstat", redirected):
                self.check("INVALID" if parent in self.marker.parents else "EMPTY",
                           "INVALID" if parent in self.receipt.parents else "VACANT")

    def test_windows_special_attributes_cannot_pass(self):
        self.prepare()
        self.receipt.parent.mkdir(parents=True)
        original = Path.lstat
        for attributes in (stat.FILE_ATTRIBUTE_DEVICE, stat.FILE_ATTRIBUTE_REPARSE_POINT,
                           stat.FILE_ATTRIBUTE_READONLY):
            def special(path):
                if path in (self.marker, self.receipt):
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1, st_size=0,
                                           st_file_attributes=attributes)
                return original(path)

            with self.subTest(attributes=attributes), patch.object(Path, "lstat", special):
                self.check("INVALID", "OCCUPIED")

    def test_dangling_links_are_not_missing(self):
        self.prepare()
        self.receipt.parent.mkdir(parents=True)
        self.marker.unlink()
        for path in (self.marker, self.receipt):
            try:
                path.symlink_to(self.root / "absent")
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                self.skipTest("Windows requires permission to create symbolic links")
        self.check("INVALID", "OCCUPIED")

    def test_denial_is_not_absence(self):
        self.prepare()
        self.receipt.parent.mkdir(parents=True)
        original = Path.lstat
        for target in (self.marker, self.receipt.parent, self.receipt):
            def denied(path):
                if path == target:
                    raise PermissionError("private")
                return original(path)

            with self.subTest(target=target), patch.object(Path, "lstat", denied):
                if target == self.marker:
                    self.check("UNKNOWN", "VACANT")
                else:
                    self.check("EMPTY", "UNKNOWN")

    def test_cli_uses_its_own_installation_without_site_packages(self):
        self.prepare()
        checks = self.root / "checks"
        checks.mkdir()
        for name in ("night_audit.py", "night_handoff.py"):
            shutil.copyfile(CHECKS / name, checks / name)

        def snapshot():
            # Include empty directories and object identity. Reading a file may advance its atime.
            tree = {}
            for path in (self.root, *self.root.rglob("*")):
                info = path.lstat()
                data = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
                tree[path.relative_to(self.root)] = (info.st_ino, info.st_mode, info.st_nlink, info.st_size,
                                                     info.st_mtime_ns, data)
            return tree

        for status, code in (("FILES_CLEAR", 0), ("BLOCKED", 1)):
            with self.subTest(status=status):
                if status == "BLOCKED":
                    self.receipt.parent.mkdir(parents=True)
                    self.receipt.write_bytes(b"existing receipt")
                before = snapshot()
                result = subprocess.run([sys.executable, "-B", "-S", str(checks / "night_handoff.py"), "--day", DAY],
                                        cwd=self.marker.parent, capture_output=True, timeout=15)
                self.assertEqual(snapshot(), before)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"], status)
                self.assertFalse((checks / "__pycache__").exists())
