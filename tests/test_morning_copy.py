"""Portable L27 copies on synthetic receipts. No database or task scheduler."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bundle_alias import directory_alias
from test_history import vision
import test_morning_calendar as examples

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import morning_copy as copy  # noqa: E402


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.sample = examples.CalendarTests()
        self.addCleanup(self.sample.doCleanups)
        self.sample.setUp()
        self.root = self.sample.root
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.dest = self.base / "copy"
        self.index = self.sample.path
        self.first = examples.FIRST

    def pin(self):
        data = vision.encode(self.sample.book)
        self.index.write_bytes(data)
        return vision.sha(data)

    def invoke(self, *args, fail=None, process=False):
        args = list(map(str, args))
        if process:
            run = subprocess.run([sys.executable, "-I", "-B", copy.__file__, *args],
                                 text=True, capture_output=True, timeout=30)
            code, out, err = run.returncode, run.stdout, run.stderr
        else:
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = copy.main(args)
            out, err = stdout.getvalue(), stderr.getvalue()
        if fail:
            self.assertEqual((code, out, json.loads(err)), (3, "", {"error": fail}))
            self.assertFalse(list(self.base.glob(".pending-morning-*")))
        else:
            self.assertEqual((code, err), (0, ""))
            return json.loads(out)

    def create(self, digest=None, scope="demo", dest=None, first=None, **options):
        return self.invoke("create", "--root", self.root, "--index", self.index,
                           "--sha256", digest or self.pin(), "--destination", dest or self.dest,
                           "--first-day", first or self.first, "--scope", scope, **options)

    def verify(self, digest, **options):
        return self.invoke("verify", "--root", self.dest, "--sha256", digest, **options)

    def change_after_calendar(self, relative):
        review = copy.calendar.review

        def changed(archive, *args):
            result = review(archive, *args)
            if archive.stage is None:
                path = archive.root / relative
                raw = path.read_bytes()
                path.write_bytes(b"!" + raw[1:])
            return result

        self.enterContext(patch.object(copy.calendar, "review", side_effect=changed))

    def test_morning_copy_below_directory_alias(self):
        self.sample.add(0)
        real = self.base / "physical"
        real.mkdir()
        alias = directory_alias(self.base / "alias", real)
        self.dest = alias / "copy"
        digest = self.create()["manifestSha256"]
        self.assertEqual(self.verify(digest)["status"], "MORNING_COPY_VERIFIED")
        link = directory_alias(self.base / "direct", self.dest)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
            copy.verify(link, digest)

    def test_changed_evidence_index_blocks_morning_publication(self):
        self.sample.add(0)
        self.change_after_calendar(copy.EVIDENCE / copy.INDEX)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CHANGED"):
            copy.create(self.root, self.index, self.pin(), self.first, "demo", self.dest)
        self.assertFalse(self.dest.exists())

    def test_changed_manifest_rejected_during_calendar_review(self):
        self.sample.add(0)
        record = self.create()
        self.change_after_calendar(copy.MANIFEST)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CHANGED"):
            copy.verify(self.dest, record["manifestSha256"])

    def test_move_without_originals_and_read_using_regular_calendar(self):
        self.sample.add(0)
        self.sample.add(0, examples.TICK)
        self.sample.add(1, status="absent")
        self.index = self.base / "inputs" / "list.json"
        folder = self.index.parent / "утро 1"
        folder.mkdir(parents=True)
        for entry in self.sample.entries:
            path = self.root / entry["state"]
            target = folder / path.name
            target.write_bytes(path.read_bytes())
            entry["state"] = target.relative_to(self.index.parent).as_posix()
        (folder / "private.txt").write_bytes(b"omit")
        (self.root / copy.DEMO).write_bytes(b"omit notes")
        (self.root / "current.json").write_bytes(b"omit")
        pin = self.pin()
        expected = copy.calendar.review(self.root, self.index, pin, self.first)
        result = self.create(pin, process=True)
        self.assertEqual(result["status"], "MORNING_COPY_CREATED")
        self.assertEqual((result["indexSha256"], result["observations"], result["accepted"]), (pin, 3, False))
        self.assertEqual(result["manifestSha256"], self.create(pin, dest=self.base / "again")["manifestSha256"])
        self.root.rename(self.base / "offline")
        self.index.parent.rename(self.base / "old")
        self.dest = self.dest.rename(self.base / "moved")
        checked = self.verify(result["manifestSha256"], process=True)
        self.assertEqual(checked, dict(result, status="MORNING_COPY_VERIFIED"))
        index = self.dest / copy.EVIDENCE / copy.INDEX
        actual = copy.calendar.review(self.dest, index, pin, self.first)
        self.assertEqual(actual["calendar"], expected["calendar"])
        self.assertEqual(len(list(index.parent.rglob("*.json"))), 3)
        self.assertEqual((self.dest / copy.DEMO).read_bytes(), copy.LABEL)
        self.assertFalse((self.dest / "current.json").exists())
        self.assertFalse(list(self.dest.rglob("private.txt")))
        self.assertEqual(len([p for p in self.dest.rglob("*") if p.is_file()]), result["files"] + 1)

    def test_observation_keeps_linked_night_and_rejects_marker(self):
        job = self.sample.add(0, test=False)
        self.sample.book["scope"] = "observation"
        body = {k: v for k, v in job.items() if k not in ("progress", "error")}
        raw = examples.m.compact(dict(schema=1, scope="observation", test=False, job=body))
        path = Path("reports") / "night-evidence" / vision.sha(raw) / "night.json"
        (self.root / path.parent).mkdir(parents=True)
        (self.root / path).write_bytes(raw)
        self.sample.entries[0]["nightEvidence"] = vision.sha(raw)
        result = self.create(scope="observation")
        self.assertEqual((self.dest / path).read_bytes(), raw)
        self.assertFalse((self.dest / copy.DEMO).exists())
        (self.dest / copy.DEMO).write_bytes(copy.LABEL)
        self.verify(result["manifestSha256"], fail="CALENDAR_SCOPE")
        (self.dest / copy.DEMO).unlink()
        (self.dest / path).unlink()
        self.verify(result["manifestSha256"], fail="BUNDLE_IO")

    def test_bad_pins_scope_start_state_or_report_publish_nothing(self):
        self.sample.add(0)
        pin = self.pin()
        self.create("0" * 64, fail="DIGEST_MISMATCH")
        self.create(pin, scope="observation", fail="CALENDAR_SCOPE")
        self.create(pin, first=self.first - vision.DAY, fail="CALENDAR_START")
        entry = self.sample.entries[0]
        for name in ("../private.json", "bad./state.json", copy.INDEX):
            with patch.dict(entry, state=name):
                self.create(fail="CALENDAR_PATH")
        with patch.dict(entry, stateSha256="a" * 64):
            self.create(fail="DIGEST_MISMATCH")
        next(self.root.rglob("report.md")).write_bytes(b"changed")
        self.create(fail="DIGEST_MISMATCH")
        self.assertFalse(self.dest.exists())

    def test_external_manifest_pin_and_exact_membership(self):
        self.sample.add(0, status="absent")
        result = self.create()
        pin = result["manifestSha256"]
        self.verify("b" * 64, fail="DIGEST_MISMATCH")
        extra = self.dest / "morning" / "unknown"
        extra.mkdir()
        self.verify(pin, fail="BUNDLE_CONTENTS")
        extra.rmdir()
        path = self.dest / copy.MANIFEST
        info = json.loads(path.read_bytes())
        info["files"]["../../unrelated"] = {}
        path.write_bytes(vision.encode(info))
        self.verify(pin, fail="DIGEST_MISMATCH")
        self.verify(vision.sha(path.read_bytes()), fail="BUNDLE_INDEX")
        next(self.dest.rglob("report.md")).write_bytes(b"edited")
        self.verify(vision.sha(path.read_bytes()), fail="DIGEST_MISMATCH")

    def test_repeated_read_must_see_same_bytes(self):
        self.sample.add(0)
        read = Path.read_bytes
        calls = 0

        def changed(path):
            nonlocal calls
            if path.name == "receipt.json":
                calls += 1
                if calls > 1:
                    return b"changed"
            return read(path)

        with patch.object(Path, "read_bytes", changed):
            self.create(fail="BUNDLE_CHANGED")
        self.assertFalse(self.dest.exists())

    def test_publication_refuses_occupied_destinations_even_after_staging(self):
        self.sample.add(0, status="absent")
        self.create(dest=self.root / "inside", fail="BUNDLE_DESTINATION")
        publish = copy.publish_new

        def compete(stage, dest, code):
            dest.mkdir()
            publish(stage, dest, code)

        with patch.object(copy, "publish_new", compete):
            self.create(fail="BUNDLE_DESTINATION")
        self.create(fail="BUNDLE_DESTINATION")
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_disk_error_and_damaged_stage_leave_nothing(self):
        self.sample.add(0, status="absent")
        pin = self.pin()
        with patch.object(Path, "write_bytes", side_effect=OSError(errno.ENOSPC, "private")):
            self.create(pin, fail="DISK_LIMIT")
        write = Path.write_bytes

        def damage(path, data):
            if path.name == copy.MANIFEST:
                next(path.parent.rglob("report.md")).write_bytes(b"edited")
            return write(path, data)

        with patch.object(Path, "write_bytes", damage):
            self.create(pin, fail="DIGEST_MISMATCH")
        self.assertFalse(self.dest.exists())

    def test_symlink_to_valid_state_rejected(self):
        self.sample.add(0, status="absent")
        entry = self.sample.entries[0]
        link = self.root / "linked.json"
        try:
            link.symlink_to(self.root / entry["state"])
        except OSError as error:
            self.skipTest(str(error))
        entry["state"] = link.name
        self.create(fail="BUNDLE_PATH")
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
