"""Private intake on generated ZIPs and fictional declarations. No external service."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import zipfile
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import source_intake as intake  # noqa: E402
from test_history import dataset, response, vision  # noqa: E402


class TestIntake(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.client = self.enterContext(patch.object(vision, "Client", side_effect=AssertionError("client")))
        self.enterContext(patch.object(vision.http.client, "HTTPSConnection", side_effect=AssertionError("HTTPS")))
        self.folder = self.base / "Архивы"
        self.folder.mkdir()
        self.dest = self.base / "Закрытая копия"
        self.dev = self.statement("development")
        self.both = self.dev + self.statement("validation")
        self.source = ["--archives", str(self.folder)]
        self.target = ["--root", str(self.dest)]

    def statement(self, profile, pending=False):
        template = intake.review.plan(profile)
        if not pending:
            template.update(decision="PERSONAL_RESEARCH", storageAllowed=True, basis="TEST-FICTION",
                            reviewer="PRIVATE-TESTER", reviewedUtc="2025-09-01T02:00:00Z")
        path = self.base / (profile + ".json")
        raw = vision.encode(template)
        path.write_bytes(raw)
        return ["--" + profile, str(path), vision.sha(raw)]

    def generate(self, validation=False):
        for path in intake.paths(validation):
            (self.folder / path.split("/")[-1]).write_bytes(response(path))

    def run_cli(self, *args, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(intake.main(args), code, err.getvalue() + out.getvalue()[:80])
        self.assertFalse((out if code else err).getvalue())
        value = (err if code else out).getvalue()
        for private in ("TEST-FICTION", "PRIVATE-TESTER", self.base.name):
            self.assertNotIn(private, value)
        return json.loads(value)["error"] if code else json.loads(value)

    def pin(self, args):
        return self.run_cli("inventory", *args, *self.source)["inventorySha256"]

    def load(self, args, pin, code=0):
        return self.run_cli("import", *args, *self.source, *self.target, "--inventory-sha256", pin, code=code)

    def test_no_archive_access_without_both_requested_decisions(self):
        with patch.object(intake, "read_transfer", side_effect=AssertionError("opened archives")):
            self.assertEqual(self.run_cli("inventory", *self.dev, "--validation", self.dev[1], self.dev[2],
                                          *self.source, code=2), "SOURCE_SCOPE")
            pending = self.dev + self.statement("validation", pending=True)
            self.assertEqual(self.run_cli("inventory", *pending, *self.source, code=1), "INTAKE_PENDING")
            self.assertEqual(self.run_cli("inventory", *self.dev[:2], "b"*64, *self.source, code=2),
                             "DIGEST_MISMATCH")
            self.assertEqual(self.run_cli("verify", *self.dev, *self.source, code=2), "INTAKE_OPTIONS")

    def test_fetch_one_copy_per_month_and_proof_then_no_client_for_inventory(self):
        self.folder.rmdir()
        self.client.side_effect = None
        self.client.return_value.get.side_effect = response
        with patch.dict(os.environ, {"https_proxy": "http://proxy.invalid:8118"}):
            result = self.run_cli("fetch", *self.both, *self.source)
        self.assertEqual(self.client.call_args.kwargs["proxy"], ("proxy.invalid", 8118))
        self.assertIs(self.client.call_args.kwargs["validation"], True)
        self.client.return_value.http.close.assert_called_once()
        requests = [call.args[0] for call in self.client.return_value.get.call_args_list]
        self.assertEqual(len(requests), 260)
        self.assertEqual(set(requests), set(intake.paths(True)))
        self.client.side_effect = AssertionError("online")
        self.assertEqual(result["inventorySha256"], self.pin(self.both))
        self.assertEqual(self.run_cli("fetch", *self.both, *self.source, code=2), "INTAKE_CONFLICT")

    def test_forbidden_proxy_credentials_and_throttling_publish_nothing(self):
        self.folder.rmdir()
        with patch.dict(os.environ, {"https_proxy": "http://PRIVATE-TESTER@proxy.invalid"}):
            self.assertEqual(self.run_cli("fetch", *self.dev, *self.source, code=2), "INTAKE_PROXY")
        self.client.assert_not_called()
        self.client.side_effect = None
        self.client.return_value.get.side_effect = vision.DataError("HTTP_429")
        with patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            self.assertEqual(self.run_cli("fetch", *self.dev, *self.source, code=2), "HTTP_429")
        self.client.return_value.get.assert_called_once()
        self.client.return_value.http.close.assert_called_once()
        self.assertFalse(self.folder.exists() or list(self.base.glob(".fetch-*")))

    def test_development_only_uses_private_new_directory_and_no_online_cache(self):
        self.generate()
        pin = self.pin(self.dev)
        record = self.load(self.dev, pin)
        self.assertEqual((record["archives"], record["sharedArchives"]), (58, 0))
        self.assertEqual(set(record["profiles"]), {"development"})
        self.assertEqual(dataset.latest(self.dest), record["profiles"]["development"]["dataset"])
        self.assertFalse((self.dest / "validation").exists() or (self.dest / "cache").exists())
        self.assertEqual(self.load(self.dev, pin, code=2), "INTAKE_CONFLICT")
        if os.name == "posix":
            self.assertFalse(self.dest.stat().st_mode & 0o077)
        self.assertEqual(self.run_cli("verify", *self.both, *self.target, "--receipt-sha256",
                                      record["receiptSha256"], code=2), "INTAKE_PROFILES")

    def test_dual_receipt_rechecks_archives_after_move_and_ignores_latest(self):
        self.generate(True)
        pin = self.pin(self.both)
        record = self.load(self.both, pin)
        self.assertEqual((record["archives"], record["sharedArchives"]), (130, 58))
        self.assertFalse(record["accepted"] or record["originAuthenticated"] or record["disclosureAuthorized"])
        self.assertEqual(record["inventorySha256"], pin)
        for profile, days in (("development", 861), ("validation", 1956)):
            proof = record["profiles"][profile]
            self.assertEqual(proof["status"], "COVERAGE_MATCH")
            self.assertEqual([p["rows"] for p in proof["coverage"]["pairs"].values()], [days, days])
        moved = self.dest.rename(self.base / "Перенос")
        (moved / "latest").unlink()
        (moved / "validation" / "latest").unlink()
        verify = ["verify", *self.both, "--root", str(moved), "--receipt-sha256"]
        self.assertEqual(self.run_cli(*verify, "0"*64, code=2), "INTAKE_RECEIPT")
        verify.append(record["receiptSha256"])
        self.assertEqual(self.run_cli(*verify), dict(record, status="INTAKE_VERIFIED"))
        proof = next((moved / "validation" / "archives").glob("*/*-2019-03.zip.CHECKSUM"))
        proof.write_bytes(proof.read_bytes() + b" ")
        self.assertEqual(self.run_cli(*verify, code=2), "INTAKE_OVERLAP")

    def test_closed_month_extra_missing_oversize_or_link_refused_before_read(self):
        self.generate()
        file = next(self.folder.glob("*.zip"))
        with patch.object(intake, "read_file", side_effect=AssertionError("opened archive")):
            extra = self.folder / "BTCUSDT-1d-2024-01.zip"
            extra.touch()
            self.assertEqual(self.run_cli("inventory", *self.dev, *self.source, code=2), "RELEASE_CONFLICT")
            extra.unlink()
            file.unlink()
            self.assertEqual(self.run_cli("inventory", *self.dev, *self.source, code=2), "RELEASE_CONFLICT")
            file.write_bytes(b"x"*(vision.LIMIT+1))
            self.assertEqual(self.run_cli("inventory", *self.dev, *self.source, code=2), "INTAKE_SIZE")
            os.link(file, self.base / "duplicate")
            self.assertEqual(self.run_cli("inventory", *self.dev, *self.source, code=2), "RELEASE_CONFLICT")

    def test_replaced_transfer_and_damaged_final_month_do_not_publish_either_profile(self):
        self.generate(True)
        pin = self.pin(self.both)
        file = self.folder / "ETHUSDT-1d-2023-12.zip"
        file.write_bytes(file.read_bytes() + b"!")
        self.assertEqual(self.load(self.both, pin, code=2), "INTAKE_CHANGED")
        self.assertEqual(self.load(self.both, self.pin(self.both), code=2), "CHECKSUM_MISMATCH")
        self.assertFalse(self.dest.exists() or list(self.base.glob(".intake-*")))
        self.assertTrue(file.read_bytes().endswith(b"!"))

    def test_swapped_file_rejected_before_reading_and_unsupported_compression_fails_closed(self):
        file = self.folder / "BTCUSDT-1d-2019-01.zip"
        file.write_bytes(b"one")
        other = self.base / "replacement"
        other.write_bytes(b"two")
        original = os.open

        def replace_before_open(name, flags, *args, **kwargs):
            other.replace(file)
            return original(name, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=replace_before_open), \
                self.assertRaisesRegex(vision.DataError, "INTAKE_SIZE"):
            intake.read_file(file)
        with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_LZMA) as z:
            z.writestr(file.with_suffix(".csv").name, b"wrong data")
        with self.assertRaisesRegex(vision.DataError, "ZIP_COMPRESSION"):
            vision.decode_page(file.read_bytes(), file.name, vision.SCORE)

    def test_git_output_and_same_day_online_fallback_are_forbidden(self):
        self.generate()
        pin = self.pin(self.dev)
        (self.base / ".git").mkdir()
        (self.base / ".git" / "HEAD").touch()
        self.assertEqual(self.load(self.dev, pin, code=2), "INTAKE_GIT")
        with self.assertRaisesRegex(vision.DataError, "OFFLINE_REFRESH"):
            dataset.sync(self.dest, refresh=True, local_archives={})
        with self.assertRaisesRegex(vision.DataError, "DEMO_SCOPE"):
            dataset.sync(self.dest, demo_inputs={}, local_archives={})
        (self.dest / "cache").mkdir(parents=True)
        with self.assertRaisesRegex(vision.DataError, "OFFLINE_CONFLICT"):
            dataset.sync(self.dest, local_archives={})


if __name__ == "__main__":
    unittest.main()
