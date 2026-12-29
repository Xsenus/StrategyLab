"""Exercise multi-day recovery without quotes, a model, a database or a timer."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dataset import publish
import director as app
import director_recovery as recovery
from search_checkpoint import compact
from test_director import TODAY, candles, trained
from vision import sha

NEXT = "2026-12-30"


class DirectorRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "source"
        self.dest = self.home / "copy"
        self.base = self.root / "director"
        self.early = self.base / "reports" / TODAY
        self.late = self.base / "reports" / NEXT
        self.patches = (
            patch("socket.socket.connect", side_effect=AssertionError("network")),
            patch.object(app.history, "SEGMENTS", {"sample": (TODAY, TODAY, ("BTC",))}),
            patch.object(app.lab, "study", return_value=trained()),
        )
        for p in self.patches:
            self.enterContext(p)
        self.snapshot = self.make_snapshot("4")
        self.first = self.issue(TODAY, candles())
        self.head = self.issue(NEXT, candles(NEXT, 2))

    def make_snapshot(self, price):
        bars = {
            "sample": {
                "BTC": [
                    dict(time_utc=TODAY + "T00:00:00Z", close=price, tradable="true")
                ]
            }
        }
        sources = {key: "a" * 64 for key, *_ in app.history._sources()}
        raw = compact(bars)
        manifest = app.history._manifest(bars, sources, raw)
        key = sha(manifest)
        folder = self.base / "history"
        publish(
            folder / "snapshots" / key, {"daily.json": raw, "manifest.json": manifest}
        )
        (folder / "latest").write_bytes(key.encode())
        return key

    def issue(self, day, batch):
        with (
            patch.object(app, "stamp", return_value=day),
            patch.object(app.paper, "fetch", return_value=batch),
        ):
            return app.run(self.root, enabled=False)[1]

    def copy(self, day=NEXT, head=None):
        return recovery.run(self.root, day, head or self.head, copy_to=self.dest)

    def rejected(self, error, **kwargs):
        with self.assertRaisesRegex(ValueError, error):
            self.copy(**kwargs)
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.home.glob(".director-copy-*")))

    def rewrite(self, change):
        report = json.loads((self.late / "report.json").read_bytes())
        change(report)
        raw = compact(report)
        (self.late / "report.json").write_bytes(raw)
        self.head = sha(raw)
        (self.late / "sha256").write_bytes(self.head.encode())

    def test_isolated_copy_replays_each_issue_and_deduplicates_history(self):
        (self.base / "retry").write_text("1")
        (self.root / "unrelated").write_bytes(b"unrelated")
        with patch.object(app, "verify", wraps=app.verify) as verify:
            result = self.copy()
        self.assertEqual([c.args[1] for c in verify.call_args_list], [TODAY, NEXT])
        self.assertEqual(
            (result["reports"], result["snapshots"], result["files"]), (2, 1, 13)
        )
        self.assertFalse(result["accepted"])
        self.assertFalse((self.dest / "director" / "retry").exists())
        self.assertFalse((self.dest / "unrelated").exists())
        self.root.rename(self.home / "detached")
        copied = recovery.run(self.dest, NEXT, self.head, check_copy=True)
        self.assertEqual(copied, dict(result, status="DIRECTOR_COPY_VERIFIED"))
        self.assertEqual(app.verify(self.dest, NEXT), self.head)

    def test_earlier_copy_ignores_later_report_and_new_latest(self):
        latest = self.make_snapshot("5")
        (self.late / "report.json").write_bytes(b"broken")
        result = self.copy(TODAY, self.first)
        self.assertEqual((result["reports"], result["files"]), (1, 8))
        history = self.dest / "director" / "history"
        self.assertEqual((history / "latest").read_text(), self.snapshot)
        self.assertFalse((history / "snapshots" / latest).exists())
        self.assertEqual((self.base / "history" / "latest").read_text(), latest)
        self.assertFalse((self.dest / "director" / "reports" / NEXT).exists())

    def test_distinct_snapshots_preserved(self):
        newest = self.make_snapshot("6")
        day = "2026-12-31"
        head = self.issue(day, candles(day, 1))
        result = self.copy(day, head)
        self.assertEqual((result["snapshots"], result["files"]), (2, 20))
        self.assertEqual(
            (self.dest / "director" / "history" / "latest").read_text(), newest
        )

    def test_missing_earlier_plan_fails_even_if_latest_verifies(self):
        (self.base / "plans" / TODAY / "plan.json").unlink()
        self.assertEqual(app.verify(self.root, NEXT), self.head)
        with self.assertRaises(FileNotFoundError):
            self.copy()
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.home.glob(".director-copy-*")))

    def test_changed_earlier_brief_fails_even_if_latest_verifies(self):
        (self.early / "brief.md").write_bytes(b"changed")
        self.assertEqual(app.verify(self.root, NEXT), self.head)
        self.rejected("DIRECTOR_REPLAY")

    def test_changed_earlier_plan_with_new_checksum(self):
        path = self.base / "plans" / TODAY
        (path / "plan.json").write_bytes(b"{}")
        (path / "sha256").write_bytes(sha(b"{}").encode())
        self.rejected("DIRECTOR_REPLAY")

    def test_missing_earlier_report_not_silently_truncated(self):
        (self.early / "report.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.copy()
        self.assertFalse(self.dest.exists())

    def test_head_and_predecessor_cannot_be_substituted(self):
        self.rejected("HEAD_MISMATCH", head=self.first)
        self.rewrite(lambda report: report.update(previous="1" * 64))
        self.rejected("DIRECTOR_CHAIN")

    def test_cycle_is_refused_before_replay(self):
        self.rewrite(lambda report: report.update(previousDay=NEXT))
        self.rejected("DIRECTOR_CHAIN")

    def test_recomputed_checksum_does_not_authorize_an_invented_balance(self):
        self.rewrite(lambda report: report["paper"]["account"].update(equity=777))
        self.rejected("DIRECTOR_REPLAY")

    def test_changed_early_file_during_late_replay_aborts_copy(self):
        verify = app.verify

        def drift(root, day):
            result = verify(root, day)
            if day == NEXT:
                (root / "director" / "reports" / TODAY / "brief.md").write_bytes(
                    b"edited"
                )
            return result

        with patch.object(app, "verify", side_effect=drift):
            self.rejected("COPY_MISMATCH")

    def test_version_must_match(self):
        self.rewrite(lambda report: report.update(code={}))
        self.rejected("DIRECTOR_VERSION")

    def test_broken_snapshot_prevents_publication(self):
        path = self.base / "history" / "snapshots" / self.snapshot
        (path / "daily.json").write_bytes(b"{}")
        self.rejected("DIRECTOR_PAYLOAD")

    def test_exact_copy_rejects_stale_pointer_and_unlisted_files(self):
        self.copy()
        pointer = self.dest / "director" / "history" / "latest"
        pointer.write_bytes(b"a" * 64)
        with self.assertRaisesRegex(ValueError, "COPY_MISMATCH"):
            recovery.run(self.dest, NEXT, self.head, check_copy=True)
        pointer.write_bytes(self.snapshot.encode())
        (self.dest / "unknown").mkdir()
        with self.assertRaisesRegex(ValueError, "INVENTORY_MISMATCH"):
            recovery.run(self.dest, NEXT, self.head, check_copy=True)

    def test_existing_or_nested_destination_is_not_used(self):
        self.dest.mkdir()
        with self.assertRaisesRegex(ValueError, "TARGET_EXISTS"):
            self.copy()
        self.assertEqual(list(self.dest.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "TARGET_INSIDE_SOURCE"):
            recovery.run(self.root, NEXT, self.head, copy_to=self.root / "new")
        self.assertFalse((self.root / "new").exists())

    def test_size_and_disk_reserve(self):
        with patch.object(recovery, "MAX_BYTES", 10):
            self.rejected("COPY_SIZE")
        with patch.object(recovery.shutil, "disk_usage") as disk:
            disk.return_value.free = 0
            self.rejected("DISK_LIMIT")

    def test_publish_race_leaves_other_directory_untouched(self):
        publish_new = recovery.publish_new

        def race(stage, dest, code):
            dest.mkdir()
            (dest / "survivor").write_bytes(b"other")
            publish_new(stage, dest, code)

        with patch.object(recovery, "publish_new", side_effect=race):
            with self.assertRaisesRegex(ValueError, "TARGET_EXISTS"):
                self.copy()
        self.assertEqual((self.dest / "survivor").read_bytes(), b"other")
        self.assertFalse(list(self.home.glob(".director-copy-*")))

    def test_read_only_default_and_no_paths_in_errors(self):
        args = ["--root", str(self.root), NEXT]
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(recovery.main([*args, self.head]), 0)
            self.assertEqual(recovery.main([*args, "private"]), 2)
        self.assertEqual(
            json.loads(out.getvalue())["status"], "DIRECTOR_SERIES_VERIFIED"
        )
        self.assertEqual(err.getvalue().strip(), "DIRECTOR_RECOVERY_FAILED INVALID_ID")
        self.assertEqual(list(self.home.iterdir()), [self.root])
