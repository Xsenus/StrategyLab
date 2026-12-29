"""Recreate a minimal Forward installation from synthetic hourly archives."""

from contextlib import redirect_stdout
from datetime import date, timedelta
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import forward_copy as copy
from dataset import publish
import forward
import forward_feed as feed
import forward_rules as rules
from test_forward_feed import archives, daily
from vision import DataError


class ForwardCopy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.dest = Path(self.enterContext(TemporaryDirectory())) / "private"
        first = date(2026, 11, 1)
        self.enterContext(patch.object(feed, "FIRST", first))
        self.enterContext(patch.object(feed, "MONTHS", ("2026-11",)))
        self.enterContext(patch.object(feed, "ASSETS", ("BTC",)))
        self.enterContext(patch.object(feed, "_today", return_value=date(2026, 12, 31)))
        self.enterContext(patch.object(rules, "START", first))
        self.enterContext(patch.object(feed, "_get", side_effect=AssertionError("online")))
        self.cache = self.root / "forward" / "market" / "cache" / "BTC"
        self.save(
            "2026-11",
            [row for i in range(30) for row in daily((first + timedelta(days=i)).isoformat())],
        )
        train, bars = self.snapshot("2026-12-01")
        item = dict(training=train, prefix=rules.fingerprint(bars, rules.CUT))
        self.plan = dict(schema="forward-plan-v1", rows={"BTC": item})
        _, self.key = forward.write(self.root / "forward" / "plan", self.plan)
        for i in range(27):
            day = (rules.CUT + timedelta(days=i)).isoformat()
            self.save(day, daily(day))
        self.pin, _ = self.snapshot("2026-12-28")
        self.day = "2026-12-28"
        self.report = dict(
            schema="forward-v1",
            previous=None,
            plan=self.key,
            day=self.day,
            snapshots={"BTC": self.pin},
        )
        self.reports = self.root / "forward" / "reports"
        _, self.digest = forward.write(self.reports / self.day, self.report)
        forward.write(self.reports / "2026-12-29", {"unrelated": True})

    def save(self, period, rows):
        blobs = archives(period, rows)
        publish(self.cache / period, {Path(path).name: data for path, data in blobs.items()})

    def snapshot(self, until):
        raw, bars = feed._collect(self.root, "BTC", until, None)
        digest = feed.sha(raw)
        publish(self.root / "forward" / "market" / "snapshots" / digest, {"manifest.json": raw})
        return digest, bars

    def build(self):
        return copy.create(self.root, self.day, self.digest, self.dest)

    def test_only_pinned_files_deduplicated_and_verifiable_after_move(self):
        (self.root / "private.txt").write_bytes(b"notes")
        result = self.build()
        self.assertEqual(result["snapshots"], 2)
        self.assertEqual(result["files"], 2 + 2 + 2 + 28 * 2)
        self.assertFalse((self.dest / "private.txt").exists())
        self.assertFalse((self.dest / "forward" / "reports" / "2026-12-29").exists())
        moved = self.dest.rename(self.dest.with_name("other"))
        next(self.cache.rglob("*.zip")).unlink()
        self.assertEqual(copy.verify(moved, result["manifestSha256"]), result)
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_INDEX"):
            copy.verify(moved, self.digest)
        (moved / "unused").write_bytes(b"")
        with self.assertRaisesRegex(DataError, "BUNDLE_CONTENTS"):
            copy.verify(moved, result["manifestSha256"])

    def test_normalized_demo_scope_survives_transfer(self):
        (self.root / copy.DEMO).write_bytes(b"private note")
        info = self.build()
        self.assertTrue(info["demoMarker"])
        self.assertEqual((self.dest / copy.DEMO).read_bytes(), copy.LABEL)
        (self.dest / copy.DEMO).unlink()
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_CONTENT"):
            copy.verify(self.dest, info["manifestSha256"])

    def test_corrupt_or_missing_proof_leaves_no_partial_copy(self):
        path = next(self.cache.rglob("*.CHECKSUM"))
        path.write_bytes(b"wrong")
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(list(self.dest.parent.iterdir()), [])
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.build()
        self.assertFalse(self.dest.exists())

    def test_wrong_archive_or_root_never_overwrites_existing_data(self):
        self.dest.mkdir()
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_DESTINATION"):
            self.build()
        self.dest.rmdir()
        next(self.cache.rglob("*.zip")).write_bytes(b"wrong")
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_HASH"):
            self.build()
        self.assertFalse(self.dest.exists())
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_DESTINATION"):
            copy.create(self.root, self.day, self.digest, self.root / "new")

    def change_during_last_snapshot(self, relative):
        load = feed.load
        changed = []

        def wrapped(root, asset, digest):
            bars = load(root, asset, digest)
            if digest == self.pin and not changed:
                path = root / relative
                raw = path.read_bytes()
                # Replace a byte in an already inspected file, keeping its length.
                path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                changed.append(path)
            return bars

        self.enterContext(patch.object(feed, "load", side_effect=wrapped))
        return changed

    def test_plan_changed_during_replay_blocks_publication(self):
        changed = self.change_during_last_snapshot("forward/plan/report.json")
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_CHANGED"):
            self.build()
        self.assertEqual(len(changed), 1)
        self.assertEqual(list(self.dest.parent.iterdir()), [])
        self.assertEqual(forward.read(self.root / "forward" / "plan")[1], self.key)

    def test_index_changed_during_verify_cannot_return_old_pin(self):
        info = self.build()
        changed = self.change_during_last_snapshot(copy.INDEX)
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_CHANGED"):
            copy.verify(self.dest, info["manifestSha256"])
        self.assertEqual(changed, [self.dest / copy.INDEX])

    def test_same_size_demo_label_change_is_not_silently_accepted(self):
        (self.root / copy.DEMO).write_bytes(copy.LABEL)
        info = self.build()
        changed = self.change_during_last_snapshot(copy.DEMO)
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_CHANGED"):
            copy.verify(self.dest, info["manifestSha256"])
        self.assertEqual(changed, [self.dest / copy.DEMO])

    def test_receipt_deleted_during_last_snapshot_returns_change_code(self):
        load = feed.load

        def changed(root, asset, digest):
            bars = load(root, asset, digest)
            if digest == self.pin:
                (root / "forward" / "plan" / "sha256").unlink()
            return bars

        with patch.object(feed, "load", side_effect=changed):
            with self.assertRaisesRegex(DataError, "FORWARD_COPY_CHANGED"):
                self.build()
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_bad_hash_at_cli_and_mismatched_day(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = copy.main(
                [
                    "create",
                    self.day,
                    "--sha256",
                    "1" * 64,
                    "--root",
                    str(self.root),
                    "--destination",
                    str(self.dest),
                ]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "FORWARD_PIN")
        later = "2026-12-31"
        (self.reports / "2026-12-29").rename(self.root / "other")
        _, digest = forward.write(
            self.reports / later, dict(self.report, day=later, previous=self.digest)
        )
        with self.assertRaisesRegex(DataError, "FORWARD_COPY_MANIFEST"):
            copy.create(self.root, later, digest, self.dest)
