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

    def test_reclaim_keeps_unneeded_blocks_until_publication(self):
        first, second = self.root / ".resume-first", self.root / ".resume-second"
        self.root.mkdir()
        first.write_bytes(b"short")
        second.write_bytes(b"somewhat longer")
        blocks = {p: storage.sha(p.read_bytes()) for p in (first, second)}
        real_publish = storage.publish

        def inspect(directory, files):
            self.assertEqual(first.read_bytes(), b"short")
            self.assertFalse(second.exists())
            return real_publish(directory, files)

        with patch.object(storage, "limits", return_value=(storage.MIB + 5, 0)), \
                patch.object(storage, "publish", side_effect=inspect):
            storage.publish_report(self.dest, self.files, blocks=blocks)
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(storage.used_bytes(self.root), storage.MIB)

    def test_cleanup_rechecks_remaining_block_after_publication_and_reuse(self):
        self.root.mkdir()
        keep = self.root / ".resume-short"
        large = self.root / ".resume-large"
        real_publish = storage.publish

        def collide(directory, files):
            self.assertFalse(large.exists())
            self.assertEqual(keep.read_bytes(), b"first")
            real_publish(directory, files)
            incoming = self.root / "incoming"
            incoming.write_bytes(b"other")  # Same length, different contents.
            incoming.replace(keep)

        for existing in (False, True):
            with self.subTest(existing=existing):
                self.assertEqual(self.dest.exists(), existing)
                keep.write_bytes(b"first")
                blocks = {keep: storage.sha(b"first")}
                if not existing:
                    large.write_bytes(b"longer")
                    blocks[large] = storage.sha(b"longer")
                budget = 0 if existing else storage.MIB + 5
                with patch.object(storage, "limits", return_value=(budget, 0)), \
                        patch.object(storage, "publish", side_effect=collide):
                    with self.assertRaisesRegex(DataError, "^CHECKPOINT_INVALID$"):
                        storage.publish_report(self.dest, self.files, blocks=blocks)
                self.assertEqual(keep.read_bytes(), b"other")
                self.assertFalse(large.exists())
                self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, self.files)
                with self.assertRaisesRegex(DataError, "^CHECKPOINT_INVALID$"):
                    storage.publish_report(self.dest, self.files, blocks=blocks)
                self.assertEqual(keep.read_bytes(), b"other")
                keep.unlink()
                storage.publish_report(self.dest, self.files, blocks=blocks)

    def test_cleanup_rejects_link_to_identical_block_bytes(self):
        self.root.mkdir()
        target = self.root / "target"
        target.write_bytes(b"same")
        link = self.root / "incoming"
        try:
            link.symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest("symlinks unavailable")
        block = self.root / ".resume-saved"
        block.write_bytes(b"same")
        real_publish = storage.publish

        def collide(directory, files):
            real_publish(directory, files)
            link.replace(block)

        with patch.object(storage, "publish", side_effect=collide):
            with self.assertRaisesRegex(DataError, "^CHECKPOINT_INVALID$"):
                storage.publish_report(self.dest, {"summary.json": b"{}"}, blocks={block: storage.sha(b"same")})
        self.assertTrue(block.is_symlink())
        self.assertEqual(target.read_bytes(), b"same")
        self.assertEqual((self.dest / "summary.json").read_bytes(), b"{}")

    def test_reclaim_undo_does_not_replace_a_new_file_or_hide_original_error(self):
        self.root.mkdir()
        block = self.root / ".resume-block"
        block.write_bytes(b"original")
        blocks = {block: storage.sha(b"original")}
        failure = OSError(errno.EIO, "write")

        def collision(fd):
            # A competing file arrives after the absence check, before rename.
            self.assertFalse(block.exists())
            block.write_bytes(b"new")

        with patch.object(storage, "publish", side_effect=failure), \
                patch.object(storage.os, "fsync", side_effect=collision):
            with self.assertRaises(OSError) as caught:
                storage.publish_report(self.dest, self.files, blocks=blocks)
        self.assertIs(caught.exception, failure)
        self.assertEqual(block.read_bytes(), b"new")
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_reclaim_undo_continues_after_one_failed_write(self):
        self.root.mkdir()
        first, second = self.root / ".resume-a", self.root / ".resume-b"
        first.write_bytes(b"larger")
        second.write_bytes(b"small")
        blocks = {p: storage.sha(p.read_bytes()) for p in (first, second)}
        with patch.object(storage, "publish", side_effect=OSError(errno.ENOSPC, "full")), \
                patch.object(storage.os, "fsync", side_effect=[OSError(errno.EIO, "io"), None]):
            with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                storage.publish_report(self.dest, self.files, blocks=blocks)
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"small")
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        self.assertFalse(self.dest.exists())

    def test_reclaim_does_not_recreate_blocks_after_successful_rename(self):
        self.root.mkdir()
        block = self.root / ".resume-saved"
        block.write_bytes(b"saved")
        blocks = {block: storage.sha(b"saved")}
        original = Path.read_bytes

        def read_back(path):
            if path.parent == self.dest:
                raise OSError(errno.EIO, "read")
            return original(path)

        with patch.object(Path, "read_bytes", read_back), patch.object(storage, "_restore_blocks") as undo:
            with self.assertRaises(OSError):
                storage.publish_report(self.dest, self.files, blocks=blocks)
            undo.assert_not_called()
        self.assertFalse(block.exists())
        storage.publish_report(self.dest, self.files)
        self.assertEqual(storage.used_bytes(self.root), storage.MIB)

    def test_reclaim_undo_rechecks_quota_and_reserve(self):
        self.root.mkdir()
        block = self.root / ".resume-block"
        outsider = self.root / ".pending-other"
        blocks = {block: storage.sha(b"saved")}
        for constraint in ("budget", "reserve"):
            with self.subTest(constraint=constraint), patch.object(storage.shutil, "disk_usage") as disk:
                disk.return_value.free = 2 * storage.MIB
                block.write_bytes(b"saved")

                def fail(directory, files):
                    self.assertFalse(block.exists())
                    if constraint == "budget":
                        outsider.write_bytes(b"x" * storage.MIB)
                    else:
                        disk.return_value.free = storage.MIB + 4
                    raise OSError(errno.ENOSPC, "full")

                with patch.object(storage, "publish", side_effect=fail), \
                        patch.object(storage, "limits", return_value=(storage.MIB, storage.MIB)):
                    with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                        storage.publish_report(self.dest, self.files, blocks=blocks)
                self.assertFalse(block.exists())
                self.assertFalse(self.dest.exists())
                if constraint == "budget":
                    self.assertEqual(outsider.stat().st_size, storage.MIB)
                    outsider.unlink()

    def test_reclaim_failure_halfway_through_restores_retired_blocks(self):
        self.root.mkdir()
        first, second = self.root / ".resume-a", self.root / ".resume-b"
        first.write_bytes(b"larger")
        second.write_bytes(b"small")
        blocks = {p: storage.sha(p.read_bytes()) for p in (first, second)}
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == second:
                self.assertFalse(first.exists())
                raise PermissionError(errno.EACCES, "in use")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail):
            with self.assertRaises(PermissionError):
                storage.publish_report(self.dest, self.files, blocks=blocks)
        self.assertEqual(first.read_bytes(), b"larger")
        self.assertEqual(second.read_bytes(), b"small")
        self.assertFalse(self.dest.exists())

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
