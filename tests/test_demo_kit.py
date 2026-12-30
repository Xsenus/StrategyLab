"""Publication checks on tiny file inventories. The operator job runs the full rehearsal."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_kit as kit  # noqa: E402
from vision import DataError, sha  # noqa: E402


class KitDiagnosis(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "copy"
        self.root.mkdir()
        self.pin = sha(b"controls")
        self.output = base / "out.zip"

    def failure(self, check, *options, action="verify"):
        args = [action, "--root", str(self.root), "--sha256", self.pin, *options]
        if action == "pack":
            args += ["--output", str(self.output)]
        out, err = StringIO(), StringIO()
        # The control review runs M1 before the kit's own HTML rendering step.
        with patch.object(kit.control_review, "build", side_effect=lambda *a: check()), \
                redirect_stdout(out), redirect_stderr(err):
            code = kit.main(args)
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertFalse(self.output.exists())
        return json.loads(err.getvalue())

    def test_only_diagnosed_verification_reports_changes_in_history(self):
        m1 = kit.m1_review
        code = m1.code_hashes(m1.HISTORY_MODULES)
        del code["dataset"]
        code["vision"] = "0" * 64
        code["untrusted/path"] = "private"
        saved = dict(demo=True, dataset=self.pin, files=dict.fromkeys(m1.OUTPUTS),
                     code=code, python="private", numpy=m1.np.__version__, pandas="private")

        def history():
            with patch.object(m1.dataset, "_check_release"), patch.object(m1, "rights"), \
                    patch.object(m1, "metadata", return_value=saved):
                m1.check_history(self.root, self.pin, self.pin, SimpleNamespace(demo=True), {})

        plain = dict(error="M1_ENVIRONMENT")
        self.assertEqual(self.failure(history), plain)
        self.assertEqual(self.failure(history, action="pack"), plain)
        self.assertEqual(self.failure(history, "--diagnose"), dict(plain, environment=dict(
            stage="history", modules=["dataset", "vision"], versions=["python", "pandas"],
            unexpectedModules=True)))

    def compare_manifest(self, code):
        saved = dict(dataset=self.pin, status="MATCH", mode="development", code=code,
                     python=sys.version.split()[0])
        body = kit.encode(saved)
        folder = self.root / "reports" / "comparison" / sha(body)
        folder.mkdir(parents=True)
        (folder / "comparison.json").write_bytes(body)

        def compare():
            kit.m1_review.check_lean(self.root, self.pin, sha(body), {})

        reply = self.failure(compare, "--diagnose")
        self.assertEqual((folder / "comparison.json").read_bytes(), body)
        return reply

    def test_comparison_diagnoses_only_its_own_modules_and_python(self):
        code = kit.m1_review.code_hashes(kit.m1_review.COMPARISON_MODULES)
        code["lean_replay"] = "1" * 64
        self.assertEqual(self.compare_manifest(code), dict(error="M1_ENVIRONMENT",
                         environment=dict(stage="comparison", modules=["lean_replay"], versions=[])))

    def test_extra_module_alone_is_rejected_without_disclosing_its_name(self):
        code = kit.m1_review.code_hashes(kit.m1_review.COMPARISON_MODULES)
        code["private/unknown"] = sha(b"extra")
        self.assertEqual(self.compare_manifest(code), dict(error="M1_ENVIRONMENT",
                         environment=dict(stage="comparison", modules=[], versions=[], unexpectedModules=True)))

    def test_malformed_module_list_and_missing_version_preserve_error_codes(self):
        m1 = kit.m1_review
        saved = dict(dataset=self.pin, mode="development", status="MATCH", code=["private"])

        def compare():
            with patch.object(m1.dataset, "_check_release"), patch.object(m1, "metadata", return_value=saved):
                m1.check_lean(self.root, self.pin, self.pin, {})

        self.assertEqual(self.failure(compare, "--diagnose"), dict(error="M1_ENVIRONMENT",
                         environment=dict(stage="comparison", modules=[], versions=["python"],
                                          invalidModuleMap=True)))
        saved["code"] = m1.code_hashes(m1.COMPARISON_MODULES)
        self.assertEqual(self.failure(compare, "--diagnose"), dict(error="KIT_INPUT"))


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
        self.pages = {kit.M1: b"M1", kit.LAB: b"results", kit.LEDGERS: b"accounts"}

        def reports(root, pin, folder):
            self.assertEqual(pin, self.pin)
            result = dict(controlsSha256=pin, pages={k: sha(v) for k, v in self.pages.items()})
            return {**self.pages, "summary.json": kit.encode(result)}, self.members, result
        self.enterContext(patch.object(kit, "reports", side_effect=reports))

    def transfer(self):
        packed = kit.execute(self.root, self.pin, output=self.output)
        destination = self.output.with_name("Полученная копия")
        return packed["zipSha256"], destination

    def test_receive_publishes_only_after_verification_and_keeps_both_digests(self):
        digest, target = self.transfer()
        original = kit.reports.side_effect

        def verify(stage, *args):
            self.assertFalse(target.exists())
            self.assertNotEqual(stage, target)
            return original(stage, *args)

        args = ["receive", "--archive", str(self.output), "--zip-sha256", digest.upper(),
                "--sha256", self.pin, "--destination", str(target)]
        with patch.object(kit, "reports", side_effect=verify), redirect_stdout(StringIO()) as out:
            self.assertEqual(kit.main(args), 0)
        proof = json.loads(out.getvalue())
        self.assertEqual(proof, dict(kit.execute(target, self.pin), zipSha256=digest))
        self.assertEqual(proof["controlsSha256"], self.pin)
        self.assertEqual(sha(self.output.read_bytes()), digest)
        with self.assertRaisesRegex(DataError, "KIT_EXISTS"):
            kit.receive(self.output, digest, self.pin, target)
        self.assertFalse(list(target.parent.glob(".demo-kit-*")))

    def test_receive_checks_each_pin_before_rendering_and_leaves_no_copy(self):
        digest, target = self.transfer()
        for expected, pin in ((sha(b"wrong zip"), self.pin), (digest, sha(b"wrong controls"))):
            args = ["receive", "--archive", str(self.output), "--zip-sha256", expected,
                    "--sha256", pin, "--destination", str(target)]
            with self.subTest(pin=pin), patch.object(kit, "reports") as render, \
                    redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(kit.main(args), 2)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(json.loads(err.getvalue()), {"error": "DIGEST_MISMATCH"})
                render.assert_not_called()
                self.assertFalse(target.exists())
                self.assertFalse(list(target.parent.glob(".demo-kit-*")))

    def test_receive_rejects_ambiguous_names_before_materializing_members(self):
        for name in ("data-kit/../wrong", "data-kit/DATA/other", "data-kit/data",
                     "data-kit/file.", "data-kit/CON.log", "other.txt"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp).resolve()
                archive, target = folder / "test.zip", folder / "copy"
                with ZipFile(archive, "w") as stream:
                    stream.writestr("data-kit/data/.release.lock", b"")
                    stream.writestr(name, b"")
                with patch.object(ZipFile, "open", side_effect=AssertionError("unexpected read")), \
                        self.assertRaisesRegex(DataError, "KIT_NAME|KIT_CONTENTS"):
                    kit.receive(archive, sha(archive.read_bytes()), self.pin, target)
                self.assertEqual(list(folder.iterdir()), [archive])

    def test_receive_rejects_duplicates_and_limits_before_rendering(self):
        digest, target = self.transfer()
        with self.assertRaisesRegex(DataError, "KIT_NAME"):
            kit.check_names(["data-kit/x", "data-kit/x"])
        for limit in ("MAX_ZIP_BYTES", "MAX_EXPANDED_BYTES", "MAX_MEMBERS"):
            with self.subTest(limit=limit), patch.object(kit, limit, 1), \
                    patch.object(kit, "reports") as render, self.assertRaisesRegex(DataError, "KIT_ZIP_SIZE"):
                kit.receive(self.output, digest, self.pin, target)
            render.assert_not_called()
            self.assertFalse(target.exists())
            self.assertFalse(list(target.parent.glob(".demo-kit-*")))

    def test_receive_diagnoses_m1_without_publishing_a_partial_copy(self):
        digest, target = self.transfer()
        mismatch = kit.m1_review.EnvironmentMismatch("history", {"code": {}}, {"vision": "1"}, {})
        args = ["receive", "--archive", str(self.output), "--zip-sha256", digest, "--diagnose",
                "--sha256", self.pin, "--destination", str(target)]
        with patch.object(kit, "reports", side_effect=mismatch), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(kit.main(args), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue()), {"error": "M1_ENVIRONMENT", "environment": mismatch.details})
        self.assertFalse(target.exists())
        self.assertFalse(list(target.parent.glob(".demo-kit-*")))

    def test_receive_discards_stage_on_late_change_failure_or_competing_destination(self):
        digest, target = self.transfer()
        saved = self.output.read_bytes()
        original = kit.reports.side_effect
        for case, message in (("page", "DIGEST_MISMATCH"), ("archive", "DIGEST_MISMATCH"),
                              ("competing", "KIT_EXISTS")):
            def during_check(stage, *args):
                result = original(stage, *args)
                if case == "page":
                    (stage / kit.LAB).write_bytes(b"different")
                elif case == "archive":
                    self.output.write_bytes(b"edited")
                else:
                    target.mkdir()
                    (target / "owner.txt").write_bytes(b"theirs")
                return result

            self.output.write_bytes(saved)
            with self.subTest(case=case), patch.object(kit, "reports", side_effect=during_check), \
                    self.assertRaisesRegex(DataError, message):
                kit.receive(self.output, digest, self.pin, target)
            self.assertFalse(list(target.parent.glob(".demo-kit-*")))
            if case == "competing":
                self.assertEqual([p.name for p in target.iterdir()], ["owner.txt"])
                self.assertEqual((target / "owner.txt").read_bytes(), b"theirs")
            else:
                self.assertFalse(target.exists())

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
        verified = kit.execute(target, self.pin)
        self.assertEqual(verified["status"], "DEMO_KIT_VERIFIED")
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(kit.main(["verify", "--root", str(target), "--sha256", self.pin, "--diagnose"]), 0)
        self.assertEqual((json.loads(out.getvalue()), err.getvalue()), (verified, ""))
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

    def test_v1_accepts_only_exact_pages_with_their_own_summary_and_checksums(self):
        old = b"before\nafter"
        new = b"before" + kit.lab_view.comparison_link().encode("utf-8") + b"\nafter"
        copies = {}
        for name, body in (("old", old), ("new", new)):
            self.pages[kit.LAB] = body
            output = self.output.with_name(name + ".zip")
            copies[name] = output.with_suffix("")
            kit.execute(self.root, self.pin, output=output)
            with ZipFile(output) as archive:
                self.assertEqual(archive.read(kit.LAB), body)
                archive.extractall(copies[name])

        # The current renderer always emits the new version, even on old inputs.
        for name, body in (("old", old), ("new", new)):
            target = copies[name]
            result = kit.execute(target, self.pin)
            self.assertEqual(result["pages"][kit.LAB], sha(body))
            self.assertEqual(result["status"], "DEMO_KIT_VERIFIED")
            (target / kit.LAB).write_bytes(b"!" + body[1:])
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                kit.execute(target, self.pin)
            (target / kit.LAB).write_bytes(body)
        for file in (kit.LAB, "summary.json", kit.CHECKSUMS):
            path = copies["old"] / file
            original = path.read_bytes()
            path.write_bytes((copies["new"] / file).read_bytes())
            with self.subTest(file=file), self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                kit.execute(copies["old"], self.pin)
            path.write_bytes(original)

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

    def test_final_verification_rechecks_both_trees_after_rendering(self):
        kit.execute(self.root, self.pin, output=self.output)
        for name, body in (("data-kit/data/.release.lock", b"X"),
                           ("control-kit/controls.json", b"controlX"),
                           ("data-kit/data/extra", b""),
                           ("control-kit/extra", b"")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                target = Path(temp).resolve()
                with ZipFile(self.output) as archive:
                    archive.extractall(target)
                original = kit.reports.side_effect

                def during_render(*args):
                    result = original(*args)
                    (target / name).write_bytes(body)
                    return result

                with patch.object(kit, "reports", side_effect=during_render), self.assertRaises(DataError):
                    kit.execute(target, self.pin)

    def test_no_zip_on_change_after_last_member_was_written(self):
        check = ZipFile.testzip

        def during_verification(archive):
            (self.root / kit.CONTROLS / "controls.json").write_bytes(b"controlX")
            return check(archive)

        with patch.object(ZipFile, "testzip", during_verification), self.assertRaises(DataError):
            kit.execute(self.root, self.pin, output=self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.output.parent.glob(".demo-kit-*")))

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
