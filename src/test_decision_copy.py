import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import decision_journal as journal
from test_decision_journal import DecisionFixture
from vision import DataError, encode, sha


def inventory(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, sha(p.read_bytes()))
            for p in root.rglob("*") if p.is_file()}


class ResearchCopy(DecisionFixture, unittest.TestCase):
    def test_markers_added_to_research_source_or_copy_prevent_publication(self):
        packet = self.publish()
        pins = (packet, "research", journal.record(self.root, packet, "research")["receipt"])
        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        copy = parent / "copy"
        restored = parent / "restored"
        journal.transfer(self.root, copy, *pins, restore=False)
        journal.transfer(copy, restored, *pins, restore=True)
        self.assertEqual(journal.verify(restored, *pins)["status"], "VERIFIED")
        for source, restore in ((self.root, False), (copy, True)):
            with self.subTest(restore=restore):
                (source / "SYNTHETIC-DEMO.txt").touch()
                before = inventory(source)
                if restore:
                    with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
                        journal.verify_backup(copy, *pins)
                target = parent / "blocked"
                with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
                    journal.transfer(source, target, *pins, restore=restore)
                self.assertFalse(target.exists())
                self.assertEqual(inventory(source), before)


class DecisionCopy(DecisionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backup = self.parent / "safe copy"
        self.restored = self.parent / "new lab"
        self.packet_id = self.publish()
        self.saved = journal.record(self.root, self.packet_id, "demo")
        self.receipt = self.saved["receipt"]
        self.pins = (self.packet_id, "demo", self.receipt)
        self.expected = dict(self.saved, checked_rules=12)

    def cli(self, root, action, target=None, error=None):
        args = ["--root", str(root), action, "--scope", "demo",
                "--packet", self.packet_id, "--receipt", self.receipt]
        if target is not None:
            args.extend(["--to", str(target)])
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = journal.main(args)
        if error:
            self.assertEqual((code, out.getvalue()), (3, ""))
            self.assertEqual(json.loads(err.getvalue())["error"].split()[0], error)
        else:
            self.assertEqual((code, err.getvalue()), (0, ""))
            return json.loads(out.getvalue())

    def test_roundtrip_without_original_prices_database_or_clock(self):
        with closing(sqlite3.connect(journal.path_for(self.root))) as db, db:
            db.execute("CREATE TABLE unrelated (note TEXT)")
            db.execute("INSERT INTO unrelated VALUES ('must not be copied')")
        (self.root / "latest").write_text("wrong")
        (self.root / "unrelated.json").write_text("private")
        old = inventory(self.root)
        with patch("dataset.read_dataset", side_effect=AssertionError("prices")), \
                patch.object(journal, "utc_now", side_effect=AssertionError("clock")), \
                patch.object(journal, "record", side_effect=AssertionError("new decision")):
            self.assertEqual(self.cli(self.root, "backup", self.backup),
                             dict(self.expected, status="BACKED_UP"))
            self.assertEqual(inventory(self.root), old)
            paths = set(journal.report_paths(self.saved))
            self.assertEqual(set(inventory(self.backup)), paths | {Path("decision.json")})
            self.assertEqual(sha((self.backup / "decision.json").read_bytes()), self.receipt)
            for name in paths:
                self.assertEqual((self.root / name).read_bytes(), (self.backup / name).read_bytes())
            # The source disappears. Extra files next to the backup must never be imported.
            (self.root / "reports").rename(self.root / "offline")
            journal.path_for(self.backup).write_bytes(b"not a database")
            copied = inventory(self.backup)
            with patch.object(journal.sqlite3, "connect", side_effect=AssertionError("database")):
                self.assertEqual(self.cli(self.backup, "verify-backup"),
                                 dict(self.expected, status="BACKUP_VERIFIED"))
            self.assertEqual(self.cli(self.backup, "restore", self.restored),
                             dict(self.expected, status="RESTORED"))
            self.assertEqual(self.cli(self.restored, "verify"), dict(self.expected, status="VERIFIED"))
            self.assertEqual(journal.history(self.restored), [self.saved])
            self.assertEqual(set(inventory(self.restored)), paths | {Path("reports/decisions.sqlite3")})
            self.assertEqual(inventory(self.backup), copied)
            with closing(sqlite3.connect(journal.path_for(self.restored))) as db:
                tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                self.assertEqual(tables, [("refusal",)])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertEqual(journal.record(self.restored, self.packet_id, "demo"), self.saved)

    def test_marked_demo_preserves_scope_without_copying_private_notes(self):
        marker = "SYNTHETIC-DEMO.txt"
        (self.root / marker).write_bytes(b"operator's private note")
        before = inventory(self.root)
        self.cli(self.root, "backup", self.backup)
        self.cli(self.backup, "restore", self.restored)
        self.assertEqual(inventory(self.root), before)
        for target in (self.backup, self.restored):
            self.assertEqual((target / marker).read_bytes(), b"StrategyLab synthetic data (DEMO)\n")
        self.assertEqual(journal.history(self.restored), [self.saved])

    def test_marker_change_during_backup_aborts_publication(self):
        check = journal.verify

        def changed(*args):
            result = check(*args)
            (self.root / "SYNTHETIC-DEMO.txt").touch()
            return result

        with patch.object(journal, "verify", side_effect=changed):
            self.cli(self.root, "backup", self.backup, "DECISION_SCOPE")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_each_missing_or_modified_document_prevents_restore(self):
        self.cli(self.root, "backup", self.backup)
        for name in inventory(self.backup):
            path = self.backup / name
            data = path.read_bytes()
            for value in (None, data + b" "):
                with self.subTest(name=name, missing=value is None):
                    if value is None:
                        path.unlink()
                        code = "DECISION_COPY_FILE"
                    else:
                        path.write_bytes(value)
                        code = "DECISION_RECEIPT" if name.name == "decision.json" else "DIGEST_MISMATCH"
                    before = inventory(self.backup)
                    self.cli(self.backup, "verify-backup", error=code)
                    self.cli(self.backup, "restore", self.restored, error=code)
                    self.assertFalse(self.restored.exists())
                    self.assertEqual(inventory(self.backup), before)
                    path.write_bytes(data)

    def test_rewritten_receipt_and_scope_conflicts(self):
        self.cli(self.root, "backup", self.backup)
        for args, code in ((("a" * 64, "demo", self.receipt), "DECISION_CONFLICT"),
                           ((self.packet_id, "research", self.receipt), "DECISION_CONFLICT"),
                           ((self.packet_id, "demo", "b" * 64), "DECISION_RECEIPT")):
            with self.subTest(code=code), self.assertRaisesRegex(DataError, code):
                journal.transfer(self.backup, self.restored, *args, restore=True)
        path = self.backup / "decision.json"
        body = json.loads(path.read_bytes())
        body["rejected"][0]["reasons"] = ["substituted"]
        data = encode(body)
        path.write_bytes(data)
        self.receipt = sha(data)
        self.cli(self.backup, "restore", self.restored, "DECISION_REPLAY")
        self.assertFalse(self.restored.exists())

    def test_existing_or_nested_target_is_never_replaced(self):
        self.cli(self.root, "backup", self.backup)
        self.restored.mkdir()
        for target in (self.restored, self.backup, self.backup / "child", self.root,
                       self.parent / "absent" / "new"):
            with self.subTest(target=target):
                before = inventory(self.parent)
                self.cli(self.backup, "restore", target, "DECISION_DESTINATION")
                self.assertEqual(inventory(self.parent), before)
        self.cli(self.root, "backup", self.root / "inside", "DECISION_DESTINATION")
        self.assertEqual(list(self.restored.iterdir()), [])

    def test_empty_directory_created_at_publication_is_preserved(self):
        publish = journal.publish_new
        for action, source, target in (("backup", self.root, self.backup),
                                       ("restore", self.backup, self.restored)):
            before = inventory(source)
            reserved = []

            def race(stage, path, conflict):
                path.mkdir()
                reserved.append(path.stat())
                publish(stage, path, conflict)

            with patch.object(journal, "publish_new", race):
                self.cli(source, action, target, "DECISION_DESTINATION")
            self.assertTrue(journal.os.path.samestat(reserved[0], target.stat()))
            self.assertEqual(list(target.iterdir()), [])
            self.assertEqual(inventory(source), before)
            self.assertFalse(list(self.parent.glob(".pending-*")))
            target.rmdir()
            self.cli(source, action, target)

    def test_concurrent_publication_has_one_writer(self):
        for action, source, target in (("backup", self.root, self.backup),
                                       ("restore", self.backup, self.restored)):
            def publish(_):
                try:
                    return journal.transfer(source, target, *self.pins, restore=action == "restore")["status"]
                except DataError as error:
                    return str(error)

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(publish, range(4)))
            expected = "BACKED_UP" if action == "backup" else "RESTORED"
            self.assertCountEqual(results, [expected] + ["DECISION_DESTINATION"] * 3)
            self.assertFalse(list(self.parent.glob(".pending-*")))
        self.assertEqual(journal.history(self.restored), [self.saved])

    def test_failure_after_writes_leaves_no_visible_copy(self):
        before = inventory(self.root)
        with patch.object(journal, "verify_backup", side_effect=OSError("readback")):
            self.cli(self.root, "backup", self.backup, "DECISION_INVALID")
        self.assertEqual(inventory(self.root), before)
        self.assertEqual(list(self.parent.iterdir()), [])
        self.cli(self.root, "backup", self.backup)
        before = inventory(self.backup)
        with patch.object(journal, "verify", side_effect=sqlite3.DatabaseError("readback")):
            self.cli(self.backup, "restore", self.restored, "DECISION_INVALID")
        self.assertEqual(inventory(self.backup), before)
        self.assertEqual(list(self.parent.iterdir()), [self.backup])

    def test_source_change_after_verification_is_caught_before_publication(self):
        check = journal.verify

        def changed(*args):
            result = check(*args)
            path = self.root / next(iter(journal.report_paths(result)))
            path.write_bytes(path.read_bytes() + b"!")
            return result

        with patch.object(journal, "verify", side_effect=changed):
            self.cli(self.root, "backup", self.backup, "DIGEST_MISMATCH")
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_invalid_source_leaves_no_backup_or_replacement(self):
        path = journal.path_for(self.root)
        old = path.read_bytes()
        path.unlink()
        self.cli(self.root, "backup", self.backup, "DECISION_MISSING")
        self.assertFalse(path.exists())
        path.write_bytes(old)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE refusal SET digest=?", ("a" * 64,))
        before = inventory(self.root)
        self.cli(self.root, "backup", self.backup, "DECISION_CORRUPT")
        self.assertEqual(inventory(self.root), before)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_redirected_metadata_rejected_before_read(self):
        self.cli(self.root, "backup", self.backup)
        name = next(iter(journal.report_paths(self.saved)))
        redirected = self.backup.resolve() / name
        # Simulate resolution of a filesystem link even on hosts without link privileges.
        resolve, read = Path.resolve, Path.read_bytes

        def guarded(path):
            if path == redirected:
                self.fail("followed a redirected file")
            return read(path)

        def redirect(path):
            return self.root / name if path == redirected else resolve(path)

        with patch.object(Path, "resolve", redirect), patch.object(Path, "read_bytes", guarded):
            self.cli(self.backup, "restore", self.restored, "DECISION_COPY_FILE")
        self.assertFalse(self.restored.exists())
