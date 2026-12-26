import errno
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import search_storage as storage
from vision import DataError


class SearchStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "search"
        self.dest = self.root / ("a" * 64)
        self.files = {"variant.json": b"x" * (storage.MIB - 2), "summary.json": b"{}"}
        self.enterContext(patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="1",
                                     STRATEGYLAB_RESERVE_MIB="0"))

    def test_exact_limit_and_read_only_reuse(self):
        storage.publish_report(self.dest, self.files)
        self.assertEqual(storage.used_bytes(self.root), storage.MIB)
        os.environ["STRATEGYLAB_SEARCH_MIB"] = "0"
        with patch("search_storage.shutil.disk_usage", side_effect=AssertionError):
            storage.publish_report(self.dest, self.files)
            with self.assertRaisesRegex(DataError, "RELEASE_CONFLICT"):
                storage.publish_report(self.dest, {"summary.json": b"other"})
        self.assertEqual((self.dest / "summary.json").read_bytes(), b"{}")

    def test_orphan_counts_and_resume_after_owner_raises_limit(self):
        orphan = self.root / ".pending-old"
        orphan.mkdir(parents=True)
        (orphan / "partial").write_bytes(b"x")
        with self.assertRaisesRegex(DataError, "DISK_LIMIT"):
            storage.publish_report(self.dest, self.files)
        self.assertFalse(self.dest.exists())
        self.assertEqual((orphan / "partial").read_bytes(), b"x")
        os.environ["STRATEGYLAB_SEARCH_MIB"] = "2"
        storage.publish_report(self.dest, self.files)
        self.assertEqual(storage.used_bytes(self.root), storage.MIB + 1)

    def test_minimum_free_space(self):
        os.environ["STRATEGYLAB_RESERVE_MIB"] = "1"
        with patch("search_storage.shutil.disk_usage") as disk:
            disk.return_value.free = storage.MIB * 2 - 1
            with self.assertRaisesRegex(DataError, "DISK_LIMIT"):
                storage.publish_report(self.dest, self.files)
            self.assertFalse(self.dest.exists())
            disk.return_value.free += 1
            storage.publish_report(self.dest, self.files)

    def test_invalid_budget_is_not_unlimited(self):
        for value in ("", "1.5", "-1", "nan", "0x20", "9" * 11):
            with self.subTest(value=value), self.assertRaisesRegex(DataError, "DISK_CONFIG"):
                os.environ["STRATEGYLAB_SEARCH_MIB"] = value
                storage.publish_report(self.dest, self.files)
        self.assertFalse(self.root.exists())

    def test_quota_errors_before_the_first_checkpoint_write(self):
        block = self.root / ".resume-example"
        errors = [OSError(errno.ENOSPC, "private")]
        if hasattr(errno, "EDQUOT"):
            errors.append(OSError(errno.EDQUOT, "private"))
        for code in (39, 112):
            error = OSError(errno.EIO, "private")
            error.winerror = code
            errors.append(error)
        for error in errors:
            with self.subTest(stage="directory", error=error), \
                    patch.object(Path, "mkdir", side_effect=error):
                with self.assertRaisesRegex(DataError, "^DISK_LIMIT$") as caught:
                    storage.save_block(block, b"example")
                self.assertIs(caught.exception.__cause__, error)
        self.assertFalse(self.root.exists())
        for stage in ("try_lock", "capacity"):
            with self.subTest(stage=stage), \
                    patch.object(storage, stage, side_effect=OSError(errno.ENOSPC, "private")):
                with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                    storage.save_block(block, b"example")
                self.assertFalse(block.exists())
        self.assertTrue(storage.save_block(block, b"example"))
        self.assertEqual(block.read_bytes(), b"example")

    def test_checkpoint_disk_errors_are_distinct_from_contention_and_io_failure(self):
        block = self.root / ".resume-example"
        with patch.object(storage, "LOCK_TIMEOUT", 0):
            with self.assertRaisesRegex(DataError, "^DISK_BUSY$"):
                storage.save_block(block, b"example")
        for code in (errno.EIO, errno.EACCES):
            with self.subTest(code=code), patch.object(Path, "open", side_effect=OSError(code, "private")):
                with self.assertRaises(OSError) as caught:
                    storage.save_block(block, b"example")
                self.assertEqual(caught.exception.errno, code)
        self.assertFalse(block.exists())

    def test_out_of_space_during_staging(self):
        with patch.object(Path, "write_bytes", side_effect=OSError(errno.ENOSPC, "private")):
            with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                storage.publish_report(self.dest, self.files)
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        storage.publish_report(self.dest, self.files)

    def test_two_writers_share_one_budget(self):
        ready = Barrier(2)

        def writer(name):
            ready.wait(timeout=10)
            try:
                storage.publish_report(self.root / (name * 64), self.files)
                return "OK"
            except DataError as exc:
                return str(exc)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(writer, "ab"), ["OK", "DISK_LIMIT"])
        self.assertEqual(storage.used_bytes(self.root), storage.MIB)

    def test_contention_expires_without_publishing_then_recovers(self):
        self.root.mkdir()
        with storage.publication_lock(self.root / ".publish.lock"), \
                patch.object(storage, "LOCK_TIMEOUT", 0.12):
            with self.assertRaisesRegex(DataError, "^DISK_BUSY$"):
                storage.publish_report(self.dest, self.files)
        self.assertFalse(self.dest.exists())
        storage.publish_report(self.dest, self.files)
        self.assertEqual((self.dest / "summary.json").read_bytes(), b"{}")

    def test_transient_contention_and_permanent_io_error(self):
        busy = OSError(errno.EACCES, "busy")
        with patch.object(storage, "try_lock", side_effect=[busy, busy, None]) as lock, \
                patch.object(storage.time, "sleep") as sleep:
            storage.publish_report(self.dest, self.files)
            self.assertEqual((lock.call_count, sleep.call_count), (3, 2))
        with patch.object(storage, "try_lock", side_effect=OSError(errno.EIO, "disk")):
            with self.assertRaises(OSError) as exc:
                storage.publish_report(self.root / "other", self.files)
            self.assertEqual(exc.exception.errno, errno.EIO)

    def test_late_wake_cannot_acquire_a_newly_released_lock(self):
        now = [0.0]

        def lock(_):
            if now[0] == 0:
                now[0] = 29.9
                raise OSError(errno.EAGAIN, "busy")

        with patch.object(storage, "try_lock", side_effect=lock) as attempt, \
                patch.object(storage.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(storage.time, "sleep", side_effect=lambda _: now.__setitem__(0, 32.0)):
            with self.assertRaisesRegex(DataError, "^DISK_BUSY$"):
                storage.publish_report(self.dest, self.files)
        self.assertEqual(attempt.call_count, 1)
        self.assertFalse(self.dest.exists())
