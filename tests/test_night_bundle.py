"""Portable three-night evidence never runs the scheduler or touches a database."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_night_series as nights
import night_bundle as bundle
from vision import DataError, encode, sha


class NightBundle(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = nights.NightSeriesTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "copy"
        self.root = fixture.root
        self.journal = fixture.journal
        self.enterContext(patch.object(nights.night, "task_info", side_effect=AssertionError))
        self.enterContext(patch.object(nights.night, "HTTPConnection", side_effect=AssertionError))

    def save(self):
        self.journal.write_bytes(encode(self.fixture.book))
        return bundle.create(self.root, self.journal, sha(self.journal.read_bytes()), self.dest)

    def change_after_review(self, mutation):
        review = bundle.series.review

        def changed(root, *args):
            result = review(root, *args)
            mutation(root)
            return result

        self.enterContext(patch.object(bundle.series, "review", side_effect=changed))

    def test_journal_replaced_after_review_prevents_publication(self):
        def change(root):
            path = root / bundle.JOURNAL
            data = path.read_bytes()
            path.write_bytes(b"!" + data[1:])

        self.change_after_review(change)
        with self.assertRaisesRegex(DataError, "NIGHT_BUNDLE_CHANGED"):
            self.save()
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_manifest_changed_after_review_rejected(self):
        result = self.save()
        self.change_after_review(lambda root: (root / bundle.INDEX).write_bytes(b"{}"))
        with self.assertRaisesRegex(DataError, "NIGHT_BUNDLE_CHANGED"):
            bundle.verify(self.dest, result["manifestSha256"])

    def test_extra_file_after_observation_review_prevents_publication(self):
        self.fixture.observe()
        self.change_after_review(lambda root: (root / "unexpected.txt").touch())
        with self.assertRaisesRegex(DataError, "BUNDLE_CONTENTS"):
            self.save()
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_detail_lost_after_review_cli_returns_no_private_path(self):
        record = self.save()
        self.change_after_review(lambda root: next(root.glob("search/*/summary.json")).unlink())
        out = io.StringIO()
        with redirect_stdout(out):
            rc = bundle.main(["verify", "--root", str(self.dest),
                              "--sha256", record["manifestSha256"]])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out.getvalue()), dict(status="NIGHT_BUNDLE_CHANGED", accepted=False))

    def test_relocated_demo_excludes_other_data(self):
        (self.root / "note.txt").write_bytes(b"unused")
        (self.root / bundle.DEMO).write_bytes(b"local remarks")
        record = self.save()
        self.assertEqual(record["files"], 26)
        self.assertEqual(record["review"]["status"], "DEMO_CONSISTENT")
        self.assertFalse(record["accepted"])
        self.assertFalse((self.dest / "note.txt").exists())
        self.assertFalse((self.dest / "versions").exists())
        self.assertEqual((self.dest / bundle.DEMO).read_bytes(), bundle.LABEL)
        moved = self.dest.rename(self.dest.with_name("moved"))
        self.journal.unlink()
        self.assertEqual(bundle.verify(moved, record["manifestSha256"]), record)
        self.assertNotIn("private", json.dumps(record))

    def test_observation_includes_source_and_rejects_missing_manifest(self):
        self.fixture.observe()
        source = next(self.root.glob("versions/*/manifest.json"))
        raw = source.read_bytes()
        source.unlink()
        with self.assertRaises(FileNotFoundError):
            self.save()
        self.assertFalse(self.dest.exists())
        source.write_bytes(raw)
        record = self.save()
        self.assertEqual(record["review"]["status"], "REVIEW_REQUIRED")
        self.assertFalse(record["review"]["accepted"])
        self.assertEqual(record["review"]["sourceCheck"], "MANIFEST_CHECKED")
        self.assertEqual(record["files"], 28)

    def test_operator_windows_checked_before_publication(self):
        self.fixture.items[2]["until"] = self.fixture.items[2]["from"]
        with self.assertRaisesRegex(bundle.AuditError, "RESTART_WINDOW"):
            self.save()
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_rejects_extra_or_changed_files_and_incorrect_pin(self):
        pin = self.save()["manifestSha256"]
        extra = self.dest / "search" / "other"
        extra.mkdir()
        with self.assertRaisesRegex(DataError, "BUNDLE_CONTENTS"):
            bundle.verify(self.dest, pin)
        extra.rmdir()
        with self.assertRaisesRegex(DataError, "NIGHT_INDEX_HASH"):
            bundle.verify(self.dest, "a" * 64)
        next(self.dest.glob("search/*/summary.json")).write_bytes(b"{}")
        with self.assertRaisesRegex(DataError, "NIGHT_FILE_HASH"):
            bundle.verify(self.dest, pin)
        with self.assertRaisesRegex(DataError, "NIGHT_DESTINATION"):
            self.save()

    def test_hard_link_and_marker_conflict(self):
        try:
            os.link(self.fixture.path(0), self.root / "alias")
        except OSError:
            self.skipTest("Hard links unavailable")
        with self.assertRaisesRegex(DataError, "RELEASE_CONFLICT"):
            self.save()
        (self.root / "alias").unlink()
        self.fixture.observe()
        (self.root / bundle.DEMO).write_bytes(bundle.LABEL)
        with self.assertRaisesRegex(bundle.AuditError, "SCOPE_MISMATCH"):
            self.save()

    def test_cli_fails_without_private_paths_on_modified_journal(self):
        self.journal.write_bytes(b"{}")
        out = io.StringIO()
        with redirect_stdout(out):
            code = bundle.main(
                [
                    "create",
                    "--root",
                    str(self.root),
                    "--journal",
                    str(self.journal),
                    "--sha256",
                    "1" * 64,
                    "--destination",
                    str(self.dest),
                ]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue()), dict(status="NIGHT_FILE_HASH", accepted=False))
        self.assertFalse(self.dest.exists())
