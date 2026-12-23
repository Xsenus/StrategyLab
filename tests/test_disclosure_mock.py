"""L37 process-level failure tests on a fixed fictional period."""

import multiprocessing
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import disclosure_mock as mock  # noqa: E402

FROZEN = mock.Freeze("SIM-hold", "demo-v1", "fixture-a")


def race(path, ready, number):
    ready.wait(timeout=30)
    result = mock.disclose(path, FROZEN, str(number), owner_confirmed=True)
    raise SystemExit({"COMPLETED": 0, "ALREADY_CONSUMED": 7}[result["status"]])


def crash(path, after_read):
    fixture = mock.synthetic_result

    def stop():
        if after_read:
            fixture()
        os._exit(23)

    with patch.object(mock, "synthetic_result", stop):
        mock.disclose(path, FROZEN, "crash", owner_confirmed=True)


class DisclosureTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "mock.sqlite3"
        self.ctx = multiprocessing.get_context("spawn")
        mock.prepare(self.path, FROZEN)

    def launch(self, target, *args):
        process = self.ctx.Process(target=target, args=(self.path, *args))
        process.start()
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(process):
        if process.is_alive():
            process.terminate()
            process.join(10)
        process.close()

    def events(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [r[0] for r in db.execute("SELECT event FROM receipt ORDER BY seq")]

    def test_two_processes_reserve_once(self):
        ready = self.ctx.Barrier(2)
        both = [self.launch(race, ready, n) for n in range(2)]
        for process in both:
            process.join(45)
        self.assertCountEqual([p.exitcode for p in both], [0, 7])
        self.assertCountEqual(self.events(),
                              ["POSSIBLY_DISCLOSED", "COMPLETED", "ALREADY_CONSUMED"])
        self.assertEqual(self.events()[0], "POSSIBLY_DISCLOSED")

    def verify_crash(self, after_read):
        process = self.launch(crash, after_read)
        process.join(45)
        self.assertEqual(process.exitcode, 23)
        self.assertEqual(self.events(), ["POSSIBLY_DISCLOSED"])
        with patch.object(mock, "synthetic_result", side_effect=AssertionError):
            for attempt in ("crash", "retry"):
                result = mock.disclose(self.path, FROZEN, attempt, owner_confirmed=True)
                self.assertEqual(result, {"status": "ALREADY_CONSUMED"})
        self.assertEqual(self.events().count("ALREADY_CONSUMED"), 2)

    def test_crash_before_first_read(self):
        self.verify_crash(False)

    def test_crash_after_read_before_completion(self):
        self.verify_crash(True)

    def test_no_confirmation_or_mismatch_never_reads_or_spends(self):
        with patch.object(mock, "synthetic_result", side_effect=AssertionError):
            for value in (False, None, "true", 1):
                self.assertEqual(mock.disclose(self.path, FROZEN, "no", owner_confirmed=value),
                                 {"status": "NO_CONFIRMATION"})
            for field in ("candidate", "protocol", "snapshot"):
                other = replace(FROZEN, **{field: "changed"})
                self.assertEqual(mock.disclose(self.path, other, "other", owner_confirmed=True),
                                 {"status": "FREEZE_MISMATCH"})
        granted = mock.disclose(self.path, FROZEN, "ok", owner_confirmed=True)
        self.assertEqual(granted["result"]["bars"], 4)
        self.assertEqual(self.events().count("POSSIBLY_DISCLOSED"), 1)

    def test_setup_cannot_reset_an_existing_window(self):
        mock.disclose(self.path, FROZEN, "ok", owner_confirmed=True)
        with self.assertRaises(sqlite3.OperationalError):
            mock.prepare(self.path, replace(FROZEN, snapshot="fixture-b"))
        self.assertEqual(mock.disclose(self.path, FROZEN, "ok", owner_confirmed=True),
                         {"status": "ALREADY_CONSUMED"})

    def test_failure_after_reservation_stays_terminal(self):
        with patch.object(mock, "synthetic_result", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                mock.disclose(self.path, FROZEN, "first", owner_confirmed=True)
        mock.disclose(self.path, FROZEN, "retry", owner_confirmed=True)
        self.assertEqual(self.events(), ["POSSIBLY_DISCLOSED", "FAILED_AFTER_RESERVATION",
                                         "ALREADY_CONSUMED"])

    def test_missing_registry_fails_closed(self):
        missing = self.path.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            mock.disclose(missing, FROZEN, "no", owner_confirmed=True)
        self.assertFalse(missing.exists())
