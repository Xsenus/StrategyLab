"""Offline races and immutable retries for the Python release publisher."""

import errno
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import atomic_directory
import dataset
from vision import DataError


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dest = self.root / "версии" / "release"
        self.files = {"manifest.json": b"first", "quality.json": b"checked"}

    def test_exact_retry_is_read_only_and_conflicts_preserve_original(self):
        dataset.publish(self.dest, self.files)
        with patch.object(Path, "write_bytes", side_effect=AssertionError):
            dataset.publish(self.dest, dict(reversed(list(self.files.items()))))
            for other in ({"manifest.json": b"first"},
                          {**self.files, "another": b"x"},
                          {**self.files, "quality.json": b"changed"}):
                with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
                    dataset.publish(self.dest, other)
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, self.files)

    def test_cannot_replace_concurrent_empty_directory(self):
        original = atomic_directory.publish_new
        reserved = []

        def race(source, target, code):
            target.mkdir()
            reserved.append(target.stat())
            original(source, target, code)

        with patch.object(atomic_directory, "publish_new", race), self.assertRaisesRegex(
                DataError, "^RELEASE_CONFLICT$"):
            dataset.publish(self.dest, self.files)
        self.assertTrue(os.path.samestat(self.dest.stat(), reserved[0]))
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_concurrent_writers_must_agree_on_every_byte(self):
        original = atomic_directory.publish_new
        ready = Barrier(2, timeout=10)

        def race(source, target, code):
            ready.wait()
            original(source, target, code)

        def write(body):
            try:
                dataset.publish(self.dest, {"a": body, "b": body})
                return body
            except DataError as error:
                return str(error)

        with patch.object(atomic_directory, "publish_new", race), ThreadPoolExecutor(2) as pool:
            for i, bodies in enumerate(((b"same", b"same"), (b"left", b"right"))):
                self.dest = self.root / str(i)
                results = list(pool.map(write, bodies))
                winner = (self.dest / "a").read_bytes()
                self.assertIn(winner, bodies)
                self.assertEqual((self.dest / "b").read_bytes(), winner)
                self.assertEqual(results, [body if body == winner else "RELEASE_CONFLICT" for body in bodies])
        self.assertFalse(list(self.root.glob(".pending-*")))

    def test_bad_names_and_aliases_are_rejected_before_staging(self):
        for name in ("", ".", "..", "../escaped", "sub/data", "sub\\data", "/absolute",
                     "C:drive", "CON.json", "aux", "tail.", "file:stream", "MANIFEST.JSON"):
            with self.subTest(name=name), self.assertRaisesRegex(DataError, "^RELEASE_NAME$"):
                dataset.publish(self.dest, {**self.files, name: b"bad"})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_redirected_parent_target_or_member(self):
        real = self.root / "real"
        dataset.publish(real, self.files)
        link = self.root / "alias"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symbolic links requires a platform privilege")
        for target in (link, link / "new" / "version"):
            with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
                dataset.publish(target, self.files)
        self.assertFalse((real / "new").exists())
        dataset.publish(self.dest, self.files)
        item = self.dest / "quality.json"
        item.unlink()
        item.symlink_to(real / item.name)
        with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
            dataset.publish(self.dest, self.files)
        self.assertTrue(item.is_symlink())

    def test_hard_links_and_non_regular_members_are_conflicts(self):
        dataset.publish(self.dest, self.files)
        member = self.dest / "manifest.json"
        member.unlink()
        member.mkdir()
        with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
            dataset.publish(self.dest, self.files)
        member.rmdir()
        target = self.root / "other"
        target.write_bytes(self.files[member.name])
        member.hardlink_to(target)
        with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
            dataset.publish(self.dest, self.files)
        self.assertTrue(member.samefile(target))

    def test_reparse_attribute_prevents_reading_identical_bytes(self):
        dataset.publish(self.dest, self.files)
        original = Path.lstat
        for redirected in (self.dest.parent, self.dest, self.dest / "manifest.json"):
            def metadata(path):
                info = original(path)
                if path == redirected:
                    return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info

            with patch.object(Path, "lstat", metadata), patch.object(Path, "read_bytes", side_effect=AssertionError), \
                    self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
                dataset.publish(self.dest, self.files)

    def test_rename_io_failure_leaves_no_partial_result(self):
        failure = OSError(errno.EIO, "failed")
        with patch.object(atomic_directory, "publish_new", side_effect=failure), \
                self.assertRaises(OSError) as caught:
            dataset.publish(self.dest, self.files)
        self.assertIs(caught.exception, failure)
        self.assertEqual(list(self.dest.parent.iterdir()), [])
        dataset.publish(self.dest, self.files)

    def test_sync_rechecks_unchanged_version_before_reuse(self):
        # The importer and transport are absent in the Python-only test job.
        pair = dict(id="a" * 64, rows=dataset.DAYS, first=str(dataset.START),
                    last=str(dataset.STOP - dataset.DAY), duplicates=0, zero_volume_days=0)
        snapshot = self.root / "snapshots" / pair["id"]
        snapshot.mkdir(parents=True)
        (snapshot / "manifest.json").write_bytes(b"pair")
        inputs = {symbol: (b"csv", []) for symbol in dataset.SYMBOLS}
        with (patch.object(dataset, "DLL", Path(__file__)),
              patch.object(dataset, "download", return_value=inputs),
              patch.object(dataset, "import_pair", return_value=pair),
              patch.object(dataset, "read_dataset")):
            version = dataset.sync(self.root)
            self.assertEqual(dataset.sync(self.root), version)
            unexpected = self.root / "versions" / version / "extra"
            unexpected.write_bytes(b"keep")
            with self.assertRaisesRegex(DataError, "^RELEASE_CONFLICT$"):
                dataset.sync(self.root)
            self.assertEqual(dataset.latest(self.root), version)
            self.assertEqual(unexpected.read_bytes(), b"keep")
