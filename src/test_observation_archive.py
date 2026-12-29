"""Synthetic dates test recovery only, never pilot acceptance."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import observation as obs
import observation_archive as archive
from vision import DAY, DataError, encode, sha


def inventory(root):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.iterdir()}


class CalendarRecovery(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.base / "original"
        self.copy = self.base / "backup"
        self.output = self.base / "recovered"
        self.file = self.copy / archive.FILE
        self.clock = self.enterContext(patch.object(obs, "clock"))
        self.first = datetime(2026, 10, 4, 1, tzinfo=UTC)
        self.clock.return_value = self.first - DAY
        self.spec = obs.start(self.source, "synthetic")
        self.registration = sha(encode(self.spec))
        self.clock.return_value = self.first

    def save(self):
        head = obs.report(self.source)["head"]
        receipt = archive.execute("backup", self.source, head, self.copy)
        self.assertEqual(receipt["status"], "BACKED_UP")
        self.assertEqual(receipt["archive_sha256"], sha(self.file.read_bytes()))
        self.assertFalse(receipt["accepted"])
        return receipt

    def test_verify_and_restore_reject_archive_changed_during_rebuild(self):
        head = self.save()["head"]
        rebuild = archive.rebuild
        original = self.file.read_bytes()

        def change(*args):
            receipt = rebuild(*args)
            self.file.write_bytes(original + b" ")
            return receipt

        for action, target in (("restore", self.output), ("verify-backup", None)):
            self.file.write_bytes(original)
            with (self.subTest(action=action), patch.object(archive, "rebuild", change),
                  self.assertRaisesRegex(DataError, "OBS_ARCHIVE_CHANGED")):
                archive.execute(action, self.copy, head, target)
            self.assertFalse(self.output.exists())

    def test_backup_detects_new_observation_during_verification(self):
        verify = archive.verify

        def advance(*args):
            receipt = verify(*args)
            obs.observe(self.source)
            return receipt

        with patch.object(archive, "verify", advance), self.assertRaisesRegex(DataError, "OBS_ARCHIVE_HEAD"):
            archive.execute("backup", self.source, self.registration, self.copy)
        self.assertFalse(self.copy.exists())

    def test_backup_rechecks_staged_bytes_after_verification(self):
        verify = archive.verify

        def change(*args):
            receipt = verify(*args)
            stage, = self.base.glob(".pending-*")
            (stage / archive.FILE).write_bytes(b"changed")
            return receipt

        with patch.object(archive, "verify", change), self.assertRaisesRegex(DataError, "OBS_ARCHIVE_CHANGED"):
            archive.execute("backup", self.source, self.registration, self.copy)
        self.assertFalse(self.copy.exists())

    def test_registration_only_and_first_event_after_recovery(self):
        receipt = self.save()
        self.assertEqual((receipt["events"], receipt["controls"]), (0, 0))
        archive.execute("restore", self.copy, self.registration, self.output)
        self.assertEqual(obs.start(self.output, "synthetic"), self.spec)
        self.assertEqual(obs.observe(self.output), obs.observe(self.source))
        self.assertEqual(obs.report(self.output), obs.report(self.source))

    def test_restore_gap_retries_and_positions_then_continue_without_duplicate_fills(self):
        obs.observe(self.source)
        self.clock.return_value += DAY
        self.assertEqual(obs.observe(self.source)["rows"]["SIM-A:hold"]["action"], "BUY")
        self.clock.return_value += 2 * DAY
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            obs.observe(self.source)
            obs.observe(self.source)
        before = inventory(self.source)
        receipt = self.save()
        head = receipt["head"]
        saved = inventory(self.copy)
        self.assertEqual((receipt["events"], receipt["ready_days"], receipt["errors"]), (4, 2, 2))
        self.assertEqual(receipt["controls"], 6)
        with patch.object(obs, "inputs", side_effect=AssertionError("new market input")):
            self.assertEqual(archive.execute("verify-backup", self.copy, head),
                             dict(receipt, status="BACKUP_VERIFIED"))
            self.assertEqual(archive.execute("restore", self.copy, head, self.output),
                             dict(receipt, status="RESTORED"))
        self.assertEqual(inventory(self.source), before)
        self.assertEqual(inventory(self.copy), saved)
        self.assertEqual({p.name for p in self.output.iterdir()}, {"calendar.sqlite3"})
        self.assertEqual(obs.report(self.output, anchor=head), obs.report(self.source, anchor=head))
        final = obs.observe(self.output)
        self.assertEqual(final["attempt"], 3)
        self.assertEqual(final, obs.observe(self.source))
        self.assertEqual(final, obs.observe(self.output))
        row = final["rows"]["SIM-A:hold"]
        self.assertEqual((row["target"], row["action"]), (None, "NONE"))
        self.clock.return_value += DAY
        self.assertEqual(obs.observe(self.output), obs.observe(self.source))
        totals = obs.report(self.output)
        self.assertEqual(totals, obs.report(self.source))
        self.assertEqual(totals["controls_to_date"]["SIM-A:hold"]["fills"], 1)
        self.assertEqual(totals["missing_first_30"], ["2026-10-06"])

    def test_frozen_month_and_full_chain_across_extension(self):
        for day in range(32):
            self.clock.return_value = self.first + day * DAY + timedelta(hours=3 if day == 5 else 0)
            obs.observe(self.source)
        receipt = self.save()
        archive.execute("restore", self.copy, receipt["head"], self.output)
        month = obs.report(self.source, first_30=True)
        self.assertEqual(month, obs.report(self.output, first_30=True))
        self.assertEqual((month["timely_first_30"], month["accepted"]), (29, False))
        self.clock.return_value += DAY
        obs.observe(self.output)
        after = obs.report(self.output, first_30=True)
        self.assertEqual(month["window_sha256"], after["window_sha256"])
        self.assertNotEqual(month["head"], after["head"])

    def test_old_head_is_not_a_valid_exact_backup_pin(self):
        obs.observe(self.source)
        head = self.save()["head"]
        self.assertEqual(obs.report(self.source, anchor=self.registration)["head"], head)
        with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_HEAD"):
            archive.execute("backup", self.source, self.registration, self.output)
        for action in ("restore", "verify-backup"):
            with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_HEAD"):
                archive.execute(action, self.copy, self.registration,
                                self.output if action == "restore" else None)
        body = json.loads(self.file.read_bytes())
        self.file.write_bytes(encode(dict(body, events=[])))
        with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_HEAD"):
            archive.execute("restore", self.copy, head, self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.base.glob(".pending-*")))

    def test_recomputed_chain_does_not_authorize_false_cash_or_attempt(self):
        obs.observe(self.source)
        self.save()
        data = json.loads(self.file.read_bytes())
        event = data["events"][0]
        for field, value, code in (("attempt", True, "OBS_EVENT"), ("timely", False, "OBS_EVENT"),
                                   ("cash", "123", "OBS_REPLAY")):
            subject = event["rows"]["SIM-A:hold"] if field == "cash" else event
            with self.subTest(field=field), patch.dict(subject, {field: value}):
                self.file.write_bytes(encode(data))
                head = sha(self.registration.encode() + encode(event))
                with self.assertRaisesRegex(DataError, code):
                    archive.execute("verify-backup", self.copy, head)
                with self.assertRaisesRegex(DataError, code):
                    archive.execute("restore", self.copy, head, self.output)
                self.assertFalse(self.output.exists())
                self.assertFalse(list(self.base.glob(".pending-*")))

    def test_strict_envelope_and_no_unexpected_files(self):
        self.save()
        body = self.file.read_bytes()
        for bad in (body + b" ", body.replace(b'"events":', b'"events": [], "events":'),
                    body.replace(b'"calendar-v1"', b'1'), encode(dict(json.loads(body), extra=1))):
            self.file.write_bytes(bad)
            with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_FORMAT"):
                archive.execute("restore", self.copy, self.registration, self.output)
            self.assertFalse(self.output.exists())
        self.file.write_bytes(body)
        (self.copy / "unexpected").write_bytes(b"extra")
        with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_FILES"):
            archive.execute("verify-backup", self.copy, self.registration)

    def test_links_are_refused_for_journals_sidecars_and_archives(self):
        original = self.source / "calendar.sqlite3"
        saved = original.read_bytes()
        for path, target in ((original, self.base / "alias"),
                             (self.source / "calendar.sqlite3-journal", self.base / "another")):
            if path != original:
                path.write_bytes(b"external")
            target.hardlink_to(path)
            for action in (lambda: obs.start(self.source, "synthetic"),
                           lambda: obs.report(self.source), lambda: obs.observe(self.source),
                           lambda: archive.execute("backup", self.source, self.registration, self.copy)):
                with self.assertRaisesRegex(DataError, "OBS_PATH"):
                    action()
            self.assertEqual(original.read_bytes(), saved)
            self.assertFalse(self.copy.exists())
            target.unlink()
            if path != original:
                self.assertEqual(path.read_bytes(), b"external")
                path.unlink()
        self.save()
        (self.base / "copy-alias").hardlink_to(self.file)
        with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_FILES"):
            archive.execute("restore", self.copy, self.registration, self.output)
        self.assertFalse(self.output.exists())

    def test_redirected_folder_is_refused_before_creation_or_recovery(self):
        redirect = self.base / "redirect"
        try:
            redirect.symlink_to(self.source, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlink unavailable: {exc}")
        before = inventory(self.source)
        for action in (lambda: obs.start(redirect / "nested", "synthetic"),
                       lambda: obs.observe(redirect),
                       lambda: archive.execute("backup", redirect, self.registration, self.copy),
                       lambda: archive.execute("backup", self.source, self.registration, redirect / "copy")):
            with self.assertRaisesRegex(DataError, "OBS_PATH"):
                action()
        self.assertEqual(inventory(self.source), before)
        self.assertFalse(self.copy.exists())

    def test_noncanonical_journal_cannot_be_used_then_fail_on_backup(self):
        raw = encode(self.spec)
        for body in (raw + b" ", raw.replace(b"10000.0", b"10000.000000000000001"),
                     b"[" * 1500 + b"]" * 1500):
            self.assertNotEqual(body, raw)
            with obs.connection(self.source) as db:
                db.execute("UPDATE pilot SET spec=?, head=?", (body, sha(body)))
            with self.assertRaisesRegex(DataError, "OBS_SPEC"):
                obs.observe(self.source)
            with self.assertRaisesRegex(DataError, "OBS_SPEC"):
                archive.execute("backup", self.source, sha(body), self.copy)
            self.assertFalse(self.copy.exists())

    def test_rehashed_noncanonical_event_is_refused_at_read_time(self):
        obs.observe(self.source)
        with obs.connection(self.source) as db:
            payload = db.execute("SELECT payload FROM event").fetchone()[0] + b" "
            digest = sha(self.registration.encode() + payload)
            db.execute("UPDATE event SET payload=?, digest=?", (payload, digest))
            db.execute("UPDATE pilot SET head=?", (digest,))
        with self.assertRaisesRegex(DataError, "OBS_EVENT"):
            obs.report(self.source)

    def test_missing_or_damaged_database_is_not_recreated_or_exported(self):
        absent = self.base / "absent"
        absent.mkdir()
        with self.assertRaisesRegex(DataError, "OBS_NOT_STARTED"):
            archive.execute("backup", absent, self.registration, self.copy)
        self.assertEqual(list(absent.iterdir()), [])
        obs.observe(self.source)
        head = obs.report(self.source)["head"]
        with obs.connection(self.source) as db:
            db.execute("UPDATE event SET digest=?", ("f" * 64,))
        before = inventory(self.source)
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            archive.execute("backup", self.source, head, self.copy)
        self.assertEqual(inventory(self.source), before)
        self.assertFalse(self.copy.exists())
        self.assertFalse(list(self.base.glob(".pending-*")))

    def test_destination_and_write_failure_leave_sources_intact(self):
        receipt = self.save()
        saved = inventory(self.copy)
        self.output.mkdir()
        for target in (self.output, self.source, self.copy / "inside"):
            with self.assertRaisesRegex(DataError, "OBS_ARCHIVE_DESTINATION"):
                archive.execute("restore", self.copy, receipt["head"], target)
        self.assertEqual(list(self.output.iterdir()), [])
        retry = self.base / "retry"
        with patch.object(archive, "read_journal", side_effect=sqlite3.DatabaseError("io")):
            with self.assertRaises(sqlite3.DatabaseError):
                archive.execute("restore", self.copy, receipt["head"], retry)
        self.assertFalse(retry.exists())
        self.assertFalse(list(self.base.glob(".pending-*")))
        self.assertEqual(inventory(self.copy), saved)
        self.assertEqual(archive.execute("restore", self.copy, receipt["head"], retry)["status"], "RESTORED")

    def test_empty_reservation_during_publication_survives(self):
        obs.observe(self.source)
        head = obs.report(self.source)["head"]
        publish = archive.publish_new
        for action, root, target in (("backup", self.source, self.copy),
                                     ("restore", self.copy, self.output)):
            before = inventory(root)
            reserved = []

            def race(stage, path, conflict):
                path.mkdir()
                reserved.append(path.stat())
                publish(stage, path, conflict)

            with patch.object(archive, "publish_new", race), self.assertRaisesRegex(
                    DataError, "OBS_ARCHIVE_DESTINATION"):
                archive.execute(action, root, head, target)
            self.assertEqual(reserved[0].st_ino, target.stat().st_ino)
            self.assertEqual(list(target.iterdir()), [])
            self.assertEqual(inventory(root), before)
            self.assertFalse(list(self.base.glob(".pending-*")))
            target.rmdir()
            archive.execute(action, root, head, target)

    def test_concurrent_backups_and_restores_do_not_replace_the_winner(self):
        obs.observe(self.source)
        head = obs.report(self.source)["head"]
        original = archive.publish_new
        for action, root, target, status in (("backup", self.source, self.copy, "BACKED_UP"),
                                             ("restore", self.copy, self.output, "RESTORED")):
            barrier = Barrier(2, timeout=30)

            def rename(path, to, conflict):
                barrier.wait()
                return original(path, to, conflict)

            def attempt():
                try:
                    return archive.execute(action, root, head, target)["status"]
                except DataError as error:
                    return str(error)

            with patch.object(archive, "publish_new", rename), ThreadPoolExecutor(2) as pool:
                tasks = [pool.submit(attempt) for _ in range(2)]
                self.assertCountEqual([future.result() for future in tasks],
                                      [status, "OBS_ARCHIVE_DESTINATION"])
        self.assertEqual(obs.report(self.source), obs.report(self.output))
        self.assertFalse(list(self.base.glob(".pending-*")))
