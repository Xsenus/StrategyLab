"""Exercise the operator route with fictional ZIPs and statements and the real offline engines."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import research_evidence as evidence  # noqa: E402
from test_history import response, dataset, vision  # noqa: E402


class ResearchEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.rev = subprocess.check_output(["git", "-C", dataset.ROOT, "rev-parse", "HEAD"], text=True).strip()
        cls.root = cls.base / "Репетиция"
        transfer = cls.base / "Комплект"
        transfer.mkdir()
        for url in evidence.intake.paths(True):
            (transfer / url.split("/")[-1]).write_bytes(response(url))
        cls.inputs = {}
        for p in ("development", "validation"):
            raw = vision.encode(dict(evidence.source_review.plan(p), decision="PERSONAL_RESEARCH",
                                     storageAllowed=True, reviewer="TEST-PRIVATE", basis="INVENTED DATA",
                                     reviewedUtc="2025-01-02T09:00:00Z"))
            path = cls.base / (p + ".json")
            path.write_bytes(raw)
            cls.inputs[p] = path, vision.sha(raw)
        pin = evidence.intake.intake(transfer, cls.inputs)["inventorySha256"]
        cls.receipt = evidence.intake.intake(transfer, cls.inputs, cls.root, pin)["receiptSha256"]
        cls.dev = {"development": cls.inputs["development"]}
        # A dual transfer must allow a development-only replay with all later prices removed.
        missing = (cls.root / "validation").rename(cls.base / "removed")
        cls.first = evidence.inspect(cls.root, cls.receipt, cls.dev, cls.rev, prepare=True)
        missing.rename(cls.root / "validation")
        cls.report = cls.first["development"]["history"]["report"]
        cls.comparison = cls.first["development"]["lean"]["comparison"]
        cls.args = ["replay", "--root", str(cls.root), "--receipt-sha256", cls.receipt, "--commit", cls.rev,
                    "--development", str(cls.dev["development"][0]), cls.dev["development"][1],
                    "--report", cls.report, "--comparison", cls.comparison]

    def command(self, args, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(evidence.main(args), code, err.getvalue())
        self.assertFalse((out if code else err).getvalue())
        raw = (err if code else out).getvalue()
        self.assertNotIn("TEST-PRIVATE", raw)
        self.assertNotIn("INVENTED DATA", raw)
        result = json.loads(raw)
        return result["error"] if code else result

    def test_development_replay_reads_no_validation_and_publishes_nothing(self):
        with patch.object(dataset, "publish", side_effect=AssertionError("publication")), \
                patch.object(evidence, "check_packet", side_effect=AssertionError("validation")):
            result = self.command(self.args)
        self.assertEqual(result, self.first)
        self.assertEqual(result["status"], "DEVELOPMENT_REPRODUCED")
        self.assertEqual(result["development"]["lean"]["bars"], 23392)
        self.assertTrue(result["development"]["lean"]["engineRerun"])
        self.assertFalse(result["accepted"] or result["rightsVerified"] or result["originAuthenticated"]
                         or result["disclosureAuthorized"] or result["holdoutRead"])

    def test_options_and_changed_evidence_fail_before_calculation(self):
        args = self.args
        with patch.object(evidence.m1_review, "review", side_effect=AssertionError("calculation")):
            self.assertEqual(self.command(args + ["--packet", "0"*64], 2), "RESEARCH_OPTIONS")
            self.assertEqual(self.command(args[:-2], 2), "RESEARCH_OPTIONS")
            self.assertEqual(self.command(["prepare", *args[1:]], 2), "RESEARCH_OPTIONS")
            altered = ["0"*64 if v == self.receipt else v for v in args]
            self.assertEqual(self.command(altered, 2), "INTAKE_RECEIPT")
            changed = ["0"*64 if v == self.dev["development"][1] else v for v in args]
            self.assertEqual(self.command(changed, 2), "DIGEST_MISMATCH")

    def test_development_rejects_reissued_incomplete_receipt_and_changed_proof(self):
        file = self.root / evidence.intake.RECEIPT
        orig = file.read_bytes()
        partial = json.loads(orig)
        partial.pop("archives")
        raw = vision.encode(partial)
        with patch.object(evidence.m1_review, "review", side_effect=AssertionError("calculation")):
            try:
                file.write_bytes(raw)
                altered = [vision.sha(raw) if v == self.receipt else v for v in self.args]
                self.assertEqual(self.command(altered, 2), "INTAKE_RECEIPT")
            finally:
                file.write_bytes(orig)
            checksum = next((self.root / "archives").glob("*/*.CHECKSUM"))
            raw = checksum.read_bytes()
            try:
                checksum.write_bytes(raw + b" ")
                self.assertEqual(self.command(self.args, 2), "RESEARCH_SOURCE")
            finally:
                checksum.write_bytes(raw)

    def test_prepare_refuses_git_root_or_empty_packet_before_writing(self):
        args = ["prepare", *self.args[1:-4]]
        path, pin = self.inputs["validation"]
        with patch.object(evidence.history, "backtest", side_effect=AssertionError("publication")):
            self.assertEqual(self.command(args + ["--validation", str(path), pin, "--packet", ""], 2),
                             "RESEARCH_OPTIONS")
            for folder in (self.root, self.root / "reports", self.root / "reports" / "lean"):
                marker = folder / ".git"
                try:
                    marker.write_text("gitdir: fictional")
                    self.assertEqual(self.command(args, 2), "INTAKE_GIT")
                finally:
                    marker.unlink()

    def test_replacement_statement_cannot_authorize_reading_any_saved_price(self):
        file, _ = self.inputs["validation"]
        other = self.base / "replacement.json"
        raw = vision.encode(dict(json.loads(file.read_bytes()), basis="CHANGED"))
        other.write_bytes(raw)
        with patch.object(vision, "decode_page", side_effect=AssertionError("price opened")):
            args = [*self.args, "--validation", str(other), vision.sha(raw), "--packet", "0"*64]
            self.assertEqual(self.command(args, 2), "INTAKE_STATEMENT")

    def test_validation_requires_the_same_snapshot_and_reproduces_the_complete_packet(self):
        root = self.root
        version = dataset.latest(root / "validation")
        digest = evidence.search.search(root, evidence.search.FIXED, version)
        replay = evidence.lean_replay.replay(root, version, validation=True)
        compared = evidence.compare_lean.compare(root, replay)
        info = evidence.review_packet.prepare(root, digest, compared["digest"])
        packet = info["packet"]
        with self.assertRaisesRegex(vision.DataError, "^RESEARCH_DATASET$"):
            evidence.check_packet(root, dataset.latest(root), packet, self.rev)
        file, pin = self.inputs["validation"]
        args = [*self.args, "--validation", str(file), pin, "--packet", packet]
        link = self.base / "linked"
        os.link(root / "search" / digest / "bootstrap.json", link)
        try:
            with patch.object(evidence.explain_validation, "verify", side_effect=AssertionError("price opened")), \
                    self.assertRaisesRegex(vision.DataError, "RELEASE_CONFLICT"):
                evidence.check_packet(root, version, packet, self.rev)
        finally:
            link.unlink()
        before = sorted(root.rglob("*"))
        result = self.command(args)
        self.assertEqual(sorted(root.rglob("*")), before)
        self.assertEqual(result["status"], "SELECTION_REPRODUCED")
        self.assertEqual(result["validation"]["lean"]["bars"], 39420)
        audit = result["validation"]["audit"]
        self.assertEqual((audit["decision"], audit["selected"]), (info["status"], info["candidate"]))
        self.assertEqual((audit["scenarios"], sum(audit["samples"].values())), (108, 5997))
        self.assertFalse(result["accepted"] or result["independentReviewVerified"] or result["holdoutRead"])
        file = root / "reports" / "lean" / replay / "BTC.json"
        raw = file.read_bytes()
        try:
            file.write_bytes(raw + b" ")
            with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                evidence.m1_review.check_lean(root, version, compared["digest"], {}, validation=True, rerun=True)
        finally:
            file.write_bytes(raw)


if __name__ == "__main__":
    unittest.main()
