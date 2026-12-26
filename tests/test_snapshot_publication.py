"""Offline black-box checks for immutable daily-v1 snapshots."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_import import DLL, EXAMPLE


class SnapshotPublicationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.input = self.work / "input.csv"
        self.input.write_bytes(EXAMPLE)
        self.root = self.work / "данные 1" / "snapshots"
        key = "StrategyLab/daily-v1/2024-03-02/" + hashlib.sha256(EXAMPLE).hexdigest()
        self.final = self.root / hashlib.sha256(key.encode()).hexdigest()

    def invoke(self, root=None, *, conflict=False):
        command = ["dotnet", str(DLL), "import", str(self.input), "2024-03-02", str(root or self.root)]
        result = subprocess.run(command, capture_output=True, timeout=20)
        if conflict:
            self.assertEqual((result.returncode, result.stdout), (3, b""), result.stderr)
            self.assertEqual(json.loads(result.stderr), dict(status="REJECTED", error="SNAPSHOT_CONFLICT", line=0))
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["id"], self.final.name)
        self.assertEqual(self.input.read_bytes(), EXAMPLE)

    def symlink(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (NotImplementedError, OSError):
            self.skipTest("Creating symbolic links requires a platform privilege")

    def test_retries_preserve_every_file_and_ignore_unrelated_staging(self):
        self.invoke()
        pending = self.root / ".pending-abandoned"
        pending.mkdir()
        (pending / "source.csv").write_bytes(b"unfinished")
        for path in self.final.iterdir():
            os.utime(path, (1_700_000_000, 1_700_000_000))

        def inventory():
            return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in self.final.iterdir()}

        before = inventory()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(self.invoke, [self.root] * 3))
        self.assertEqual(inventory(), before)
        self.assertEqual(set(self.root.iterdir()), {self.final, pending})
        self.assertEqual((pending / "source.csv").read_bytes(), b"unfinished")

    def test_reserved_names_and_incomplete_publications_are_never_replaced(self):
        self.final.mkdir(parents=True)
        before = self.final.stat()
        self.invoke(conflict=True)
        self.assertTrue(os.path.samestat(before, self.final.stat()))
        self.assertEqual(list(self.final.iterdir()), [])
        source = self.final / "source.csv"
        source.write_bytes(EXAMPLE)
        self.invoke(conflict=True)
        self.assertEqual(list(self.final.iterdir()), [source])
        source.unlink()
        self.final.rmdir()
        self.final.write_bytes(b"reserved")
        self.invoke(conflict=True)
        self.assertEqual(self.final.read_bytes(), b"reserved")
        self.assertEqual(list(self.root.iterdir()), [self.final])

    def test_extra_entries_or_case_changed_names_are_conflicts(self):
        self.invoke()
        extra = self.final / ".extra"
        extra.write_bytes(b"keep")
        self.invoke(conflict=True)
        self.assertEqual(extra.read_bytes(), b"keep")
        extra.unlink()
        extra.mkdir()
        self.invoke(conflict=True)
        extra.rmdir()
        name = self.final / "bars.csv"
        name.rename(extra)
        extra.rename(self.final / "BARS.CSV")
        self.invoke(conflict=True)
        self.assertIn("BARS.CSV", {p.name for p in self.final.iterdir()})

    def test_same_length_damage_in_each_payload_is_detected_and_preserved(self):
        self.invoke()
        for name in ("source.csv", "bars.csv", "manifest.json"):
            with self.subTest(name=name):
                member = self.final / name
                original = member.read_bytes()
                changed = original[:-1] + bytes([original[-1] ^ 1])
                member.write_bytes(changed)
                self.invoke(conflict=True)
                self.assertEqual(member.read_bytes(), changed)
                member.write_bytes(original)

    def test_parent_and_snapshot_aliases_cannot_redirect_publication(self):
        actual = self.work / "external"
        actual.mkdir()
        self.symlink(self.root.parent, actual, directory=True)
        self.invoke(conflict=True)
        self.assertEqual(list(actual.iterdir()), [])
        self.root.parent.unlink()
        self.invoke()
        saved = actual / "saved"
        self.final.rename(saved)
        self.symlink(self.final, saved, directory=True)
        self.invoke(conflict=True)
        self.assertTrue(self.final.is_symlink())
        self.assertEqual((saved / "source.csv").read_bytes(), EXAMPLE)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_junction_requires_no_symlink_privilege(self):
        actual = self.work / "outside"
        actual.mkdir()
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.root.parent), str(actual)],
                       check=True, capture_output=True, timeout=10)
        self.invoke(conflict=True)
        self.assertEqual(list(actual.iterdir()), [])

    def test_identical_linked_bytes_do_not_certify_a_snapshot(self):
        self.invoke()
        source = self.final / "source.csv"
        source.unlink()
        source.hardlink_to(self.input)
        self.invoke(conflict=True)
        self.assertTrue(source.samefile(self.input))

    def test_symbolic_link_can_even_have_the_expected_size(self):
        self.invoke()
        source = self.final / "source.csv"
        # On Unix a link's reported length is the length of its target path.
        relative = Path("..") / ("a" * (len(EXAMPLE) - 3) if os.name != "nt" else "other.csv")
        source.rename(self.final / relative)
        self.symlink(source, relative)
        self.invoke(conflict=True)
        self.assertTrue(source.is_symlink())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Unix named pipe")
    def test_named_pipe_is_rejected_before_open(self):
        self.invoke()
        path = self.final / "manifest.json"
        path.unlink()
        os.mkfifo(path)
        self.invoke(conflict=True)
        self.assertTrue(path.is_fifo())
