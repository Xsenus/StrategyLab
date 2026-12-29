"""Registry bundle rehearsals with synthetic inputs, no database or network."""

import contextlib
import errno
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from bundle_alias import directory_alias
from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import recover_report  # noqa: E402
import registry_bundle as bundle  # noqa: E402
from search import FIXED, search  # noqa: E402
from snapshot_copy import check_source  # noqa: E402


class RegistryBundle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.source = Path(tmp.name)
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(cls.source)
            cls.validation = dataset.sync(cls.source / "validation", validation=True)
        spec = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        cls.digest = search(cls.source, spec, version)
        cls.summary = Path("search") / cls.digest / "summary.json"
        key = json.loads((cls.source / cls.summary).read_bytes())["fingerprint"]
        time = "2026-03-01T04:30:59+00:00"
        cls.job = dict(id=str(uuid.uuid4()), spec=spec, dataset=version, state="completed",
                       created_at=time, updated_at=time, attempts=1, progress=100, lease=None,
                       error=None, fingerprint=key)
        cls.result = dict(fingerprint=key, digest=cls.digest, variants=1, created_at=time)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "source"
        for folder in ("versions", "snapshots", "search", "validation"):
            shutil.copytree(self.source / folder, self.root / folder)
        self.target = base / "bundle"
        self.file = self.root / "full.registry.local.json"
        self.save([self.job], [self.result])

    def save(self, jobs, results):
        data = vision.encode(dict(schema=1, jobs=jobs, results=results))
        self.file.write_bytes(data)
        self.pin = vision.sha(data)

    def create(self):
        return bundle.create(self.root, self.file, self.pin, self.target)["manifestSha256"]

    def cli(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", bundle.__file__, *args],
                              capture_output=True, timeout=30)

    def descriptor(self, job, budget):
        body = json.dumps(dict(passport=job["spec"], dataset=job["dataset"], budget=budget),
                          separators=(",", ":")).encode()
        return vision.sha(body), body

    def test_registry_bundle_below_directory_alias(self):
        base = self.target.parent
        real = base / "physical"
        real.mkdir()
        alias = directory_alias(base / "alias", real)
        self.target = alias / "bundle"
        digest = self.create()
        self.assertEqual(bundle.verify(self.target, digest)["status"], "BUNDLE_VERIFIED")
        link = directory_alias(base / "direct", self.target)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
            bundle.verify(link, digest)

    def change_after_registry(self, relative):
        verify = bundle.backup.verify

        def changed(members, data):
            result = verify(members, data)
            if members.stage is None:
                path = members.root / relative
                original = path.read_bytes()
                path.write_bytes(b"!" + original[1:])
            return result

        self.enterContext(patch.object(bundle.backup, "verify", side_effect=changed))

    def test_registry_changed_during_inventory_prevents_publication(self):
        self.change_after_registry(bundle.REGISTRY)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CHANGED"):
            self.create()
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.target.parent.glob(".pending-bundle-*")))
        self.assertEqual(vision.sha(self.file.read_bytes()), self.pin)

    def test_registry_manifest_changed_during_verification(self):
        pin = self.create()
        self.change_after_registry(bundle.INDEX)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CHANGED"):
            bundle.verify(self.target, pin)

    def test_result_replaced_after_registry_review(self):
        pin = self.create()
        self.change_after_registry(self.summary)
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CHANGED"):
            bundle.verify(self.target, pin)

    def test_cli_restore_only_the_description_from_a_moved_v1_copy(self):
        second = dict(self.job, id=str(uuid.uuid4()))
        self.save([self.job, second], [self.result])
        (self.root / bundle.DEMO).touch()
        study, raw = self.descriptor(second, 1)
        pin = self.create()
        moved = self.target.rename(self.target.with_name("copy #2"))
        self.root.rename(self.root.with_name("unavailable"))
        self.assertFalse((moved / "studies").exists())
        before = {p: p.read_bytes() for p in moved.rglob("*") if p.is_file()}
        result = self.cli("recover-study", "--root", moved, "--sha256", pin, "--run-id", second["id"],
                          "--study-id", study, "--destination", self.target)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(json.loads(result.stdout), dict(status="STUDY_RECOVERED", manifestSha256=pin,
                         registrySha256=self.pin, demoMarker=True, studyId=study, runId=second["id"],
                         state="completed", dataset=second["dataset"], budget=1, resultDigest=self.digest))
        path = self.target / "studies" / (study + ".json")
        self.assertEqual({p: p.read_bytes() for p in self.target.rglob("*") if p.is_file()}, {path: raw})
        self.assertEqual(before, {p: p.read_bytes() for p in moved.rglob("*") if p.is_file()})

    def test_unsuccessful_launch_has_its_own_budget_and_no_borrowed_result(self):
        cancelled = dict(self.job, id=str(uuid.uuid4()), state="cancelled", fingerprint=None, progress=0)
        failed = dict(cancelled, id=str(uuid.uuid4()), state="failed", error="FAILED",
                      spec=dict(mode="explore", symbol="ALL", family="single", min=7, max=20, step=4))
        self.save([self.job, cancelled, failed], [self.result])
        pin = self.create()
        for job, budget in ((cancelled, 1), (failed, 56)):
            study, raw = self.descriptor(job, budget)
            target = self.root.parent / job["state"]
            receipt = bundle.recover_study(self.target, pin, study, job["id"], target)
            self.assertEqual((receipt["state"], receipt["budget"], receipt["resultDigest"]),
                             (job["state"], budget, None))
            self.assertEqual((target / "studies" / (study + ".json")).read_bytes(), raw)

    def test_recovery_requires_matching_receipt_and_an_intact_complete_copy(self):
        other = dict(self.job, id=str(uuid.uuid4()), state="cancelled", fingerprint=None, progress=0,
                     spec=FIXED, dataset=self.validation)
        night = dict(other, id=bundle.backup.night_id("2026-03-01"), dataset=self.job["dataset"],
                     spec=dict(bundle.backup.NIGHT, day="2026-03-01"))
        self.save([self.job, other, night], [self.result])
        pin = self.create()
        study, _ = self.descriptor(self.job, 1)
        target = self.root.parent / "restored"
        for run, code in ((other["id"], "BUNDLE_STUDY"), (night["id"], "BUNDLE_STUDY_MODE"),
                          (str(uuid.uuid4()), "BUNDLE_STUDY_RUN")):
            with self.subTest(run=run), self.assertRaisesRegex(vision.DataError, "^" + code + "$"):
                bundle.recover_study(self.target, pin, study, run, target)
            self.assertFalse(target.exists())
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            bundle.recover_study(self.target, "0" * 64, study, self.job["id"], target)
        # Even damage to a snapshot for another job must block recovery.
        next((self.target / "validation/snapshots").glob("*/bars.csv")).write_bytes(b"changed")
        result = self.cli("recover-study", "--root", self.target, "--sha256", pin, "--study-id", study,
                          "--run-id", self.job["id"], "--destination", target)
        self.assertEqual((result.returncode, result.stdout), (3, b""))
        self.assertEqual(json.loads(result.stderr), {"error": "DIGEST_MISMATCH"})
        self.assertFalse(target.exists())

    def test_recovery_never_replaces_a_directory_or_publishes_partial_bytes(self):
        pin = self.create()
        study, _ = self.descriptor(self.job, 1)
        args = (self.target, pin, study, self.job["id"])
        for target in (self.root, self.target / "inside"):
            with self.assertRaisesRegex(vision.DataError, "BUNDLE_DESTINATION"):
                bundle.recover_study(*args, target)
        target = self.root.parent / "restored"
        with patch.object(Path, "write_bytes", return_value=0), self.assertRaisesRegex(
                vision.DataError, "BUNDLE_CONTENTS"):
            bundle.recover_study(*args, target)
        self.assertFalse(target.exists())
        publish = bundle.publish_new

        def compete(stage, dest, code):
            dest.mkdir()
            (dest / "kept").touch()
            publish(stage, dest, code)

        with patch.object(bundle, "publish_new", compete), self.assertRaisesRegex(
                vision.DataError, "BUNDLE_DESTINATION"):
            bundle.recover_study(*args, target)
        self.assertEqual(list(target.iterdir()), [target / "kept"])
        self.assertFalse(list(target.parent.glob(".pending-study-*")))

    def test_move_without_source_and_reuse_in_registry_drill(self):
        jobs = [self.job, dict(self.job, id=str(uuid.uuid4()))]
        for state in ("cancelled", "failed"):
            jobs.append(dict(self.job, id=str(uuid.uuid4()), spec=FIXED, dataset=self.validation,
                             state=state, fingerprint=None, progress=0))
        self.save(jobs, [self.result])
        (self.root / bundle.DEMO).write_bytes(b"operator note")
        (self.root / self.summary.parent / "private.txt").touch()
        (self.root / "settings.local.json").touch()
        result = self.cli("create", "--root", self.root, "--file", self.file, "--sha256", self.pin,
                          "--destination", self.target)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "BUNDLE_CREATED")
        data = self.file.read_bytes()
        self.root.rename(self.root.with_name("disconnected"))
        root = self.target.rename(self.target.with_name("moved"))
        result = self.cli("verify", "--root", root, "--sha256", receipt["manifestSha256"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(receipt, status="BUNDLE_VERIFIED",
                         registrySha256=self.pin, demoMarker=True, jobs=4, datasets=2, results=1, files=20))
        self.assertEqual((root / bundle.DEMO).read_bytes(), bundle.LABEL)
        self.assertFalse((root / "settings.local.json").exists())
        self.assertFalse((root / self.summary.parent / "private.txt").exists())
        with patch.object(bundle.backup, "database", return_value=b"ROLLED_BACK") as call:
            bundle.backup.execute("drill", root, root / bundle.REGISTRY, self.pin)
            call.assert_called_once_with("drill", data)
        (root / bundle.DEMO).unlink()
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_INDEX"):
            bundle.verify(root, receipt["manifestSha256"])

    def test_validation_includes_bootstrap_and_no_unreferenced_dataset(self):
        digest = search(self.root, FIXED, self.validation)
        report = Path("search") / digest
        key = json.loads((self.root / report / "summary.json").read_bytes())["fingerprint"]
        self.save([dict(self.job, spec=FIXED, dataset=self.validation, fingerprint=key)],
                  [dict(self.result, digest=digest, fingerprint=key, variants=36)])
        pin = self.create()
        self.assertFalse((self.target / "snapshots").exists())
        self.assertFalse((self.target / self.summary).exists())
        self.assertFalse((self.target / bundle.DEMO).exists())
        (self.target / report / "bootstrap.json").write_bytes(b"{}")
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            bundle.verify(self.target, pin)

    def test_external_pins_exact_members_and_missing_input(self):
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            bundle.create(self.root, self.file, "0" * 64, self.target)
        pin = self.create()
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            bundle.verify(self.target, self.pin)
        index = self.target / bundle.INDEX
        original = index.read_bytes()
        index.write_bytes(b'{"files":{"../other":{}}}')
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_INDEX"):
            bundle.verify(self.target, vision.sha(index.read_bytes()))
        index.write_bytes(original)
        extra = self.target / self.summary.parent / "extra"
        extra.mkdir()
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_CONTENTS"):
            bundle.verify(self.target, pin)
        extra.rmdir()
        next((self.target / "snapshots").glob("*/source.csv")).unlink()
        result = self.cli("verify", "--root", self.target, "--sha256", pin)
        self.assertEqual((result.returncode, result.stdout), (3, b""))
        self.assertEqual(json.loads(result.stderr), {"error": "BUNDLE_IO"})

    def test_never_replace_destination_or_publish_inside_source(self):
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_DESTINATION"):
            bundle.create(self.root, self.file, self.pin, self.root / "nested")
        publish = bundle.publish_new

        def compete(stage, target, conflict):
            target.mkdir()
            publish(stage, target, conflict)

        with patch.object(bundle, "publish_new", compete), self.assertRaisesRegex(
                vision.DataError, "BUNDLE_DESTINATION"):
            self.create()
        self.assertEqual(list(self.target.iterdir()), [])
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_DESTINATION"):
            self.create()

    def test_unusable_stage_and_disk_limit_leave_no_partial_copy(self):
        real_verify = bundle.verify

        def damaged(stage, pin, **options):
            (stage / self.summary).write_bytes(b"changed")
            real_verify(stage, pin, **options)

        with patch.object(bundle, "verify", damaged), self.assertRaisesRegex(
                vision.DataError, "DIGEST_MISMATCH"):
            self.create()
        args = ["bundle", "create", "--root", str(self.root), "--sha256", self.pin,
                "--file", str(self.file), "--destination", str(self.target)]
        error = io.StringIO()
        with patch.object(sys, "argv", args), contextlib.redirect_stderr(error), patch.object(
                Path, "write_bytes", side_effect=OSError(errno.ENOSPC, "private path")):
            self.assertEqual(bundle.main(), 3)
        self.assertEqual(json.loads(error.getvalue()), {"error": "DISK_LIMIT"})
        self.assertEqual(list(self.target.parent.iterdir()), [self.root])

    def test_missing_cancelled_input_or_changed_scope_blocks_publication(self):
        cancelled = dict(self.job, id=str(uuid.uuid4()), spec=FIXED, dataset=self.validation,
                         state="cancelled", fingerprint=None, progress=0, attempts=0)
        self.save([self.job, cancelled], [self.result])
        with patch.object(bundle, "marked", side_effect=[True, False]), self.assertRaisesRegex(
                vision.DataError, "BUNDLE_CHANGED"):
            self.create()
        next((self.root / "validation" / "snapshots").glob("*/bars.csv")).unlink()
        with self.assertRaises(FileNotFoundError):
            self.create()
        self.assertEqual(list(self.target.parent.iterdir()), [self.root])

    def test_failed_job_alone_retains_its_own_development_version(self):
        with patch.object(vision.Client, "get", side_effect=lambda path: response(path, adjust=2)):
            version = dataset.sync(self.root)
        self.assertNotEqual(version, self.job["dataset"])
        failed = dict(self.job, id=str(uuid.uuid4()), dataset=version, state="failed",
                      attempts=3, progress=50, fingerprint=None, error="INTERRUPTED")
        self.save([self.job, failed], [self.result])
        pin = self.create()
        info = bundle.verify(self.target, pin)
        self.assertEqual((info["jobs"], info["results"], info["datasets"]), (2, 1, 2))
        self.assertFalse((self.target / "validation").exists())
        manifest = self.target / "versions" / version / "manifest.json"
        series = json.loads(manifest.read_bytes())["series"]
        self.assertEqual(len(series), 2)
        inputs = [self.target / "snapshots" / item["id"] for item in series.values()]
        for snapshot in inputs:
            self.assertFalse((self.source / "snapshots" / snapshot.name).exists())
            self.assertTrue((snapshot / "bars.csv").is_file())
            self.assertTrue((snapshot / "source.csv").is_file())
        (inputs[0] / "source.csv").unlink()
        with self.assertRaises(FileNotFoundError):
            bundle.verify(self.target, pin)

    def test_disk_limit_partway_through_snapshot_write_cleans_up(self):
        real_open = Path.open
        partial = []

        @contextlib.contextmanager
        def open_file(path, mode="r", *args, **kwargs):
            with real_open(path, mode, *args, **kwargs) as stream:
                if mode != "xb" or path.name != "bars.csv":
                    yield stream
                    return
                write = stream.write

                def full(data):
                    partial.append(write(data[:32]))
                    stream.flush()
                    raise OSError(errno.ENOSPC, "private path")

                with patch.object(stream, "write", side_effect=full):
                    yield stream

        args = ["bundle", "create", "--root", str(self.root), "--sha256", self.pin,
                "--file", str(self.file), "--destination", str(self.target)]
        error = io.StringIO()
        with patch.object(sys, "argv", args), contextlib.redirect_stderr(error), patch.object(
                Path, "open", open_file), patch.object(bundle, "publish_new") as publish:
            self.assertEqual(bundle.main(), 3)
            publish.assert_not_called()
        self.assertEqual(partial, [32])
        self.assertEqual(json.loads(error.getvalue()), {"error": "DISK_LIMIT"})
        self.assertEqual(list(self.target.parent.iterdir()), [self.root])
        pin = self.create()
        self.assertEqual(bundle.verify(self.target, pin)["status"], "BUNDLE_VERIFIED")

    def test_refuse_link_even_when_the_bytes_match(self):
        path = self.root / self.summary
        moved = path.rename(self.root / "outside.json")
        try:
            path.symlink_to(moved)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
            self.create()
        with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
            bundle.backup.execute("verify", self.root, self.file, self.pin)
        self.assertFalse(self.target.exists())

    def test_external_hardlink_invalidates_transfer_and_recovery_with_unchanged_pins(self):
        pin = self.create()
        external = self.root.parent / "other-copy"
        out = self.root.parent / "restored"
        for member in (self.target / self.summary, next(self.target.glob("snapshots/*/source.csv"))):
            external.hardlink_to(member)
            try:
                with self.subTest(file=member.name):
                    with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
                        bundle.verify(self.target, pin)
                    with self.assertRaisesRegex(vision.DataError, "BUNDLE_PATH"):
                        bundle.backup.execute("verify", self.target, self.target / bundle.REGISTRY, self.pin)
                    with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH"):
                        recover_report.restore(self.target, self.digest, out)
                    self.assertFalse(out.exists())
            finally:
                external.unlink()
        self.assertEqual(bundle.verify(self.target, pin)["status"], "BUNDLE_VERIFIED")

    def repin_source(self, edit, *, keep_id=False, edit_bars=False):
        # Reissue every outer digest and generate a real result from this edition.
        old = self.root / "versions" / self.job["dataset"]
        release = json.loads((old / "manifest.json").read_bytes())
        entry = release["series"]["ETH/USDT"]
        folder = self.root / "snapshots" / entry["id"]
        meta = json.loads((folder / "manifest.json").read_bytes())
        raw = edit((folder / "source.csv").read_bytes())
        meta["source_sha256"] = vision.sha(raw)
        if not keep_id:
            new = vision.sha(f"StrategyLab/daily-v1/{vision.STOP}/{meta['source_sha256']}".encode())
            entry["id"] = meta["id"] = new
            folder = folder.rename(folder.with_name(new))
        (folder / "source.csv").write_bytes(raw)
        if edit_bars:
            bars = edit((folder / "bars.csv").read_bytes())
            (folder / "bars.csv").write_bytes(bars)
            meta["bars_sha256"] = vision.sha(bars)
        (folder / "manifest.json").write_bytes(vision.encode(meta))
        entry["manifest_sha256"] = vision.sha(vision.encode(meta))
        version = vision.sha(vision.encode(release))
        (old.rename(old.with_name(version)) / "manifest.json").write_bytes(vision.encode(release))
        digest = search(self.root, self.job["spec"], version)
        summary = json.loads((self.root / "search" / digest / "summary.json").read_bytes())
        key = summary["fingerprint"]
        self.save([dict(self.job, dataset=version, fingerprint=key)],
                  [dict(self.result, digest=digest, fingerprint=key)])
        return digest, (folder / "source.csv").relative_to(self.root).as_posix()

    def check_bad_source(self, edit, code, **options):
        digest, member = self.repin_source(edit, **options)
        with self.assertRaisesRegex(vision.DataError, code) as error:
            bundle.backup.execute("verify", self.root, self.file, self.pin, locate=True)
        self.assertEqual(error.exception.registry_location["file"], member)
        with patch.object(bundle.backup, "database", side_effect=AssertionError), \
                self.assertRaisesRegex(vision.DataError, code):
            bundle.backup.execute("drill", self.root, self.file, self.pin)
        with self.assertRaisesRegex(vision.DataError, code):
            self.create()
        self.assertFalse(self.target.exists())
        with patch.object(recover_report, "search", side_effect=AssertionError), \
                self.assertRaisesRegex(vision.DataError, code) as error:
            recover_report.restore(self.root, digest, self.target)
        self.assertEqual(error.exception.member, member)
        self.assertFalse(self.target.exists())
        # Read an already copied report, where verification cannot rely on a replay.
        for folder in (Path("snapshots"), Path("versions"), Path("search") / digest):
            shutil.copytree(self.root / folder, self.target / folder)
        with self.assertRaisesRegex(vision.DataError, code) as error:
            recover_report.verify_restored(self.target, digest)
        self.assertEqual(error.exception.member, member)

    def test_snapshot_id_covers_original_bytes_including_line_endings(self):
        self.check_bad_source(lambda raw: raw.replace(b"\n", b"\r\n"), "SNAPSHOT_ID", keep_id=True)

    def test_reissued_snapshot_id_cannot_hide_missing_candles(self):
        self.check_bad_source(lambda raw: raw.splitlines(keepends=True)[0], "SNAPSHOT_SOURCE")

    def test_reissued_snapshot_id_cannot_hide_one_changed_volume(self):
        self.check_bad_source(lambda raw: raw.replace(b",9\n", b",8\n", 1), "SNAPSHOT_SOURCE")

    def test_matching_zero_low_blocks_drill_bundle_and_standalone_restore(self):
        # RSI only uses closes, so it can reproduce this result despite the bad low.
        def zero_low(raw):
            header, first, rest = raw.split(b"\n", 2)
            fields = first.split(b",")
            fields[5] = b"0"
            return b"\n".join((header, b",".join(fields), rest))

        self.check_bad_source(zero_low, "SNAPSHOT_SOURCE", edit_bars=True)

    def test_exact_ohlc_bounds_even_when_both_files_agree(self):
        def check(prices):
            fields = ["BINANCE", "ETH/USDT", "2020-02-29", *prices, "0"]
            raw = (vision.HEADER + "\n" + ",".join(fields)).encode("ascii")
            bar = dict(zip(vision.HEADER.split(","), fields, strict=True), tradable="false")
            check_source(raw, [bar])

        check(["1", "1", "1", "1"])
        check(["2", "2", "0.000000000001", "0.000000000001"])
        for prices in (["0", "2", "0", "1"], ["3", "2", "1", "2"], ["1", "2", "2", "2"],
                       ["2", "2", "1", "3"], ["2", "2", "2", "1"],
                       ["1", "9999999999999999", "1", "9999999999999999.000000000001"]):
            with self.subTest(prices=prices), self.assertRaisesRegex(vision.DataError, "^SNAPSHOT_SOURCE$"):
                check(prices)

    def test_original_bom_crlf_and_equivalent_duplicate_day_are_accepted(self):
        def source(raw):
            first = raw.splitlines()[1]
            duplicate = first.rsplit(b",", 1)[0] + b",09.0"
            return b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n") + duplicate

        digest, _ = self.repin_source(source)
        pin = self.create()
        self.assertEqual(bundle.verify(self.target, pin)["status"], "BUNDLE_VERIFIED")
        restored = self.root.parent / "restored"
        self.assertEqual(recover_report.restore(self.target, digest, restored)["status"], "RESTORED")
        self.assertEqual(recover_report.verify_restored(restored, digest)["status"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
