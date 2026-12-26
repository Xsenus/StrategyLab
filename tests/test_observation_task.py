"""Isolated DEMO task on a temporary calendar. No OS scheduler or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "checks"))
import observation_task as job  # noqa: E402

obs = job.obs


class ObservationTaskTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.parent / "Календарь DEMO"
        self.file = self.root / "calendar.sqlite3"
        self.time = self.enterContext(patch.object(obs, "clock"))
        self.first = datetime(2026, 3, 4, 0, 20, tzinfo=UTC)
        self.time.return_value = self.first - obs.DAY
        obs.start(self.root, "synthetic")
        self.pin = obs.report(self.root)["head"]

    def run_job(self, action="run", *, source="synthetic", anchor=None):
        return job.task(action, self.root, source, self.pin if anchor is None else anchor)

    def command(self, *options):
        return subprocess.run([sys.executable, "-I", "-B", str(Path(job.__file__).resolve()), *options],
                              cwd=self.parent, capture_output=True, text=True, timeout=60)

    def test_check_cli_reads_only_and_does_not_start_a_calendar(self):
        before = self.file.read_bytes()
        args = ["--source", "synthetic", "--anchor", self.pin]
        result = self.command("check", "--root", str(self.root), *args)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), dict(status="CHECKED", mode="DEMO",
                         accepted=False, firstReport="2026-03-04", head=self.pin, anchor=self.pin,
                         source="synthetic"))
        self.assertEqual(self.file.read_bytes(), before)
        absent = self.parent / "other"
        for action in ("check", "run"):
            failure = self.command(action, "--root", str(absent), *args)
            self.assertEqual((failure.returncode, failure.stdout), (3, ""))
            self.assertEqual(json.loads(failure.stderr), {"error": "OBS_NOT_STARTED"})
            self.assertFalse(absent.exists())

    def test_source_and_anchor_checked_before_reading_prices_and_before_cached_success(self):
        self.time.return_value = self.first
        for action in ("check", "run"):
            for field, value, error in (("source", "local", "OBS_SOURCE_LOCKED"),
                                        ("anchor", "0" * 64, "OBS_ANCHOR"),
                                        ("anchor", self.pin.upper(), "INVALID_ID")):
                with patch.object(obs, "inputs") as read:
                    with self.assertRaisesRegex(job.DataError, error):
                        self.run_job(action, **{field: value})
                    read.assert_not_called()
            self.assertEqual(self.run_job()["status"], "READY")

    def test_task_uses_original_clock_and_rechecks_even_on_duplicate(self):
        self.time.return_value = self.first - timedelta(seconds=1)
        with self.assertRaisesRegex(job.DataError, "OBS_TOO_EARLY"):
            self.run_job()
        self.time.return_value = self.first
        with ThreadPoolExecutor(2) as pool:
            runs = list(pool.map(lambda _: self.run_job(), range(2)))
        self.assertCountEqual([row.pop("appended") for row in runs], [True, False])
        self.assertEqual(*runs)
        self.assertEqual(set(runs[0]), {"mode", "accepted", "anchor", "source", "status",
                                        "head", "attempt", "candle", "timely", "recordedUtc"})
        self.assertEqual(runs[0]["attempt"], 1)
        self.assertTrue(runs[0]["timely"])
        self.time.return_value += obs.DAY + timedelta(hours=3)
        later = self.run_job(anchor=runs[0]["head"])
        self.assertFalse(later["timely"])
        self.assertEqual(later["candle"], "2026-03-04")
        self.assertEqual(self.run_job("check")["head"], later["head"])
        self.assertFalse(self.run_job()["appended"])

    def test_changed_calendar_after_check_and_rollback_are_rejected(self):
        before = self.file.read_bytes()
        self.time.return_value = self.first
        pin = self.run_job()["head"]
        self.assertEqual(self.run_job("check", anchor=pin)["head"], pin)
        self.file.write_bytes(before)
        with self.assertRaisesRegex(job.DataError, "OBS_ANCHOR"):
            self.run_job(anchor=pin)
        self.assertEqual(self.file.read_bytes(), before)

    def test_local_importer_preflight_and_three_failures_only(self):
        local = self.parent / "local"
        obs.start(local, "local")
        pin = obs.report(local)["head"]
        with patch.object(job.shutil, "which", return_value=None):
            with self.assertRaisesRegex(job.DataError, "OBS_IMPORTER"):
                job.task("check", local, "local", pin)
        self.time.return_value = self.first
        for i in range(1, 5):
            run = job.task("run", local, "local", pin)
            self.assertEqual((run["status"], run["attempt"], run["appended"]),
                             ("OBS_MISSING", min(i, 3), i <= 3))

    def test_failure_then_recovery_use_same_chain(self):
        self.time.return_value = self.first
        with patch.object(obs, "inputs", side_effect=job.DataError("OBS_MISSING")):
            bad = self.run_job()
        good = self.run_job(anchor=bad["head"])
        self.assertEqual((good["attempt"], good["status"]), (2, "READY"))
        self.assertEqual(self.run_job("check")["head"], good["head"])
        self.assertFalse(self.run_job()["appended"])

    def test_nonphysical_paths_and_write_triggers(self):
        for root in (Path("relative"), self.parent / ".." / self.parent.name / self.root.name):
            with self.assertRaisesRegex(job.DataError, "OBS_PATH"):
                job.task("check", root, "synthetic", self.pin)
        link = self.parent / "alias"
        link.hardlink_to(self.file)
        with self.assertRaisesRegex(job.DataError, "OBS_PATH"):
            self.run_job("check")
        link.unlink()
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("CREATE TRIGGER skip BEFORE INSERT ON event BEGIN SELECT RAISE(IGNORE); END")
        for action in ("check", "run"):
            with self.assertRaisesRegex(job.DataError, "OBS_SCHEMA"):
                self.run_job(action)
