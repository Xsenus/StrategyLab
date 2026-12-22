"""The patched UTC clock exercises the calendar only; it is never evidence of a pilot."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import observation as obs
from vision import DAY, DataError


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.time = self.enterContext(patch.object(obs, "clock"))
        self.first = datetime(2026, 12, 20, 0, 20, tzinfo=UTC)
        self.time.return_value = self.first - DAY
        self.spec = obs.start(self.root, "synthetic")

    def move(self, days=0, minutes=0):
        self.time.return_value = self.first + days * DAY + timedelta(minutes=minutes)

    def test_activation_retries_and_stale_clock(self):
        self.assertEqual(obs.start(self.root, "synthetic"), self.spec)
        with self.assertRaisesRegex(DataError, "OBS_SOURCE_LOCKED"):
            obs.start(self.root, "local")
        self.move(0, -1)
        with self.assertRaisesRegex(DataError, "OBS_TOO_EARLY"):
            obs.observe(self.root)
        self.move()
        one = obs.observe(self.root)
        self.assertTrue(all(r["target"] is None for r in one["rows"].values()))
        self.move(1)
        two = obs.observe(self.root)
        self.assertEqual(two["rows"]["SIM-A:hold"]["action"], "BUY")
        self.move(1, 200)
        with patch.object(obs, "inputs", side_effect=AssertionError("duplicate")):
            self.assertEqual(obs.observe(self.root), two)
        self.move()
        with self.assertRaisesRegex(DataError, "OBS_CLOCK"):
            obs.observe(self.root)

    def test_concurrent_commands_have_one_event(self):
        self.move()
        with ThreadPoolExecutor(max_workers=3) as pool:
            calls = list(pool.map(lambda _: obs.observe(self.root), range(3)))
        self.assertEqual(calls, [calls[0]] * 3)
        info = obs.report(self.root)
        self.assertEqual(info["calendar"][0]["attempts"], 1)
        self.assertEqual(info["timely_first_30"], 1)

    def test_cannot_retroactively_count_gap_or_execute_stale_target(self):
        self.move()
        obs.observe(self.root)
        self.move(2)
        after = obs.observe(self.root)["rows"]["SIM-A:hold"]
        self.assertEqual((after["action"], after["signal_day"], after["target"]), ("NONE", None, None))
        self.move(3)
        self.assertEqual(obs.observe(self.root)["rows"]["SIM-A:hold"]["action"], "BUY")
        self.move(5)
        held = obs.observe(self.root)["rows"]["SIM-A:hold"]
        self.assertEqual(held["action"], "NONE")
        self.assertGreater(float(held["quantity"]), 0)
        self.assertEqual(obs.report(self.root)["missing_first_30"], ["2026-12-21", "2026-12-24"])

    def test_retry_limit_late_input_and_zero_volume(self):
        self.move()
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")) as mock:
            for _ in range(4):
                self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
            self.assertEqual(mock.call_count, 3)
        self.move(1)
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            obs.observe(self.root)
        self.move(1, 161)
        late = obs.observe(self.root)
        self.assertEqual((late["timely"], late["attempt"]), (False, 2))
        self.move(2)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["tradable"] = False
        with patch.object(obs, "inputs", return_value=batch):
            self.assertEqual(obs.observe(self.root)["rows"]["SIM-A:hold"]["action"], "BLOCKED")
        info = obs.report(self.root)
        self.assertEqual(info["timely_first_30"], 1)
        self.assertEqual(info["late_first_30"], ["2026-12-21"])
        self.assertEqual(info["calendar"][0]["errors"], ["OBS_MISSING"] * 3)
        self.assertEqual(info["controls_to_date"]["SIM-A:hold"]["blocked"], 1)

    def test_revisions_and_bad_accounting_are_visible(self):
        self.move()
        obs.observe(self.root)
        self.move(1)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["closes"][0] = "999"
        with patch.object(obs, "inputs", return_value=batch):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_REVISION")
        original = obs.account

        def bad(*args):
            row = original(*args)
            return dict(row, cost="123") if args[0] else row

        with patch.object(obs, "account", side_effect=bad):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_BALANCE")
        self.assertEqual(obs.observe(self.root)["attempt"], 3)
        report = obs.report(self.root)
        self.assertEqual(report["calendar"][-1]["errors"], ["OBS_REVISION", "OBS_BALANCE"])
        self.assertEqual(report["controls_to_date"]["SIM-A:hold"]["fills"], 1)

    def test_pilot_fixed_window_29_timely_never_approves_synthetic(self):
        for index in range(31):
            self.move(index, 161 if index in (29, 30) else 160)
            self.assertEqual(obs.observe(self.root)["status"], "READY")
        result = obs.report(self.root)
        self.assertEqual(result["status"], "DEMO_ONLY")
        self.assertFalse(result["accepted"])
        self.assertEqual((len(result["calendar"]), result["due_days"]), (31, 30))
        self.assertEqual(result["timely_first_30"], 29)
        self.assertEqual(result["late_first_30"], ["2027-01-18"])
        self.assertEqual(len(result["controls_to_date"]), 6)
        for label in ("SIM-A", "SIM-B"):
            self.assertEqual(result["controls_to_date"][label + ":hold"]["fills"], 1)
            self.assertEqual(result["controls_to_date"][label + ":cash"]["fills"], 0)

    def test_missing_deadlines_and_deleted_tail(self):
        self.move(29, 160)
        missing = obs.report(self.root)
        self.assertEqual((missing["status"], len(missing["missing_first_30"])), ("TIMING_FAILED", 30))
        obs.observe(self.root)
        with closing(sqlite3.connect(self.root / "calendar.sqlite3")) as db, db:
            db.execute("DELETE FROM event")
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            obs.report(self.root)

    def test_clock_rollover_does_not_consume_attempt(self):
        self.time.side_effect = [self.first, self.first + DAY]
        with self.assertRaisesRegex(DataError, "OBS_CLOCK"):
            obs.observe(self.root)
        self.time.side_effect = None
        self.move(1)
        self.assertEqual(obs.report(self.root)["missing_first_30"], ["2026-12-20"])
