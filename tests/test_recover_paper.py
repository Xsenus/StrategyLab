"""Recover a historical DEMO report without rewinding a later SQLite journal."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import recover_paper as recovery  # noqa: E402
from paper import Journal, inputs  # noqa: E402
from paper_review import review, save_review  # noqa: E402
from vision import DAY, SCORE, DataError, encode, sha  # noqa: E402


class RecoverPaper(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.backup = self.root / "backup #1"
        self.file = self.backup / recovery.DATABASE
        self.file.parent.mkdir(parents=True)
        self.dest = self.root / "restored"
        self.write_accounts()

    def write_accounts(self, version=None):
        self.spec, self.bars = inputs(self.backup, version, "ETH", "sma20")
        with closing(sqlite3.connect(self.file)) as db:
            journal = Journal(db, self.spec, self.bars)
            journal.apply("replay", SCORE + 31 * DAY)
            self.running = journal.head
            journal.apply("pause")
            self.body = encode(review(journal))
            self.head, self.digest = journal.head, sha(self.body)
            journal.apply("resume")
            self.resumed = journal.head
            journal.apply("replay", SCORE + 40 * DAY)
            self.later = journal.status()
            Journal(db, *inputs(self.backup, None, "BTC", "cash")).apply("replay", SCORE)

    def test_exact_pause_survives_without_old_files_or_source_machine(self):
        before = self.file.read_bytes()
        restored = recovery.execute(self.backup, self.head, self.digest, self.dest)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual((restored["status"], restored["days"], restored["paused"],
                          restored["comparison"], restored["complete"]),
                         ("RESTORED", 32, True, "MATCH", False))
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.assertEqual((self.dest / "paper/reports" / self.digest / "review.json").read_bytes(),
                         self.body)
        self.assertTrue((self.dest / "paper/views" / restored["view"] / "review.html").is_file())
        self.backup.rename(self.root / "disconnected")
        self.assertEqual(recovery.execute(self.dest, self.head, self.digest),
                         dict(restored, status="VERIFIED"))
        with closing(sqlite3.connect(self.dest / recovery.DATABASE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_stream").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_event").fetchone(), (33,))
            journal = Journal(db, self.spec, self.bars)
            with self.assertRaisesRegex(DataError, "PAPER_PAUSED"):
                journal.apply("replay")
            journal.apply("resume")
            journal.apply("replay", SCORE + 40 * DAY)
            self.assertEqual(journal.status(), self.later)
        with self.assertRaisesRegex(DataError, "PAPER_CONTENTS"):
            recovery.execute(self.dest, self.head, self.digest)

    def test_wrong_pins_on_same_day_and_unknown_head_never_publish(self):
        for head, digest, expected in ((self.running, self.digest, "PAPER_REPORT_CHANGED"),
                                       (self.resumed, self.digest, "PAPER_REPORT_CHANGED"),
                                       (self.head, "b" * 64, "PAPER_REPORT_CHANGED"),
                                       ("f" * 64, self.digest, "PAPER_HEAD"),
                                       ("../latest", self.digest, "INVALID_ID")):
            with self.subTest(head=head), self.assertRaisesRegex(DataError, expected):
                recovery.execute(self.backup, head, digest, self.dest)
            self.assertFalse(self.dest.exists())
            self.assertEqual(list(self.root.iterdir()), [self.backup])

    def test_changed_prefix_rejected_but_later_records_are_not_exported(self):
        stream = self.later["stream"]
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("DELETE FROM paper_event WHERE stream=? AND seq=35", (stream,))
        self.assertTrue(recovery.execute(self.backup, self.head, self.digest, self.dest)["paused"])
        other = self.root / "other"
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("DELETE FROM paper_event WHERE stream=? AND seq=7", (stream,))
        with self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
            recovery.execute(self.backup, self.head, self.digest, other)
        self.assertFalse(other.exists())

    def test_duplicate_pause_key_never_reaches_a_report(self):
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("UPDATE paper_event SET payload=? WHERE digest=?",
                       ('{"pause":false,"pause":true}', self.head))
        with self.assertRaisesRegex(DataError, "PAPER_REPLAY"):
            recovery.execute(self.backup, self.head, self.digest, self.dest)
        self.assertFalse(self.dest.exists())

    def test_only_pinned_development_inputs_survive_move(self):
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(self.backup)
        self.write_accounts(version)
        (self.backup / "latest").write_text("wrong", encoding="ascii")
        with patch.object(vision.Client, "get", side_effect=AssertionError("network")):
            result = recovery.execute(self.backup, self.head, self.digest, self.dest)
            self.assertEqual({p.name for p in self.dest.iterdir()}, {"paper", "versions", "snapshots"})
            self.assertEqual([p.name for p in (self.dest / "versions").iterdir()], [version])
            self.backup.rename(self.root / "disconnected")
            self.assertEqual(recovery.execute(self.dest, self.head, self.digest),
                             dict(result, status="VERIFIED"))
            next((self.dest / "snapshots").glob("*/bars.csv")).write_bytes(b"changed")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                recovery.execute(self.dest, self.head, self.digest)

    def reissued_copy(self, symbol, *, keep_id=False, change_volume=False):
        # Build a complete single-account copy. The journal and its report refer
        # to the new release, so a report checksum alone cannot catch the error.
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(self.backup)
        copy = self.root / "transferred"
        recovery.snapshot(self.backup, copy, version, set())
        folder = copy / "versions" / version
        release = json.loads((folder / "manifest.json").read_bytes())
        entry = release["series"][symbol]
        pair = copy / "snapshots" / entry["id"]
        meta = json.loads((pair / "manifest.json").read_bytes())
        lines = (pair / "source.csv").read_bytes().splitlines()
        if change_volume:
            row = lines[1].split(b",")
            row[-1] = b"999"
            lines[1] = b",".join(row)
        raw = b"\xef\xbb\xbf" + b"\r\n".join(lines) + b"\r\n"
        (pair / "source.csv").write_bytes(raw)
        meta["source_sha256"] = sha(raw)
        if not keep_id:
            entry["id"] = meta["id"] = sha(f"StrategyLab/daily-v1/{vision.STOP}/{sha(raw)}".encode())
            pair = pair.rename(pair.with_name(entry["id"]))
        (pair / "manifest.json").write_bytes(encode(meta))
        entry["manifest_sha256"] = sha(encode(meta))
        version = sha(encode(release))
        (folder.rename(folder.with_name(version)) / "manifest.json").write_bytes(encode(release))
        (copy / "paper").mkdir()
        with closing(sqlite3.connect(copy / recovery.DATABASE)) as db:
            journal = Journal(db, *inputs(copy, version, "ETH", "sma20"))
            journal.apply("replay", SCORE + DAY)
            result = save_review(copy / "paper", journal)
        return copy, result["head"], result["digest"]

    def reject_snapshot(self, code, copy, head, digest):
        before = {p: sha(p.read_bytes()) for p in copy.rglob("*") if p.is_file()}
        command = [sys.executable, "-I", "-B", recovery.__file__, "--head", head, "--digest", digest]
        for mode in (["--verify-restored", copy], ["--backup", copy, "--destination", self.dest]):
            with self.subTest(mode=mode[0]):
                result = subprocess.run(command + mode, cwd=self.root, capture_output=True, timeout=60)
                self.assertEqual((result.returncode, result.stdout), (3, b""))
                self.assertEqual(json.loads(result.stderr), {"error": code})
                self.assertFalse(self.dest.exists())
                self.assertFalse(list(self.root.glob(".restore-*")))
        self.assertEqual(before, {p: sha(p.read_bytes()) for p in copy.rglob("*") if p.is_file()})

    def test_reissued_volume_on_other_pair_must_match_bars(self):
        self.reject_snapshot("SNAPSHOT_SOURCE", *self.reissued_copy("BTC/USDT", change_volume=True))

    def test_snapshot_identity_covers_original_source_bytes(self):
        self.reject_snapshot("SNAPSHOT_ID", *self.reissued_copy("ETH/USDT", keep_id=True))

    def test_equivalent_reissued_source_with_bom_and_crlf(self):
        copy, head, digest = self.reissued_copy("ETH/USDT")
        restored = recovery.execute(copy, head, digest, self.dest)
        self.assertEqual(recovery.execute(self.dest, head, digest), dict(restored, status="VERIFIED"))

    def test_rejects_extra_files_and_modified_html_or_json(self):
        result = recovery.execute(self.backup, self.head, self.digest, self.dest)
        folder = self.dest / "paper"
        for path in (folder / "views" / result["view"] / "review.html",
                     folder / "reports" / self.digest / "review.json"):
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.subTest(path=path), self.assertRaisesRegex(DataError, "PAPER_CONTENTS"):
                recovery.execute(self.dest, self.head, self.digest)
            path.write_bytes(original)
        (self.dest / "latest").write_text("extra", encoding="ascii")
        with self.assertRaisesRegex(DataError, "PAPER_CONTENTS"):
            recovery.execute(self.dest, self.head, self.digest)

    def test_extra_table_in_restored_database_is_not_a_standalone_copy(self):
        recovery.execute(self.backup, self.head, self.digest, self.dest)
        with closing(sqlite3.connect(self.dest / recovery.DATABASE)) as db, db:
            db.execute("CREATE TABLE unrelated(note TEXT)")
        with self.assertRaisesRegex(DataError, "PAPER_CONTENTS"):
            recovery.execute(self.dest, self.head, self.digest)

    def test_existing_destination_source_tree_and_sqlite_sidecars_are_refused(self):
        self.dest.mkdir()
        for path in (self.backup / "nested", self.dest):
            with self.subTest(path=path), self.assertRaisesRegex(DataError, "DESTINATION"):
                recovery.execute(self.backup, self.head, self.digest, path)
        self.assertEqual(list(self.dest.iterdir()), [])
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.file) + suffix)
            sidecar.touch()
            with self.subTest(suffix=suffix), self.assertRaisesRegex(DataError, "PAPER_BACKUP_BUSY"):
                recovery.execute(self.backup, self.head, self.digest, self.root / "other")
            sidecar.unlink()

    def test_change_during_export_is_rechecked_before_publication(self):
        replay = recovery.replay

        def damaged(root, head, digest, destination=None):
            result = replay(root, head, digest, destination)
            if destination is not None:
                db = destination / recovery.DATABASE
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("DELETE FROM paper_event WHERE seq=1")
            return result

        with patch.object(recovery, "replay", damaged), self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
            recovery.execute(self.backup, self.head, self.digest, self.dest)
        self.assertEqual(list(self.root.iterdir()), [self.backup])

    def test_divergence_is_not_treated_as_an_accounting_match(self):
        from paper_review import simulate

        def different(*args):
            summary, rows = simulate(*args)
            rows[0]["cost"] += 1
            return summary, rows

        with patch("paper_review.simulate", side_effect=different):
            with self.assertRaisesRegex(DataError, "PAPER_REPORT_CHANGED"):
                recovery.execute(self.backup, self.head, self.digest, self.dest)
            self.assertFalse(self.dest.exists())
            with closing(sqlite3.connect(":memory:")) as db:
                journal = Journal(db, self.spec, self.bars)
                journal.apply("replay", SCORE + 31 * DAY)
                journal.apply("pause")
                pin = sha(encode(review(journal)))
            result = recovery.execute(self.backup, self.head, pin, self.dest)
            self.assertEqual((result["comparison"], result["differences"]), ("DIVERGED", 1))
            self.assertEqual(recovery.execute(self.dest, self.head, pin), dict(result, status="VERIFIED"))
        with self.assertRaisesRegex(DataError, "PAPER_REPORT_CHANGED"):
            recovery.execute(self.dest, self.head, pin)

    def test_competing_writer_keeps_its_directory(self):
        publish = recovery.publish_new

        def race(stage, destination, conflict):
            destination.mkdir()
            (destination / "winner").write_bytes(b"first")
            publish(stage, destination, conflict)

        with patch.object(recovery, "publish_new", race), self.assertRaisesRegex(DataError, "DESTINATION"):
            recovery.execute(self.backup, self.head, self.digest, self.dest)
        self.assertEqual([p.name for p in self.dest.iterdir()], ["winner"])
        self.assertEqual((self.dest / "winner").read_bytes(), b"first")

    def test_cli_offline_verification_and_missing_backup(self):
        command = [sys.executable, "-I", "-B", recovery.__file__,
                   "--head", self.head, "--digest", self.digest]
        for args, code, result in ((["--backup", self.backup, "--destination", self.dest], 0, "RESTORED"),
                                   (["--verify-restored", self.dest], 0, "VERIFIED"),
                                   (["--verify-restored", self.root], 3, "PAPER_BACKUP_PATH")):
            run = subprocess.run(command + args, cwd=self.root, capture_output=True, timeout=60)
            self.assertEqual(run.returncode, code, run.stderr)
            self.assertEqual(json.loads(run.stdout or run.stderr)["status" if code == 0 else "error"], result)
        self.assertFalse((self.root / recovery.DATABASE).exists())
