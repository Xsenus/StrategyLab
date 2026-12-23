"""Restore reports from simulated inputs with the original detail files missing."""

from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
from recover_report import restore  # noqa: E402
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
        for spec in (SMALL, dict(NIGHT, day="2026-02-01"), FIXED):
            with self.subTest(mode=spec["mode"]), patch.object(
                    vision.Client, "get", side_effect=AssertionError("network")):
                out = self.root / spec["mode"]
                version = self.validation if spec == FIXED else self.dev
                previous = ["BTC-sma-and-momentum-25"] if spec["mode"] == "research" else []
                key = search(self.backup, spec, version, previous=previous)
                report = Path("search") / key
                original = {x.name: x.read_bytes() for x in (self.backup / report).iterdir()}
                for name in set(original) - {"summary.json"}:
                    (self.backup / report / name).unlink()
                result = restore(self.backup, key, out)
                self.assertEqual((result["status"], result["digest"]), ("RESTORED", key))
                self.assertEqual(dataset.read_dataset(out / "validation" if spec == FIXED else out,
                                                      version, validation=spec == FIXED).keys(),
                                 set(vision.SYMBOLS))
                self.assertEqual({x.name: x.read_bytes() for x in (out / report).iterdir()}, original)
                self.assertEqual(list((self.backup / report).iterdir()),
                                 [self.backup / report / "summary.json"])
                self.assertFalse((out / "latest").exists())
                self.assertFalse((out / "validation/latest").exists())
                with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
                    restore(self.backup, key, out)

    def test_damage_during_export_never_reports_restored(self):
        key = search(self.backup, SMALL, self.dev)
        copy = shutil.copytree
        for index, pattern in enumerate(("versions/*/quality.json", "versions/*/manifest.json",
                                         "snapshots/*/manifest.json", "snapshots/*/source.csv",
                                         "snapshots/*/bars.csv")):
            out = self.root / f"corrupted-{index}"

            def damage(src, dest, *args, **kwargs):
                result = copy(src, dest, *args, **kwargs)
                if Path(dest) == out / "search" / key:
                    file = next(out.glob(pattern))
                    file.write_bytes(file.read_bytes() + b"bad")
                return result

            with self.subTest(pattern=pattern), patch("recover_report.shutil.copytree", damage):
                with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                    restore(self.backup, key, out)
                with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
                    restore(self.backup, key, out)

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
