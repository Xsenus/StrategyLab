"""Offline round trip of a real ASP.NET validation registration and synthetic LEAN reports."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import test_study_api as api
from test_history import dataset, fake_zip, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import registry_bundle as bundle  # noqa: E402
from compare_lean import compare  # noqa: E402
from lean_replay import replay  # noqa: E402
from review_packet import prepare  # noqa: E402
from search import FIXED, PLAN_SHA, search  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402


def periodic(path):
    # An artificial 18-day cycle for a non-empty review packet.
    prices = (200, 202, 204, 206, 207, 207, 206, 204, 202,
              200, 198, 196, 194, 193, 193, 194, 196, 198)

    def bars(rows):
        for row in rows:
            fields = row.split(",")
            price = prices[(int(fields[0]) // 86_400_000) % len(prices)]
            fields[1:5] = map(str, (price, price + 1, price - 1, price))
            yield ",".join(fields)

    name = path.removesuffix(".CHECKSUM").rsplit("/", 1)[1]
    raw = fake_zip(name, transform=bars)
    return f"{sha(raw)}  {name}\n".encode() if path.endswith(".CHECKSUM") else raw


class FrozenBundle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name)
        cls.seed = home / "synthetic"
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(cls.seed / "validation", validation=True)
        (cls.seed / bundle.DEMO).write_bytes(b"private demo note")
        digest = search(cls.seed, FIXED, version)
        lean = replay(cls.seed, version, validation=True)
        comparison = compare(cls.seed, lean)
        prepared = prepare(cls.seed, digest, comparison["digest"])
        build = home / "probe"
        build.mkdir()
        cls.dll = api.build_probe(build)
        cls.answer = json.loads(api.run_probe(cls.dll, home, "accept"))
        cls.pin = cls.answer["sha256"]
        cls.entry = cls.answer["freeze"]
        assert cls.entry["packet"] == prepared["packet"] and cls.entry["status"] == "NO_CANDIDATE"
        cls.proof = Path("studies/freezes") / (PLAN_SHA + ".json")
        cls.study = Path("studies") / (cls.entry["studyId"] + ".json")
        cls.packet = Path("reports/review") / PLAN_SHA / "packet.json"
        cls.comparison = Path("reports/comparison") / comparison["digest"] / "comparison.json"
        cls.lean = Path("reports/lean") / lean
        summary = json.loads((cls.seed / "search" / digest / "summary.json").read_bytes())
        key = summary["fingerprint"]
        time = "2026-03-01T04:30:59+00:00"
        cls.job = dict(id=cls.entry["runId"], spec=FIXED, dataset=version, state="completed",
                       created_at=time, updated_at=time, attempts=1, progress=100, lease=None,
                       error=None, fingerprint=key)
        cls.result = dict(fingerprint=key, digest=digest, variants=36, created_at=time)

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.root = self.base / "source"
        shutil.copytree(self.seed, self.root)
        self.archive = self.base / "complete.registry.local.json"
        self.data = encode(dict(schema=1, jobs=[self.job], results=[self.result]))
        self.archive.write_bytes(self.data)
        self.target = self.base / "synthetic"

    def create(self, pin):
        return bundle.create(self.root, self.archive, sha(self.data), self.target, freeze_digest=pin)

    def refused(self, code, pin=None):
        with self.assertRaisesRegex(DataError, code):
            self.create(pin or self.pin)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.base.glob(".pending-bundle-*")))

    def rewrite(self, **changes):
        raw = json.dumps(dict(self.entry, **changes), separators=(",", ":")).encode()
        (self.root / self.proof).write_bytes(raw)
        return sha(raw)

    def test_v1_launch_receipt_restores_original_panel_bytes_after_source_is_gone(self):
        source = self.root / "synthetic"
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(source)
        spec = dict(mode="explore", symbol="ALL", family="all", min=7, max=12, step=3)
        definition = dict(passport=spec, dataset=version, budget=8)
        launched = json.loads(api.run_probe(self.dll, self.root, "launch-study", json.dumps(definition)))
        study = launched["studyId"]
        path = Path("studies") / (study + ".json")
        expected = (source / path).read_bytes()
        digest = search(source, spec, version)
        key = json.loads((source / "search" / digest / "summary.json").read_bytes())["fingerprint"]
        job = dict(self.job, id=launched["id"], fingerprint=key, spec=spec, dataset=version)
        result = dict(self.result, fingerprint=key, digest=digest, variants=8)
        data = encode(dict(schema=1, jobs=[job], results=[result]))
        self.archive.write_bytes(data)
        copy = self.base / "copy"
        pin = bundle.create(source, self.archive, sha(data), copy)["manifestSha256"]
        self.assertFalse((copy / "studies").exists())
        self.root.rename(self.base / "disconnected")
        self.archive.unlink()
        receipt = bundle.recover_study(copy, pin, study, launched["id"], self.target)
        self.assertEqual((receipt["budget"], receipt["resultDigest"]), (8, digest))
        self.assertEqual((self.target / path).read_bytes(), expected)
        actual = json.loads(api.run_probe(self.dll, self.base, "read-study", study))
        self.assertEqual(actual["study"], definition)

    def test_plain_study_reopens_in_empty_panel_without_starting_or_freezing(self):
        expected = (self.root / self.study).read_bytes()
        pin = self.create(self.pin)["manifestSha256"]
        target = self.base / "read" / "synthetic"
        target.parent.mkdir()
        args = (self.target, pin, self.entry["studyId"], self.job["id"], target)
        with self.assertRaisesRegex(DataError, "BUNDLE_INDEX"):
            bundle.recover_study(*args)
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            bundle.recover_study(*args, freeze_digest="0" * 64)
        self.assertFalse(target.exists())
        receipt = bundle.recover_study(*args, freeze_digest=self.pin)
        self.assertEqual((receipt["budget"], receipt["resultDigest"]), (36, self.result["digest"]))
        self.assertNotIn("freeze", receipt)
        self.target.rename(self.base / "disconnected")
        self.root.rename(self.base / "old")
        self.assertEqual((target / self.study).read_bytes(), expected)
        self.assertFalse((target / self.proof).exists())
        response = json.loads(api.run_probe(self.dll, target.parent, "read-study", receipt["studyId"]))
        self.assertEqual(response["id"], receipt["studyId"])
        self.assertEqual(response["study"], json.loads(expected))

    def test_move_and_read_identical_decision_through_panel_without_source(self):
        def command(*args):
            result = subprocess.run([sys.executable, "-I", "-B", bundle.__file__, *args,
                                     "--freeze-sha256", self.pin], capture_output=True, timeout=90)
            self.assertEqual((result.returncode, result.stderr), (0, b""))
            return json.loads(result.stdout)

        old = self.create(None)
        legacy = self.target.rename(self.base / "registry-only")
        self.assertNotIn("freeze", old)
        self.assertFalse((legacy / "studies").exists())
        self.assertEqual(json.loads((legacy / bundle.INDEX).read_bytes())["schema"], "registry-bundle-v1")
        receipt = command("create", "--root", self.root, "--file", self.archive,
                          "--sha256", sha(self.data), "--destination", self.target)
        self.assertEqual(receipt["files"], old["files"] + 7)
        self.assertEqual(receipt["freeze"], dict(sha256=self.pin, studyId=self.entry["studyId"],
                         runId=self.job["id"], status="NO_CANDIDATE", candidate=None,
                         disclosureAuthorized=False, bars=39420))
        self.assertEqual(list((self.target / "studies").glob("*.json")), [self.target / self.study])
        shutil.rmtree(self.root)
        self.archive.unlink()
        moved = self.base / "offline"
        moved.mkdir()
        dest = self.target.rename(moved / "synthetic")
        digest = receipt["manifestSha256"]
        with self.assertRaisesRegex(DataError, "BUNDLE_INDEX"):
            bundle.verify(dest, digest)
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            bundle.verify(dest, digest, freeze_digest="0" * 64)
        self.assertEqual(command("verify", "--root", dest, "--sha256", digest),
                         dict(receipt, status="BUNDLE_VERIFIED"))
        actual = api.run_probe(self.dll, moved, "read-bundle", self.entry["studyId"], self.job["id"])
        self.assertEqual(json.loads(actual), self.answer)
        for name in (self.study, self.proof, self.packet, self.comparison, self.lean / "manifest.json",
                     self.lean / "BTC.json", self.lean / "ETH.json"):
            with self.subTest(name=name):
                path = dest / name
                raw = path.read_bytes()
                path.write_bytes(raw + b" ")
                with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH|BUNDLE_STUDY"):
                    bundle.verify(dest, digest, freeze_digest=self.pin)
                path.write_bytes(raw)

    def test_two_completed_runs_sharing_a_result_restore_the_registered_one(self):
        other = dict(self.job, id=str(uuid.uuid4()))
        self.data = encode(dict(schema=1, jobs=[other, self.job], results=[self.result]))
        self.archive.write_bytes(self.data)
        receipt = self.create(self.pin)
        self.assertEqual(receipt["freeze"]["runId"], self.job["id"])
        actual = api.run_probe(self.dll, self.base, "read-bundle", self.entry["studyId"], self.job["id"])
        self.assertEqual(json.loads(actual), self.answer)

    def test_pending_candidate_round_trip_never_authorizes_disclosure(self):
        root = self.base / "wave" / "synthetic"
        with patch.object(vision.Client, "get", side_effect=periodic):
            version = dataset.sync(root / "validation", validation=True)
        (root / bundle.DEMO).write_bytes(b"synthetic")
        digest = search(root, FIXED, version)
        comparison = compare(root, replay(root, version, validation=True))
        prepared = prepare(root, digest, comparison["digest"])
        self.assertEqual(prepared["status"], "PENDING_REVIEW")
        answer = json.loads(api.run_probe(self.dll, root.parent, "accept"))
        entry, pin = answer["freeze"], answer["sha256"]
        self.assertIsNotNone(entry["candidate"])
        self.assertIs(entry["disclosureAuthorized"], False)
        key = json.loads((root / "search" / digest / "summary.json").read_bytes())["fingerprint"]
        job = dict(self.job, id=entry["runId"], dataset=version, fingerprint=key)
        result = dict(self.result, digest=digest, fingerprint=key)
        data = encode(dict(schema=1, jobs=[job], results=[result]))
        self.archive.write_bytes(data)
        receipt = bundle.create(root, self.archive, sha(data), self.target, freeze_digest=pin)
        shutil.rmtree(root)
        stored = bundle.verify(self.target, receipt["manifestSha256"], freeze_digest=pin)
        self.assertEqual(stored["freeze"]["candidate"], entry["candidate"])
        actual = api.run_probe(self.dll, self.base, "read-bundle", entry["studyId"], job["id"])
        self.assertEqual(json.loads(actual), answer)

    def test_no_substitute_run_even_when_the_same_result_is_available(self):
        self.refused("DIGEST_MISMATCH", "0" * 64)
        other = dict(self.job, id=str(uuid.uuid4()))
        cancelled = dict(self.job, state="cancelled", fingerprint=None, progress=0)
        for jobs in ([other], [other, cancelled]):
            self.data = encode(dict(schema=1, jobs=jobs, results=[self.result]))
            self.archive.write_bytes(self.data)
            self.refused("BUNDLE_FREEZE_RUN")

    def test_refuse_reissued_decision_or_changed_packet_before_publication(self):
        for changes, code in [
            (dict(disclosureAuthorized=True), "BUNDLE_FREEZE"),
            (dict(disclosureAuthorized=0), "BUNDLE_FREEZE"),
            (dict(protocol="a" * 64), "BUNDLE_FREEZE"),
            (dict(candidate="BTC-sma-20"), "BUNDLE_FREEZE"),
            (dict(status="PENDING_REVIEW"), "BUNDLE_FREEZE"),
            (dict(studyId="a" * 64), "BUNDLE_STUDY"),
            (dict(search="a" * 64), "BUNDLE_FREEZE_RUN"),
            (dict(dataset="a" * 64), "BUNDLE_FREEZE_RUN"),
        ]:
            with self.subTest(changes=changes):
                self.refused(code, self.rewrite(**changes))
        doc = json.loads((self.root / self.packet).read_bytes())
        raw = encode(dict(doc, disclosure_authorized=True))
        (self.root / self.packet).write_bytes(raw)
        self.refused("BUNDLE_PACKET", self.rewrite(packet=sha(raw)))

    def test_replay_rejects_rehashed_lean_rows_even_with_updated_pins(self):
        path = self.root / self.lean
        doc = json.loads((path / "BTC.json").read_bytes())
        doc["scenarios"][0]["rows"][0]["equity"] += 1
        data = encode(doc)
        (path / "BTC.json").write_bytes(data)
        manifest = json.loads((path / "manifest.json").read_bytes())
        manifest["files"]["BTC.json"] = sha(data)
        replay_id = sha(encode(manifest))
        (path / "manifest.json").write_bytes(encode(manifest))
        path.rename(path.with_name(replay_id))
        path = self.root / self.comparison
        check = encode(dict(json.loads(path.read_bytes()), replay=replay_id))
        path.write_bytes(check)
        path.parent.rename(path.parent.with_name(sha(check)))
        packet = encode(dict(json.loads((self.root / self.packet).read_bytes()),
                             lean=replay_id, comparison=sha(check)))
        (self.root / self.packet).write_bytes(packet)
        self.refused("BUNDLE_COMPARISON", self.rewrite(lean=replay_id, comparison=sha(check), packet=sha(packet)))

    def test_updated_pins_cannot_substitute_calendar_or_adjusted_probabilities(self):
        source = self.root / "search" / self.result["digest"]
        packet = json.loads((self.root / self.packet).read_bytes())
        for change, code in (("calendar", "BUNDLE_PACKET"), ("p", "REVIEW_BOOTSTRAP"),
                             ("samples", "REVIEW_BOOTSTRAP")):
            summary = json.loads((source / "summary.json").read_bytes())
            samples = (source / "bootstrap.json").read_bytes()
            if change == "calendar":
                summary["windows"][-1][2] = "2024-01-01"
            elif change == "p":
                # A valid multiple of 1/2000, on a neighbour, outside the primary block.
                neighbour = next(row for row in summary["rows"] if not row["core"])
                neighbour["p"]["7"] = .5 if neighbour["p"]["7"] != .5 else .75
            else:
                values = json.loads(samples)
                values["28"].pop()
                samples = encode(values)
                summary["bootstrap"] = sha(samples)
            body = encode(summary)
            digest = sha(body)
            folder = source.with_name(digest)
            shutil.copytree(source, folder)
            (folder / "summary.json").write_bytes(body)
            (folder / "bootstrap.json").write_bytes(samples)
            raw = encode(dict(packet, search=digest))
            (self.root / self.packet).write_bytes(raw)
            self.data = encode(dict(schema=1, jobs=[self.job], results=[dict(self.result, digest=digest)]))
            self.archive.write_bytes(self.data)
            with self.subTest(change=change):
                self.refused(code, self.rewrite(search=digest, packet=sha(raw)))
