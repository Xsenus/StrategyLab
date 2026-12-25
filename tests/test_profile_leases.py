"""Read-only inventory over synthetic owner records. No Windows profile is created."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import profile_leases as leases  # noqa: E402


class ProfileLeases(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.packages = self.home / "Packages"
        self.packages.mkdir()
        key = "1234abcd" * 4
        self.workspace = self.home / "sl-model-abcde123.xyz"
        self.package = self.packages / ("StrategyLab." + key)
        self.marker = self.home / ("sl-owner-" + key + ".lease")
        self.raw = json.dumps(dict(schema=1, profile=self.package.name, folder=self.workspace.name),
                              separators=(",", ":")).encode("ascii")

    def check(self, **expected):
        result = leases.inventory(self.home, self.packages)
        self.assertEqual(result, {"status": "REVIEW" if expected else "NO_RECORDS", "counts": expected})

    def test_only_visible_paths_and_no_mutation(self):
        (self.home / "sl-model-other").mkdir()
        (self.home / "sl-owner-ignore.tmp").touch()
        self.check()
        self.marker.write_bytes(self.raw)
        self.check(NO_VISIBLE_PATHS=1)
        self.package.mkdir()
        self.check(PACKAGE_ONLY=1)
        self.workspace.mkdir()
        self.check(BOTH=1)
        self.package.rmdir()
        self.check(WORKSPACE_ONLY=1)
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.marker.read_bytes(), self.raw)

    def test_invalid_records_never_supply_a_path(self):
        for raw in (b"", b"\xff", b"[]", b"null", b"[" * 1024, self.raw + b" " * 2048,
                    self.raw.replace(b":1", b":true"), self.raw.replace(b":1", b":1.0"),
                    self.raw.replace(b":1", b':2,"schema":1'), self.raw.replace(b"1234", b"aaaa"),
                    self.raw.replace(b"abcde123.xyz", b"../Packages"), self.raw.replace(b"abcde123", b"abcd:xyz"),
                    self.raw.replace(b"abcde123.xyz", b"abcde123Xxyz"), self.raw.replace(b"xyz", b"xyz/..")):
            with self.subTest(raw=raw[:64]), patch.object(leases, "_visible", side_effect=AssertionError):
                self.marker.write_bytes(raw)
                self.check(INVALID=1)
                self.assertEqual(self.marker.read_bytes(), raw)

    def test_wrong_path_types_and_unexpected_name(self):
        self.marker.mkdir()
        (self.home / "sl-owner-unknown.lease").write_bytes(self.raw)
        self.check(INVALID=2)
        self.marker.rmdir()
        self.marker.write_bytes(self.raw)
        self.workspace.touch()
        self.check(INVALID=2)

    def test_unavailable_directory_never_reports_empty(self):
        for root, packages in ((self.home / "missing", self.packages), (self.home, self.marker),
                               (Path("."), self.packages), (self.packages / "..", self.packages)):
            self.assertEqual(leases.inventory(root, packages), {"status": "UNAVAILABLE", "counts": None})

    def test_changed_busy_and_access_denied_are_distinct(self):
        self.marker.write_bytes(self.raw)
        busy = PermissionError()
        busy.winerror = 32
        for error, state in ((busy, "BUSY"), (PermissionError(), "UNAVAILABLE"), (FileNotFoundError(), "CHANGED")):
            with patch.object(leases, "_read", side_effect=error):
                self.check(**{state: 1})
        with patch.object(leases, "_visible", side_effect=PermissionError()):
            self.check(UNAVAILABLE=1)

    @unittest.skipIf(sys.platform == "win32", "Creating links may require elevation")
    def test_linked_inputs_are_not_followed(self):
        real = self.home / "private"
        real.write_bytes(self.raw)
        self.marker.symlink_to(real)
        self.check(INVALID=1)
        self.marker.unlink()
        self.marker.write_bytes(self.raw)
        self.workspace.symlink_to(self.packages, target_is_directory=True)
        self.check(INVALID=1)
        self.assertIsNone(leases.inventory(self.workspace, self.packages)["counts"])
        self.assertEqual(real.read_bytes(), self.raw)
