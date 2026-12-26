"""Publication checks on tiny file inventories. The operator job runs the full rehearsal."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_kit as kit  # noqa: E402
from vision import DataError, sha  # noqa: E402


class PortableKit(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "Копия"
        self.output = base / "Набор.zip"
        self.pin = sha(b"controls")
        self.members = {kit.DATA: {"data/.release.lock": sha(b"")}, kit.CONTROLS: {"controls.json": self.pin}}
        for data, name, body in ((kit.DATA, "data/.release.lock", b""),
                                 (kit.CONTROLS, "controls.json", b"controls")):
            target = self.root / data / name
            target.parent.mkdir(parents=True)
            target.write_bytes(body)
        self.pages = {kit.M1: b"M1", kit.LAB: b"results", kit.LEDGERS: b"accounts",
                      "summary.json": b"{}"}
        def reports(root, pin, folder):
            self.assertEqual(pin, self.pin)
            return self.pages.copy(), self.members, {"controlsSha256": pin}
        self.enterContext(patch.object(kit, "reports", side_effect=reports))

    def test_rebuilds_published_pages_and_leaves_private_reports_behind(self):
        (self.root / kit.M1).write_bytes(b"changed")
        (self.root / "owner.local.json").write_bytes(b"private")
        result = kit.execute(self.root, self.pin, output=self.output)
        self.assertEqual(result["status"], "DEMO_KIT_CREATED")
        self.assertEqual(result["zipSha256"], sha(self.output.read_bytes()))
        target = self.output.parent / "restored"
        with ZipFile(self.output) as archive:
            self.assertEqual(archive.read(kit.M1), b"M1")
            self.assertNotIn("owner.local.json", archive.namelist())
            self.assertEqual(archive.read("data-kit/data/.release.lock"), b"")
            self.assertNotIn(str(self.root).encode(), archive.read(kit.CHECKSUMS))
            self.assertEqual(len(archive.namelist()), result["files"])
            archive.extractall(target)
        self.assertEqual(kit.execute(target, self.pin)["status"], "DEMO_KIT_VERIFIED")
        second = self.output.with_name("second.zip")
        kit.execute(self.root, self.pin, output=second)
        self.assertEqual(second.read_bytes(), self.output.read_bytes())
        (target / kit.LAB).write_bytes(b"different")
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            kit.execute(target, self.pin)
        (target / kit.LAB).write_bytes(b"results")
        (target / "another.html").touch()
        with self.assertRaisesRegex(DataError, "KIT_CONTENTS"):
            kit.execute(target, self.pin)

    def test_names_portable_and_unambiguous(self):
        for name in ("", "x/../x", "/absolute", "x//x", "a/b.", "a/b:c", "C:/a", "x\\y", "x/CON.log", "x\ny"):
            self.assertFalse(kit.safe_name(name), name)
        for name in ("BTC-USDT-1d-2018-08.zip.CHECKSUM", "paper/views/00/review.html", "data/.publish.lock"):
            self.assertTrue(kit.safe_name(name))
        self.members[kit.CONTROLS]["CONTROLS.json"] = self.pin
        with self.assertRaisesRegex(DataError, "KIT_NAME"):
            kit.execute(self.root, self.pin, output=self.output)
        self.assertFalse(self.output.exists())

    def test_windows_conflicts_between_files_and_parent_folders(self):
        for name in ("data", "DATA", "Data/other.txt", "data/.release.lock/other.txt"):
            with self.subTest(name=name), self.assertRaisesRegex(DataError, "KIT_NAME"):
                kit.checksums(self.pages, {kit.DATA: {**self.members[kit.DATA], name: self.pin}})

    def test_no_replacement_even_on_race_or_changed_file(self):
        for target in (self.root / "in-place.zip", self.output.with_suffix(".html")):
            with self.assertRaisesRegex(DataError, "KIT_DESTINATION"):
                kit.execute(self.root, self.pin, output=target)
            self.assertFalse(target.exists())
        path = self.root / kit.CONTROLS / "controls.json"
        path.write_bytes(b"other")
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            kit.execute(self.root, self.pin, output=self.output)
        self.assertFalse(self.output.exists())
        path.write_bytes(b"controls")

        def compete(staged, target):
            self.assertTrue(staged.is_file())
            target.write_bytes(b"theirs")
            raise FileExistsError()

        with patch.object(kit.os, "link", side_effect=compete), self.assertRaisesRegex(DataError, "KIT_EXISTS"):
            kit.execute(self.root, self.pin, output=self.output)
        with self.assertRaisesRegex(DataError, "KIT_EXISTS"):
            kit.execute(self.root, self.pin, output=self.output)
        self.assertEqual(self.output.read_bytes(), b"theirs")
        self.assertFalse(list(self.output.parent.glob(".demo-kit-*")))
