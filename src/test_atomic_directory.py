import ctypes
import errno
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import atomic_directory as atomic
from vision import DataError


class DirectoryPublication(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "staging"
        self.source.mkdir()
        (self.source / "item").write_bytes(b"intact")
        self.target = root / "новая копия"

    def publish(self):
        atomic.publish_new(self.source, self.target, "OCCUPIED")

    def test_existing_empty_directory_is_the_same_object(self):
        self.target.mkdir()
        original = self.target.stat()
        with self.assertRaisesRegex(DataError, "OCCUPIED"):
            self.publish()
        self.assertTrue(atomic.os.path.samestat(original, self.target.stat()))
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual((self.source / "item").read_bytes(), b"intact")

    @unittest.skipUnless(sys.platform == "linux", "Linux directory entries")
    def test_dangling_link_is_reserved(self):
        self.target.symlink_to("missing", target_is_directory=True)
        with self.assertRaisesRegex(DataError, "OCCUPIED"):
            self.publish()
        self.assertTrue(self.target.is_symlink())
        self.assertFalse((self.target.parent / "missing").exists())

    def test_no_fallback_if_library_or_filesystem_lacks_exclusive_rename(self):
        with patch.object(atomic.sys, "platform", "linux"), patch.object(atomic.os, "rename") as fallback:
            with patch.object(ctypes, "CDLL", return_value=object()), self.assertRaisesRegex(
                    DataError, "OCCUPIED"):
                self.publish()
            for code in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                with patch.object(atomic, "_linux_rename", side_effect=OSError(code, "unsupported")), \
                        self.assertRaisesRegex(DataError, "OCCUPIED"):
                    self.publish()
            fallback.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertTrue(self.source.is_dir())

    def test_macos_requests_exclusive_rename_and_preserves_collision(self):
        with patch.object(atomic.sys, "platform", "darwin"), patch.object(
                atomic.os, "rename") as fallback, patch.object(ctypes, "CDLL") as lib:
            rename = lib.return_value.renamex_np
            rename.return_value = 0
            self.publish()
            rename.assert_called_once_with(atomic.os.fsencode(self.source),
                                           atomic.os.fsencode(self.target), 4)
            rename.return_value = -1
            with patch.object(ctypes, "get_errno", return_value=errno.EEXIST), self.assertRaisesRegex(
                    DataError, "OCCUPIED"):
                self.publish()
            lib.return_value = object()
            with self.assertRaisesRegex(DataError, "OCCUPIED"):
                self.publish()
            fallback.assert_not_called()

    def test_distinct_io_error_is_not_a_collision(self):
        with patch.object(atomic.sys, "platform", "linux"), patch.object(
                atomic, "_linux_rename", side_effect=OSError(errno.EIO, "read error")):
            with self.assertRaises(OSError) as raised:
                self.publish()
            self.assertEqual(raised.exception.errno, errno.EIO)

    def test_publish_to_unused_unicode_name(self):
        self.publish()
        self.assertFalse(self.source.exists())
        self.assertEqual((self.target / "item").read_bytes(), b"intact")
