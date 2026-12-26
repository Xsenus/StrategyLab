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

    def compare(self, change, first, last, *pairs):
        with patch.object(leases.time, "sleep", side_effect=lambda _: change()) as sleep:
            report = leases.inventory(self.home, self.packages, recheck_after=20)
        sleep.assert_called_once_with(20)
        self.assertEqual(report, {
            "status": "REVIEW" if first or last else "NO_RECORDS",
            "initialCounts": first, "counts": last,
            "transitions": [{"from": start, "to": end, "count": n} for start, end, n in pairs],
        })

    def test_compare_matches_only_the_same_validated_profile_and_folder(self):
        self.marker.write_bytes(self.raw)
        empty = {"NO_VISIBLE_PATHS": 1}
        # Equal totals cannot identify the record. A different owner can
        # report the same state and even reuse a workspace name.
        other = self.home / self.marker.name.replace("1234", "bbbb")

        def replace_owner():
            self.marker.unlink()
            other.write_bytes(self.raw.replace(b"1234", b"bbbb"))

        self.compare(replace_owner, empty, empty)
        renamed = other.read_bytes().replace(b"abcde123", b"abcde124")
        self.compare(lambda: other.write_bytes(renamed), empty, empty)
        self.compare(lambda: None, empty, empty, ("NO_VISIBLE_PATHS", "NO_VISIBLE_PATHS", 1))
        self.assertEqual(other.read_bytes(), renamed)

    def test_compare_groups_visible_changes_without_returning_names(self):
        self.workspace.mkdir()
        self.package.mkdir()
        self.marker.write_bytes(self.raw)
        for key in ("bbbb", "cccc"):
            path = self.home / self.marker.name.replace("1234", key)
            path.write_bytes(self.raw.replace(b"1234", key.encode("ascii")))
        self.compare(self.package.rmdir, {"BOTH": 1, "WORKSPACE_ONLY": 2}, {"WORKSPACE_ONLY": 3},
                     ("BOTH", "WORKSPACE_ONLY", 1), ("WORKSPACE_ONLY", "WORKSPACE_ONLY", 2))
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.marker.read_bytes(), self.raw)

    def test_compare_never_pairs_unreadable_or_changing_records(self):
        self.marker.write_bytes(b"{}")
        self.compare(lambda: None, {"INVALID": 1}, {"INVALID": 1})
        self.marker.write_bytes(self.raw)
        busy = PermissionError()
        busy.winerror = 32
        for error, state in ((busy, "BUSY"), (FileNotFoundError(), "CHANGED"), (PermissionError(), "UNAVAILABLE")):
            with patch.object(leases, "_read", side_effect=error):
                self.compare(lambda: None, {state: 1}, {state: 1})
            with patch.object(leases, "_read", side_effect=[error, self.raw]):
                self.compare(lambda: None, {state: 1}, {"NO_VISIBLE_PATHS": 1})

    def test_compare_empty_second_pass_does_not_clear_review(self):
        self.compare(lambda: None, {}, {})
        self.compare(lambda: self.marker.write_bytes(self.raw), {}, {"NO_VISIBLE_PATHS": 1})
        self.compare(self.marker.unlink, {"NO_VISIBLE_PATHS": 1}, {})

    def test_compare_requires_both_scans(self):
        with patch.object(leases.time, "sleep", side_effect=lambda _: self.packages.rmdir()) as sleep:
            self.assertEqual(leases.inventory(self.home, self.packages, recheck_after=1),
                             {"status": "UNAVAILABLE", "counts": None})
            sleep.assert_called_once_with(1)
            sleep.reset_mock()
            self.assertEqual(leases.inventory(self.home, self.packages, recheck_after=1),
                             {"status": "UNAVAILABLE", "counts": None})
            sleep.assert_not_called()

    def test_invalid_recheck_interval_fails_before_scanning(self):
        with patch.object(leases, "inventory", side_effect=AssertionError):
            for value in ("0", "-1", "301", "1.5"):
                with patch.object(sys, "argv", ["cmd", "--temp", str(self.home), "--recheck-after", value]), \
                        patch.object(sys, "stderr"), self.assertRaises(SystemExit) as exc:
                    leases.main()
                self.assertEqual(exc.exception.code, 2)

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
