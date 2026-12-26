"""Synthetic morning indexes. The original L27 fixture issues every receipt."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_history import vision
import test_morning_calendar as examples  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import morning_index as tool  # noqa: E402


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.sample = examples.CalendarTests()
        self.addCleanup(self.sample.doCleanups)
        self.sample.setUp()
        self.root = self.sample.root
        self.one = self.root / "one.local.json"
        self.two = self.root / "two.local.json"
        self.common = ["--root", str(self.root), "--first-day", str(examples.FIRST), "--scope", "demo"]

    def invoke(self, action, *options, fail=None, process=False):
        args = [action, *self.common, *map(str, options)]
        if process:
            run = subprocess.run([sys.executable, "-I", "-B", tool.__file__, *args],
                                 text=True, capture_output=True, timeout=30)
            code, out, err = run.returncode, run.stdout, run.stderr
        else:
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = tool.main(args)
            out, err = stdout.getvalue(), stderr.getvalue()
        if fail:
            expected = fail if isinstance(fail, dict) else {"error": fail}
            self.assertEqual((code, out, json.loads(err)), (2, "", expected))
        else:
            self.assertEqual((code, err), (0, ""))
            return json.loads(out)

    def inputs(self, target):
        entry = self.sample.entries[-1]
        return ["--index", target, "--state", self.root / entry["state"],
                "--state-sha256", entry["stateSha256"], "--observation", entry["observation"]]

    def start(self, *options, **kwargs):
        result = self.invoke("start", *self.inputs(self.one), *options, **kwargs)
        self.before = ["--previous", self.one, "--previous-sha256", result["sha256"]]
        self.assertEqual(result["sha256"], vision.sha(self.one.read_bytes()))
        return result

    def compare(self, **kwargs):
        return self.invoke("compare", *self.before, "--index", self.two, "--sha256",
                           vision.sha(self.two.read_bytes()), **kwargs)

    def test_create_append_and_reorder_do_not_publish_or_repair_receipts(self):
        self.sample.add(0, status="absent")
        first = self.start(process=True)
        self.assertEqual((first["retained"], first["added"], first["accepted"]), (0, 1, False))
        self.assertEqual(first["calendarStatus"], "TIMING_FAILED")
        self.sample.add(0, delta=examples.TICK)
        with patch.object(tool.morning, "publish", side_effect=AssertionError):
            second = self.invoke("append", *self.before, *self.inputs(self.two))
            self.assertEqual(second["previousSha256"], first["sha256"])
            self.assertEqual((second["observations"], second["added"], second["retained"]), (2, 1, 1))
            self.assertEqual(self.compare(process=True), dict(second, status="INDEX_COMPARED"))
            self.assertEqual(vision.sha(self.one.read_bytes()), first["sha256"])
            book = json.loads(self.two.read_bytes())
            book["observations"].reverse()
            self.two.write_bytes(vision.encode(book))
            self.assertEqual(self.compare()["retained"], 1)
            book["observations"].pop()
            self.two.write_bytes(vision.encode(book))
            self.compare(fail="INDEX_CHANGED")

    def test_removal_of_confirmed_night_link_is_not_an_extension(self):
        job = self.sample.add(0, test=False)
        self.common[-1] = "observation"
        body = {k: v for k, v in job.items() if k not in ("progress", "error")}
        raw = tool.morning.compact(dict(schema=1, scope="observation", test=False, job=body))
        folder = self.root / "reports" / "night-evidence" / vision.sha(raw)
        folder.mkdir(parents=True)
        (folder / "night.json").write_bytes(raw)
        self.start("--night-evidence", vision.sha(raw))
        self.two.write_bytes(vision.encode(dict(self.sample.book, scope="observation")))
        self.compare(fail="INDEX_CHANGED")

    def test_wrong_date_scope_previous_pin_and_duplicate_leave_nothing(self):
        self.sample.add(0)
        self.start()
        self.invoke("append", *self.before, *self.inputs(self.two), fail="CALENDAR_DUPLICATE")
        self.sample.add(1)
        self.invoke("append", *self.before[:-1], "0" * 64, *self.inputs(self.two), fail="DIGEST_MISMATCH")
        self.common[-1] = "observation"
        self.invoke("append", *self.before, *self.inputs(self.two), fail="CALENDAR_SCOPE")
        self.common[-1] = "demo"
        self.common[3] = str(examples.FIRST + vision.DAY)
        self.invoke("append", *self.before, *self.inputs(self.two), fail="CALENDAR_START")
        self.common[3] = str(examples.FIRST)
        self.sample.add(30)
        self.invoke("append", *self.before, *self.inputs(self.two), fail="CALENDAR_DAY")
        self.assertFalse(self.two.exists())
        self.assertFalse(list(self.root.glob(".pending-index-*")))

    def test_missing_old_evidence_wrong_state_and_folder_fail_closed(self):
        self.sample.add(0)
        self.start()
        self.sample.add(1)
        other = self.root / "different"
        other.mkdir()
        self.invoke("append", *self.before, *self.inputs(other / self.two.name), fail="INDEX_FOLDER")
        options = self.inputs(self.two)
        options[5] = self.sample.entries[0]["stateSha256"]
        self.invoke("append", *self.before, *options, fail="DIGEST_MISMATCH")
        (self.root / self.sample.entries[0]["state"]).unlink()
        self.invoke("append", *self.before, *self.inputs(self.two), fail="CALENDAR_PATH")
        self.assertFalse(self.two.exists())

    def test_pin_rejects_bad_inputs_before_publication(self):
        self.sample.add(0)
        first = self.start()
        args = [*self.before, "--index", self.two]
        pair = ["--snapshot", examples.FIRST, "a" * 64]
        self.invoke("pin", *args, *pair, *pair, fail="INDEX_SNAPSHOT_DUPLICATE")
        self.invoke("pin", *args, *pair[:-1], "invalid", fail="INVALID_ID")
        self.invoke("pin", *self.before[:-1], "0" * 64, "--index", self.two, fail="DIGEST_MISMATCH")
        other = self.root / "other"
        other.mkdir()
        self.invoke("pin", *self.before, "--index", other / self.two.name, fail="INDEX_FOLDER")
        self.invoke("pin", *self.before, "--index", self.one, fail="INDEX_DESTINATION")
        self.assertEqual(vision.sha(self.one.read_bytes()), first["sha256"])
        self.assertFalse(self.two.exists())
        self.assertFalse(list(self.root.glob(".pending-index-*")))

    def test_pin_requires_replay_even_without_finished_jobs(self):
        self.sample.add(0, status="absent")
        first = self.start()
        args = [*self.before, "--index", self.two]
        if hasattr(tool.calendar, "replay_days"):
            result = self.invoke("pin", *args, process=True)
            self.assertEqual(result["replay"], dict(days=0, versions=0, variants=0))
            self.assertEqual(json.loads(self.two.read_bytes())["snapshots"], {})
            self.assertEqual(self.compare()["retained"], 1)
            back = ["--previous", self.two, "--previous-sha256", result["sha256"]]
            self.invoke("compare", *back, "--index", self.one, "--sha256", first["sha256"],
                        fail="INDEX_DOWNGRADE")
            self.invoke("pin", *back, "--index", self.root / "three.local.json", fail="INDEX_VERSION")
        else:
            self.invoke("pin", *args, process=True, fail="CALENDAR_INDEX")
            self.assertFalse(self.two.exists())
        self.assertEqual(vision.sha(self.one.read_bytes()), first["sha256"])
        self.assertFalse(list(self.root.glob(".pending-index-*")))

    def test_pin_never_publishes_an_unverified_upgrade(self):
        self.sample.add(0, status="absent")
        self.start()
        old = tool.calendar.review(self.root, self.one, self.before[-1], examples.FIRST)
        args = [*self.before, "--index", self.two]
        with patch.object(tool.calendar, "review", return_value=old):
            self.invoke("pin", *args, fail="INDEX_REPLAY_REQUIRED")
        changed = dict(old, schema="morning-review-v2", replay=dict(days=0, versions=0, variants=0),
                       calendar=[dict(row, checks=[]) for row in old["calendar"]])
        with patch.object(tool.calendar, "review", side_effect=[old, changed]):
            self.invoke("pin", *args, fail="INDEX_CHANGED")
        self.assertFalse(self.two.exists())
        self.assertFalse(list(self.root.glob(".pending-index-*")))

    @unittest.skipUnless(hasattr(tool.calendar, "replay_days"), "requires L27 calendar v2")
    def test_pin_preserves_all_observations_and_replays_each_completed_day_once(self):
        self.sample.add(0)
        self.sample.add(0, delta=examples.TICK)
        self.sample.add(1, dataset="b" * 64, model=False)
        self.sample.add(2, status="absent")
        raw = tool.morning.compact(self.sample.book)
        self.one.write_bytes(raw)
        self.before = ["--previous", self.one, "--previous-sha256", vision.sha(raw)]
        args = [*self.before, "--index", self.two]
        first, second = examples.FIRST, examples.FIRST + vision.DAY
        a, b = ["--snapshot", first, "a" * 64], ["--snapshot", second, "b" * 64]
        with patch.object(tool.morning, "read_dataset", side_effect=AssertionError):
            self.invoke("pin", *args, *a, fail="CALENDAR_SNAPSHOTS")
            self.invoke("pin", *args, *a, *b, "--snapshot", second + vision.DAY, "a" * 64,
                        fail="CALENDAR_SNAPSHOTS")
            self.invoke("pin", *args, *a, *b[:-1], "a" * 64, fail=f"MORNING_SNAPSHOT_ID@{second}")
        self.invoke("pin", *args, *a, *b, fail=f"MORNING_SNAPSHOT_INPUT@{first}")
        self.assertFalse(self.two.exists())
        self.assertFalse(list(self.root.glob(".pending-index-*")))
        with (patch.object(tool.morning, "read_dataset", side_effect=lambda root, pin: {"BTC/USDT": pin}),
              patch.object(tool.morning, "check_execution") as replay):
            result = self.invoke("pin", *args, *b, *a)
        self.assertEqual(replay.call_count, 9)
        self.assertEqual(result["replay"], dict(days=2, versions=2, variants=9))
        self.assertEqual((result["retained"], result["added"], result["accepted"]), (4, 0, False))
        self.assertEqual(result["sha256"], vision.sha(self.two.read_bytes()))
        self.assertEqual(json.loads(self.two.read_bytes()), dict(self.sample.book, schema="morning-calendar-v2",
                                                                snapshots={str(first): a[-1], str(second): b[-1]}))
        self.assertEqual(self.one.read_bytes(), raw)

    def test_cleanup_failure_cannot_mask_a_digest_mismatch(self):
        self.sample.add(0)
        args = self.inputs(self.one)
        args[5] = "0" * 64
        with patch.object(Path, "unlink", side_effect=PermissionError("private")):
            self.invoke("start", *args, fail="DIGEST_MISMATCH")
        self.assertFalse(self.one.exists())
        self.assertEqual(len(list(self.root.glob(".pending-index-*"))), 1)

    def test_cleanup_failure_after_link_returns_the_verified_pin_for_recovery(self):
        self.sample.add(0)
        first = self.start()
        self.sample.add(1)
        options = [*self.before, *self.inputs(self.two)]
        raw = tool.morning.compact(self.sample.book)
        pin = vision.sha(raw)
        with patch.object(Path, "unlink", side_effect=PermissionError("private")):
            self.invoke("append", *options, fail=dict(error="INDEX_CLEANUP", published=True, sha256=pin))
        remaining, = self.root.glob(".pending-index-*")
        self.assertTrue(remaining.samefile(self.two))
        self.invoke("append", *options, fail="INDEX_DESTINATION")
        self.assertEqual(self.two.read_bytes(), raw)
        self.assertEqual(self.compare()["previousSha256"], first["sha256"])
        remaining.unlink()
        self.assertEqual(self.compare()["sha256"], pin)

    def test_failed_cleanup_cannot_hide_a_write_error_or_claim_publication(self):
        self.sample.add(0)
        with patch.object(Path, "unlink", side_effect=PermissionError("private")), \
                patch.object(tool.os, "fsync", side_effect=OSError(errno.ENOSPC, "private")):
            self.invoke("start", *self.inputs(self.one), fail="DISK_LIMIT")
        self.assertFalse(self.one.exists())
        self.assertEqual(len(list(self.root.glob(".pending-index-*"))), 1)

    def test_occupied_target_and_failed_flush_never_publish_a_partial_index(self):
        self.sample.add(0)
        with patch.object(tool.os, "fsync", side_effect=OSError(errno.ENOSPC, "private")):
            self.invoke("start", *self.inputs(self.one), fail="DISK_LIMIT")
        self.assertFalse(self.one.exists())
        link = tool.os.link

        def compete(path, target):
            target.write_bytes(b"other writer")
            link(path, target)

        with patch.object(tool.os, "link", compete):
            self.invoke("start", *self.inputs(self.one), fail="INDEX_DESTINATION")
        self.invoke("start", *self.inputs(self.one), fail="INDEX_DESTINATION")
        self.assertEqual(self.one.read_bytes(), b"other writer")
        self.assertFalse(list(self.root.glob(".pending-index-*")))


if __name__ == "__main__":
    unittest.main()
