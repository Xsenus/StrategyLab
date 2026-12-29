"""Synthetic UTC clocks and isolated journals. No scheduler or system clock changes."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
import unittest
from unittest.mock import patch

import morning
import observation as obs
import pilot_review
from test_morning_calendar import CalendarFixture, TICK
from vision import DAY, DataError, sha

FIRST = datetime(2026, 12, 20, 3, tzinfo=UTC)
FINAL = FIRST + 29 * DAY


class PilotTests(CalendarFixture, unittest.TestCase):
    def setUp(self):
        self.init_calendar(FIRST.date())
        self.pilot = self.root / "controls"
        self.clock = self.enterContext(patch.object(obs, "clock"))
        self.enterContext(patch.object(morning, "utc_clock", self.clock))

    def start(self, source="synthetic", when=FIRST - DAY):
        self.clock.return_value = when
        obs.start(self.pilot, source)

    def record(self, i, offset=timedelta()):
        self.clock.return_value = FIRST + i * DAY + offset
        return obs.observe(self.pilot)

    def pin(self, now=FINAL + TICK):
        self.clock.return_value = now
        head = obs.report(self.pilot)["head"]
        raw = morning.compact(self.book)
        self.path.write_bytes(raw)
        return self.pilot, head, self.root, self.path, sha(raw)

    def cli(self, args, expected):
        pilot, head, root, index, digest = args
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = pilot_review.main(["--pilot", str(pilot), "--head", head, "--root", str(root),
                                      "--index", str(index), "--sha256", digest])
        self.assertEqual(code, expected, stderr.getvalue())
        if expected == 2:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue().strip()
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_registry_progress_cannot_fall_on_failure_or_cancellation(self):
        self.add(0, status="running", progress=95)
        raw = morning.compact(self.book)
        self.path.write_bytes(raw)
        reports = pilot_review.morning_calendar.review(
            self.root, self.path, sha(raw), FIRST.date(), include_jobs=True, checked=FIRST)
        row = reports["calendar"][0]
        seen = row["checks"][0]["job"]
        updated = morning.timestamp(seen["updated"])
        for state, error in (("failed", "DISK_BUSY"), ("cancelled", None)):
            final = dict(seen, state=state, error=error, created=morning.timestamp(seen["created"]),
                         updated=updated, progress=1)
            # Even with identical timestamps, the terminal transition is last.
            with self.subTest(state=state), self.assertRaisesRegex(DataError, f"PILOT_REGISTRY_MISMATCH {row['day']}"):
                pilot_review.match_registry(row, final)
            final.update(attempts=2, updated=updated + timedelta(seconds=30) + TICK)
            self.assertEqual(pilot_review.match_registry(row, final)["registryLink"], "INTERMEDIATE_ONLY")

    def test_calendar_and_controls_share_one_cutoff_across_deadlines(self):
        self.start()
        opening = FIRST.replace(hour=0, minute=20)
        for now, later, morning_status, control_status in (
            (opening - TICK, opening, "PENDING", "UPCOMING"),
            (opening, opening - TICK, "PENDING", "PENDING"),
            (FIRST, FIRST + TICK, "PENDING", "PENDING"),
            (FIRST + TICK, FIRST, "MISSING_EVIDENCE", "MISSING_RUN"),
        ):
            with self.subTest(now=now):
                args = self.pin(now)
                with patch.object(obs, "clock", return_value=now), \
                        patch.object(morning, "utc_clock", return_value=later):
                    result = self.cli(args, 1)
                row = result["calendar"][0]
                self.assertEqual((row["morningStatus"], row["controlStatus"]), (morning_status, control_status))
                self.assertEqual(result["checkedUtc"], now.isoformat())

    def test_month_cannot_close_during_review(self):
        self.start()
        for i in range(29):
            self.record(i)
            self.add(i)
        args = self.pin(FINAL)
        with patch.object(morning, "utc_clock", return_value=FINAL + TICK):
            result = self.cli(args, 1)
        self.assertEqual(result["morning"]["status"], "IN_PROGRESS")
        self.assertEqual(result["controls"]["status"], "IN_PROGRESS")
        self.assertEqual(result["checkedUtc"], FINAL.isoformat())
        self.assertEqual(result["timelyTogether"], 29)
        finished = self.cli(self.pin(FINAL + TICK), 0)
        self.assertEqual(finished["status"], "DEMO_ONLY")
        self.assertFalse(finished["accepted"])

    def test_later_receipt_cannot_enter_earlier_control_snapshot(self):
        self.start()
        self.add(0, TICK)
        args = self.pin(FIRST)
        with patch.object(morning, "utc_clock", return_value=FIRST + TICK):
            self.assertEqual(self.cli(args, 2), "CALENDAR_CLOCK")
        self.assertEqual(self.cli(self.pin(FIRST + TICK), 1)["calendar"][0]["morningStatus"], "LATE")

    def test_split_gaps_repeats_recovery_and_fixed_first_month(self):
        self.start()
        for i in range(30):
            if i != 0:
                self.add(i)
            if i != 1:
                if i == 2:
                    with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
                        self.record(i, -TICK)
                self.record(i)
        self.add(2, TICK)
        self.entries.reverse()
        self.assertEqual(self.cli(self.pin(FINAL), 1)["status"], "IN_PROGRESS")
        args = self.pin()
        result = self.cli(args, 1)
        self.assertEqual(result["status"], "SPLIT_GAPS")
        self.assertFalse(result["accepted"])
        self.assertEqual((result["morning"]["timelyCompleteDays"], result["controls"]["timelyDays"],
                          result["timelyTogether"]), (29, 29, 28))
        days = result["calendar"]
        self.assertEqual(len(days), 30)
        self.assertEqual((days[0]["morningStatus"], days[1]["controlStatus"]),
                         ("MISSING_EVIDENCE", "MISSING_RUN"))
        self.assertEqual([d["day"] for d in days if not d["bothTimely"]], ["2026-12-20", "2026-12-21"])
        self.assertEqual(result["controls"]["recovered"], ["2026-12-22"])
        self.assertEqual((days[2]["controlAttempts"], days[2]["controlErrors"]), (2, ["OBS_MISSING"]))
        self.assertTrue(days[2]["bothTimely"])
        self.assertNotIn("last", result["controls"]["totals"]["SIM-A:hold"])

        self.assertNotIn("checklist", result)
        summary = pilot_review.review(*args, include_checklist=True)["checklist"]
        self.assertEqual(summary["missedDates"], ["2026-12-20", "2026-12-21"])
        self.assertEqual((summary["deadlinesPassed"], summary["remainingToThreshold"]), (30, 1))
        self.assertEqual(summary["controlRetries"], ["2026-12-22"])
        self.assertEqual(summary["controlRetries"], summary["controlErrors"])
        self.assertIsNone(summary["queueRetries"])
        self.assertIsNone(summary["unknownOrigins"])
        self.assertEqual(summary["missingEvidence"], ["MORNING_SNAPSHOTS", "CONTROL_SNAPSHOTS", "REGISTRY", "EVENTS"])
        self.record(30)
        self.assertEqual(self.cli(args, 2), "PILOT_HEAD")
        extended = self.cli(self.pin(FINAL + DAY), 1)
        self.assertEqual(extended["controls"]["windowSha256"], result["controls"]["windowSha256"])
        self.assertEqual(extended["calendar"], days)
        self.assertEqual(extended["timelyTogether"], 28)
        self.entries[:] = [e for e in self.entries if e["day"] != days[1]["day"]]
        self.assertEqual(self.cli(self.pin(FINAL + DAY), 1)["status"], "TIMING_FAILED")
        self.add(0)
        aligned = self.cli(self.pin(FINAL + DAY), 0)
        self.assertEqual((aligned["status"], aligned["timelyTogether"]), ("DEMO_ONLY", 29))
        self.assertFalse(aligned["accepted"])

    def test_checklist_does_not_mark_pending_days_as_missed(self):
        self.start()
        for now, count in ((FIRST, 0), (FIRST + TICK, 1), (FINAL, 29)):
            with self.subTest(now=now):
                result = pilot_review.review(*self.pin(now), include_checklist=True)
                summary = result["checklist"]
                self.assertEqual(summary["deadlinesPassed"], count)
                self.assertEqual(len(summary["missedDates"]), count)
                self.assertEqual(summary["scope"], "DEMO_ONLY")
                self.assertEqual(result["status"], "IN_PROGRESS")

    def test_pending_late_and_incomplete_read_only(self):
        self.start()
        before = self.cli(self.pin(FIRST - DAY), 1)
        self.assertEqual(before["calendar"][0]["controlStatus"], "UPCOMING")
        self.assertEqual(before["controls"]["totals"], {})
        self.add(0, model=False)
        self.assertEqual(self.cli(self.pin(FIRST), 1)["calendar"][0]["controlStatus"], "PENDING")
        self.record(0)
        self.add(1, TICK)
        self.record(1)
        self.add(2)
        self.record(2, TICK)
        args = self.pin()

        def files():
            return {p: sha(p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

        snapshot = files()
        result = self.cli(args, 1)
        self.assertEqual(files(), snapshot)
        self.assertEqual([d["morningStatus"] for d in result["calendar"][:3]],
                         ["INCOMPLETE", "LATE", "TIMELY"])
        self.assertEqual((result["timelyTogether"], result["controls"]["timelyDays"]), (0, 2))
        self.assertFalse(result["calendar"][2]["controlTimely"])

    def test_registration_scope_and_tampering(self):
        self.start(when=FIRST - timedelta(hours=5))
        self.add(0, -timedelta(hours=6))
        self.assertEqual(self.cli(self.pin(), 2), "PILOT_BEFORE_START")
        self.entries.clear()
        self.add(0)
        self.book["firstDay"] = "2026-12-21"
        self.assertEqual(self.cli(self.pin(), 2), "CALENDAR_START")
        self.book["firstDay"] = str(FIRST.date())
        self.book["scope"] = "observation"
        self.assertEqual(self.cli(self.pin(), 2), "CALENDAR_SCOPE")
        self.book["scope"] = "demo"
        args = self.pin()
        self.path.write_bytes(b"{}")
        self.assertEqual(self.cli(args, 2), "DIGEST_MISMATCH")
        args = self.pin()
        (self.root / self.entries[0]["state"]).write_bytes(b"{}")
        self.assertEqual(self.cli(args, 2), "DIGEST_MISMATCH")
        (self.pilot / "calendar.sqlite3").write_bytes(b"invalid")
        self.assertEqual(self.cli(args, 2), "PILOT_INPUT")

    def test_mixed_sources_remain_demo(self):
        for morning_status, control_status in (("DEMO_ONLY", "REVIEW_REQUIRED"),
                                               ("REVIEW_REQUIRED", "DEMO_ONLY")):
            reports = dict(required=29, status=morning_status)
            self.assertEqual(pilot_review.verdict(reports, dict(status=control_status), 30), "DEMO_ONLY")

    def test_external_controls_require_local_source_and_the_current_head_before_reading(self):
        self.start()
        self.record(0)
        args = self.pin()
        with patch.object(obs, "inputs", side_effect=AssertionError("unexpected import")):
            with self.assertRaisesRegex(DataError, "PILOT_CONTROL_SOURCE"):
                pilot_review.review(*args, control_root=self.root)
            with self.assertRaisesRegex(DataError, "PILOT_HEAD"):
                pilot_review.review(self.pilot, "0" * 64, *args[2:], control_root=self.root)

    def test_no_successful_days_do_not_claim_any_external_replay(self):
        self.start("local")
        self.assertEqual(self.record(0)["status"], "OBS_MISSING")
        self.book.update(schema="morning-calendar-v2", snapshots={})
        args = self.pin()
        with patch.object(obs, "inputs", side_effect=AssertionError("unexpected import")):
            plain = pilot_review.review(*args, include_checklist=True)
            result = pilot_review.review(*args, control_root=self.root, include_checklist=True)
            self.assertIn("CONTROL_SNAPSHOTS", result["checklist"]["missingEvidence"])
            self.assertIn("MORNING_SNAPSHOTS", result["checklist"]["missingEvidence"])
            self.assertEqual(result["controls"].pop("replay"), dict(days=0, snapshots=0, rows=0))
            self.assertEqual(result, plain)
            for root in (self.root / "absent", self.root / "controls" / "..", self.path):
                with self.subTest(root=root), self.assertRaisesRegex(DataError, "PILOT_CONTROL_ROOT"):
                    pilot_review.review(*args, control_root=root)

    def test_only_local_and_observation_can_reach_manual_review(self):
        self.start("local")
        self.book["scope"] = "observation"
        for i in range(29):
            self.add(i, test=False)
            batch = {symbol + "/USDT": dict(closes=["10"] * 20, tradable=True,
                                            available_utc=(FIRST + i * DAY).isoformat(),
                                            snapshot=sha(f"{symbol}-{i}".encode()))
                     for symbol in obs.PAIRS}
            with patch.object(obs, "inputs", return_value=batch):
                self.record(i)
        result = self.cli(self.pin(), 0)
        self.assertEqual((result["status"], result["timelyTogether"]), ("REVIEW_REQUIRED", 29))
        self.assertEqual(result["mode"], "DEMO")
        summary = pilot_review.review(*self.pin(), include_checklist=True)["checklist"]
        self.assertEqual((summary["scope"], summary["remainingToThreshold"]), ("OBSERVATION", 0))
        self.assertEqual(summary["unexplainedDuplicates"], "MANUAL_REVIEW")
        self.assertEqual(summary["unregisteredDecisions"], "MANUAL_REVIEW")
        self.assertFalse(result["accepted"])


if __name__ == "__main__":
    unittest.main()
