"""Synthetic L27 receipts. No Windows task, database, network or system clock changes."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import morning as m
import morning_calendar as mc
from vision import DAY, DataError, sha

FIRST = date(2020, 2, 15)
DUE = datetime.combine(FIRST, time(3), UTC)
TICK = timedelta(microseconds=1)


class CalendarFixture:
    def init_calendar(self, first):
        self.first = first
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "index.json"
        self.entries = []
        self.book = dict(schema="morning-calendar-v1", firstDay=str(first),
                         scope="demo", observations=self.entries)

    def publish(self, job, model):
        rows, files, arms = [], {}, {}
        for arm in m.ARMS:
            count = 3 if model or arm == "baseline" else 0
            arms[arm] = dict(count=count, meanEdge=0 if count else None, investigate=0, positive=0)
            for _ in range(count):
                rule = m.candidate("BTC/USDT", m.COMBOS[0], 5 + len(rows))
                key = rule["id"]
                metrics = dict(net_pct=0, max_dd_pct=0, cycles=0, fills=0)
                data = m.compact(dict(id=key, metrics=metrics, trades=[]))
                files[key + ".json"] = data
                rows.append(dict(**rule, core=True, hash=sha(data), net=0, dd=0, edge=0, cycles=0,
                                 fills=0, status="REJECT", reasons=[], critic=dict(verdict="REJECT", reasons=[]),
                                 proposal=dict(id=key, day=job["spec"]["day"], arm=arm)))
        study = dict(model=model, paidCalls=0, budget=3, arms=arms)
        files["summary.json"] = m.compact(dict(
            spec=job["spec"], dataset=job["dataset"], rows=rows, protocol=m.PLAN_SHA, research=study,
            first=str(m.TEST), last=str(m.STOP - DAY), days=(m.STOP - m.TEST).days,
        ))
        job.update(digest=sha(files["summary.json"]), variants=len(rows), progress=100)
        m.publish(self.root / "search" / job["digest"], files)

    def add(self, i, delta=timedelta(), status="completed", model=True, test=True, attempts=1, **changes):
        day = self.first + i * DAY
        when = datetime.combine(day, time(3), UTC)
        job = dict(id=m.night_id(day), spec=dict(m.NIGHT, day=str(day)), dataset="a" * 64,
                   created=(when - timedelta(hours=8)).isoformat(), updated=(when - timedelta(hours=7)).isoformat(),
                   attempts=attempts, error=None, progress=0, state=status, digest=None, variants=0)
        job.update(changes)
        if status == "completed":
            self.publish(job, model)
        state = m.compact(dict(test=test, jobs=[] if status == "absent" else [job]))
        path = self.root / (sha(state) + ".json")
        path.write_bytes(state)
        proof = m.generate(self.root, path, sha(state), day, False)
        with patch("morning.utc_clock", return_value=when + delta):
            saved = m.observe_receipt(self.root, proof["receipt"])
        self.entries.append(dict(day=str(day), state=path.name, stateSha256=sha(state),
                                 observation=saved["sha256"]))
        return job


class CalendarTests(CalendarFixture, unittest.TestCase):
    def setUp(self):
        self.init_calendar(FIRST)

    def review(self, now=DUE + 30 * DAY):
        raw = m.compact(self.book)
        self.path.write_bytes(raw)
        with patch("morning.utc_clock", return_value=now), patch("morning.publish", side_effect=AssertionError):
            return mc.review(self.root, self.path, sha(raw), FIRST)

    def test_calendar_keeps_gaps_and_closes_after_last_deadline(self):
        for i in range(1, 30):
            self.add(i)
        final = DUE + 29 * DAY
        self.assertEqual(self.review(final)["status"], "IN_PROGRESS")
        result = self.review(final + TICK)
        self.assertEqual((result["status"], result["timelyCompleteDays"]), ("DEMO_ONLY", 29))
        self.assertFalse(result["accepted"])
        self.assertEqual(result["calendar"][0]["status"], "MISSING_EVIDENCE")
        self.assertEqual(result["calendar"][14]["day"], "2020-02-29")
        self.entries.pop(0)
        result = self.review()
        self.assertEqual((result["status"], result["timelyCompleteDays"]), ("TIMING_FAILED", 28))

    def test_late_repeat_and_incomplete_are_never_extra_successes(self):
        self.add(0, TICK)
        self.add(0, -TICK)
        self.add(1, -TICK, "running")
        self.add(1, TICK)
        self.add(2, model=False)
        self.add(3, status="absent")
        result = self.review()
        self.assertEqual(result["daysWithTimelyReport"], 4)
        self.assertEqual((result["observations"], result["timelyCompleteDays"]), (6, 1))
        self.assertEqual([d["status"] for d in result["calendar"][:4]],
                         ["TIMELY", "LATE", "INCOMPLETE", "INCOMPLETE"])
        self.assertEqual(result["calendar"][2]["checks"][0]["status"], "CONTROL_ONLY")
        self.assertEqual(result["calendar"][0]["firstCompleteUtc"], (DUE - TICK).isoformat())

    def test_pending_boundary_and_upcoming(self):
        self.assertEqual(self.review(DUE)["calendar"][0]["status"], "PENDING")
        result = self.review(DUE + TICK)
        self.assertEqual(result["calendar"][0]["status"], "MISSING_EVIDENCE")
        self.assertEqual(result["calendar"][1]["status"], "UPCOMING")

    def test_duplicated_proof_and_conflicting_jobs(self):
        self.add(0)
        self.entries.append(self.entries[0])
        with self.assertRaisesRegex(DataError, "CALENDAR_DUPLICATE"):
            self.review()
        self.entries.pop()
        self.add(0, TICK, attempts=2)
        with self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
            self.review()

    def test_clock_scope_and_start_are_bound(self):
        self.add(0)
        with self.assertRaisesRegex(DataError, "CALENDAR_CLOCK"):
            self.review(DUE - TICK)
        with patch.dict(self.book, firstDay=str(FIRST + DAY)), self.assertRaisesRegex(DataError, "CALENDAR_START"):
            self.review()
        with patch.dict(self.book, scope="observation"), self.assertRaisesRegex(DataError, "CALENDAR_SCOPE"):
            self.review()
        self.entries.clear()
        self.add(0, -DAY, "absent")
        with self.assertRaisesRegex(DataError, "CALENDAR_CLOCK"):
            self.review()

    def test_intermediate_snapshot_must_identify_the_same_job(self):
        self.add(0)
        for change in (dict(dataset="b" * 64), dict(created="2020-02-14T19:00:01Z")):
            self.add(0, -TICK, "running", **change)
            with self.subTest(change=change), self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
                self.review()
            self.entries.pop()
        self.add(0, -TICK, "running", created="2020-02-15T02:00:00+07:00")
        self.assertEqual(self.review()["timelyCompleteDays"], 1)

    def test_registry_updates_cannot_follow_a_terminal_result(self):
        self.add(0)
        # A stale snapshot can be observed later. Compare registry times,
        # allowing a different UTC offset and an unchanged attempt counter.
        self.add(0, TICK, "running", updated="2020-02-15T02:59:00+07:00")
        self.assertEqual(self.review()["timelyCompleteDays"], 1)
        for attempts, stamp in [(1, "20:00:00.000001"), (2, "19:59:00"), (2, "20:00:00")]:
            self.add(0, -TICK, "queued", attempts=attempts, updated=f"2020-02-14T{stamp}Z")
            with self.subTest(stamp=stamp), self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
                self.review()
            self.entries.pop()

    def test_legacy_receipts_cannot_round_a_late_update_into_the_29th_day(self):
        for i in range(28):
            self.add(i)
        day = FIRST + 28 * DAY
        previous = day - DAY
        initial = self.entries.copy()
        for state, updated in (("completed", f"{day}T03:00:00.0000001Z"),
                               ("running", f"{previous}T20:00:00.0000001Z")):
            self.entries[:] = initial
            if state == "running":
                self.add(28)
            # Recreate the old producer, which truncated but pinned the
            # original state bytes. Verify with the current reader below.
            with patch("morning.timestamp", side_effect=datetime.fromisoformat):
                self.add(28, status=state, updated=updated)
            for reverse in (False, True):
                if reverse:
                    self.entries.reverse()
                with self.subTest(state=state, reverse=reverse), self.assertRaisesRegex(
                    DataError, "MORNING_CLOCK"
                ):
                    self.review()

    def test_retry_window_uses_latest_heartbeat_and_preserves_a_missing_day(self):
        for i in range(28):
            self.add(i)
        day = FIRST + 28 * DAY
        when = datetime.combine(day, time(3), UTC) - timedelta(hours=7)
        self.add(28, attempts=3)
        self.add(28, TICK, "running", attempts=1, updated=(when - timedelta(minutes=2)).isoformat())
        base = self.entries.copy()
        for attempts, boundary in ((1, 60_000_002), (2, 30_000_001), (3, 0)):
            for offset in (boundary, boundary - 1):
                self.entries[:] = base
                updated = (when - offset * TICK).astimezone(m.NSK).isoformat()
                self.add(28, 2 * TICK, "running", attempts=attempts, updated=updated)
                self.entries.reverse()
                with self.subTest(attempts=attempts, us=offset):
                    if offset == boundary:
                        result = self.review()
                        self.assertEqual((result["status"], result["timelyCompleteDays"]), ("DEMO_ONLY", 29))
                        self.assertEqual(result["calendar"][-1]["status"], "MISSING_EVIDENCE")
                    else:
                        with self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
                            self.review()

    def test_retry_window_between_intermediate_states_even_before_a_full_report(self):
        self.add(0, TICK, "running", attempts=2, updated="2020-02-14T19:58:00Z")
        self.add(0, status="running", attempts=1, updated="2020-02-14T19:57:30Z")
        with self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
            self.review()

    def test_retry_window_from_creation_including_last_recovery(self):
        for status, attempts, error, minimum in (
            ("completed", 2, None, 30_000_001),
            ("cancelled", 3, None, 60_000_002),
            ("failed", 3, "DISK_BUSY", 60_000_002),
            ("failed", 3, "INTERRUPTED", 90_000_003),
        ):
            for elapsed in (minimum, minimum - 1):
                self.entries.clear()
                created = DUE - timedelta(hours=8)
                self.add(0, status=status, attempts=attempts, error=error,
                         updated=(created + elapsed * TICK).isoformat())
                with self.subTest(status=status, error=error, us=elapsed):
                    if elapsed == minimum:
                        self.assertEqual(self.review()["timelyCompleteDays"], int(status == "completed"))
                    else:
                        with self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
                            self.review()

    def test_retry_window_rejects_impossible_counters_and_counts_one_terminal_transition(self):
        for state, attempts in (("running", 0), ("failed", 0), ("queued", 1)):
            self.entries.clear()
            self.add(0, status=state, attempts=attempts, updated="2020-02-14T19:00:00Z")
            with self.subTest(state=state), self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
                self.review()
        self.entries.clear()
        for delay in (TICK, 2 * TICK):
            self.add(0, delay, "failed", attempts=3, error="INTERRUPTED")
        self.add(0, 3 * TICK, "running", attempts=3, updated="2020-02-14T19:59:29.999999Z")
        result = self.review()
        self.assertEqual((result["observations"], result["calendar"][0]["status"]), (3, "INCOMPLETE"))

    def test_restart_counts_are_monotone_even_without_a_terminal_result(self):
        self.add(0, TICK, "running", attempts=2, progress=1, updated="2020-02-14T19:58:00Z")
        self.add(0, status="running", attempts=1, progress=70, updated="2020-02-14T19:57:00Z")
        self.assertEqual(self.review()["calendar"][0]["status"], "INCOMPLETE")
        self.add(0, -TICK, "running", attempts=1, updated="2020-02-14T19:59:00Z")
        with self.assertRaisesRegex(DataError, "CALENDAR_CONFLICT"):
            self.review()

    def test_non_demo_scope_still_requires_operator_review(self):
        self.book["scope"] = "observation"
        for i in range(29):
            self.add(i, test=False)
        result = self.review()
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertFalse(result["accepted"])
        (self.root / "SYNTHETIC-DEMO.txt").touch()
        with self.assertRaisesRegex(DataError, "CALENDAR_SCOPE"):
            self.review()

    def test_night_link_is_checked_and_preserved(self):
        job = self.add(0, test=False)
        self.book["scope"] = "observation"
        body = {k: v for k, v in job.items() if k not in ("progress", "error")}
        for update in ({}, {"attempts": 2}):
            raw = m.compact(dict(schema=1, scope="observation", test=False, job=dict(body, **update)))
            folder = self.root / "reports" / "night-evidence" / sha(raw)
            folder.mkdir(parents=True)
            (folder / "night.json").write_bytes(raw)
            self.entries[0]["nightEvidence"] = sha(raw)
            if update:
                with self.assertRaisesRegex(DataError, "MORNING_NIGHT_JOB"):
                    self.review()
            else:
                audit = self.review()["calendar"][0]["checks"][0]
                self.assertEqual(audit["nightEvidence"], sha(raw))

    def test_invalid_key_paths_and_cross_day_substitution(self):
        self.add(0)
        for change in (dict(day=str(FIRST + DAY)), dict(day=str(FIRST + 30 * DAY)),
                       dict(state="../private.json"), dict(state=str(self.path)), dict(nightEvidence=None),
                       dict(stateSha256="a" * 64), dict(unknown=1)):
            with self.subTest(change=change), patch.dict(self.entries[0], change), self.assertRaises(DataError):
                self.review()

    def test_command_pins_index_and_never_repairs_missing_receipts(self):
        self.add(0)
        raw = m.compact(self.book)
        args = ["--root", str(self.root), "--index", str(self.path), "--first-day", str(FIRST), "--sha256"]
        self.path.write_bytes(raw)
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()), patch("morning.utc_clock", return_value=DUE):
            self.assertEqual(mc.main(args + [sha(raw)]), 1)
            self.assertEqual(json.loads(out.getvalue())["timelyCompleteDays"], 1)
            self.assertEqual(mc.main(args + ["a" * 64]), 2)
            receipt = next(self.root.glob("morning/*/receipt.json"))
            receipt.unlink()
            self.assertEqual(mc.main(args + [sha(raw)]), 2)
            self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
