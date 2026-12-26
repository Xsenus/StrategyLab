"""L05 declarations never supply authorization or trigger a download. Fake archives only."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import source_review as review  # noqa: E402
from test_history import dataset, response, vision  # noqa: E402


class SourceReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = cls.base / "synthetic fixture"
        cls.enterClassContext(patch.object(vision.http.client, "HTTPSConnection", side_effect=AssertionError("network")))
        # Generate both provider-shaped fixtures through the importer, with no HTTP client.
        with patch.object(vision, "Client") as fake:
            fake.return_value.get.side_effect = response
            cls.dev = dataset.sync(cls.root)
            cls.validation = dataset.sync(cls.root / "validation", validation=True)
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("client")))

    def setUp(self):
        self.path = self.base / "statement.json"

    def save(self, statement, *, raw=None):
        body = vision.encode(statement) if raw is None else raw
        self.path.write_bytes(body)
        return vision.sha(body)

    def invoke(self, args, expected):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(review.main(args), expected, err.getvalue())
        if expected == 2:
            self.assertEqual(out.getvalue(), "")
            return json.loads(err.getvalue())["error"]
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def filled(self, profile="development"):
        return dict(review.plan(profile), decision="PERSONAL_RESEARCH", storageAllowed=True,
                    reviewedUtc="2026-01-15T09:20:00Z", reviewer="PRIVATE-EXAMPLE", basis="FICTIONAL-TEST")

    def check(self, statement, profile="development", code=2, *, pin=None, dataset=None):
        digest = self.save(statement)
        args = ["check", "--profile", profile, "--statement", str(self.path), "--sha256", pin or digest]
        if dataset is not None:
            args += ["--root", str(self.root), "--dataset", dataset]
        return self.invoke(args, code)

    def test_boundaries_pending_and_refusal_precede_any_archive_access(self):
        for profile, count, days, last in (("development", 58, 861, "2020-12-31"),
                                            ("validation", 130, 1956, "2023-12-31")):
            draft = self.invoke(["plan", "--profile", profile], 0)
            scope = draft["scope"]
            self.assertEqual((scope["archives"], scope["rowsPerPair"], scope["lastRetained"]), (count, days, last))
            self.assertEqual(scope["pairs"], ["BTC/USDT", "ETH/USDT"])
            self.assertEqual((scope["archiveFirst"], scope["firstRetained"]), ("2018-08-01", "2018-08-24"))
            declined = dict(self.filled(profile), decision="DECLINED", storageAllowed=False)
            with patch.object(dataset, "_check_release", side_effect=AssertionError("archive access")):
                for item in (draft, declined):
                    result = self.check(item, profile, 1, dataset="a" * 64)
                    self.assertEqual(result["status"], item["decision"])
                    self.assertFalse(result["accepted"] or result["storageDeclared"])

    def test_pinned_owner_fields_are_private_and_do_not_certify_rights(self):
        item = self.filled()
        summary = self.check(item, code=0)
        self.assertEqual(summary["status"], "OWNER_STATEMENT")
        self.assertFalse(summary["ownerIdentityVerified"] or summary["rightsVerified"]
                         or summary["accepted"] or summary["disclosureAuthorized"])
        self.assertNotIn(item["reviewer"], str(summary))
        self.assertNotIn(item["basis"], str(summary))
        self.assertEqual(self.check(item, pin="0" * 64), "DIGEST_MISMATCH")
        self.assertEqual(self.check(item, "validation"), "SOURCE_SCOPE")

    def test_refuse_malformed_claims_dates_and_expanded_scope(self):
        item = self.filled()
        for field, value in (("reviewer", " "), ("basis", None), ("decision", "PENDING"),
                             ("storageAllowed", 1), ("extra", False), ("reviewedUtc", "2000-01-01"),
                             ("reviewedUtc", "2099-01-01T00:00:00Z")):
            with self.subTest(field=field):
                self.assertIn(self.check(dict(item, **{field: value})), ("SOURCE_TIME", "SOURCE_STATEMENT"))
        for field, value in (("archives", 58.0), ("lastRetained", "2024-01-01"), ("calendar", "1d NSK"),
                             ("market", "futures"), ("pairs", ["ETH/USDT"]), ("terms", "unknown")):
            with self.subTest(field=field):
                self.assertEqual(self.check(dict(item, scope=dict(item["scope"], **{field: value}))), "SOURCE_SCOPE")
        pin = self.save(None, raw=b'{"storageAllowed":false,"storageAllowed":true}')
        with self.assertRaises((vision.DataError, ValueError)):
            review.read_statement(self.path, pin, "development")

    def test_verify_both_pinned_profiles_with_invented_archives(self):
        for profile, version, count in (("development", self.dev, 58), ("validation", self.validation, 130)):
            with self.subTest(profile=profile):
                result = self.check(self.filled(profile), profile, 0, dataset=version)
                self.assertEqual(result["status"], "COVERAGE_MATCH")
                self.assertEqual(result["coverage"]["archivesVerified"], count)
                self.assertFalse(result["rightsVerified"] or result["accepted"])
                self.assertEqual(result["dataset"], version)
        self.assertEqual(self.check(self.filled(), dataset="0" * 64), "SOURCE_INPUT")

    def test_pair_cannot_override_the_scope_of_a_pinned_version(self):
        folder = self.root / "versions" / self.dev
        release = json.loads((folder / "manifest.json").read_bytes())
        release["series"]["ETH/USDT"]["demo"] = True
        body = vision.encode(release)
        pin = vision.sha(body)
        dataset.publish(folder.parent / pin, {"manifest.json": body,
                                             "quality.json": (folder / "quality.json").read_bytes()})
        self.assertEqual(self.check(self.filled(), dataset=pin), "M1_SCOPE")

    def test_markers_and_missing_archives_block_a_matching_declaration(self):
        marker = self.root / dataset.DEMO_MARKER
        marker.touch()
        try:
            self.assertEqual(self.check(self.filled(), dataset=self.dev), "SOURCE_DEMO")
            self.assertEqual(self.check(self.filled("validation"), "validation", dataset=self.validation), "SOURCE_DEMO")
        finally:
            marker.unlink()
        archive = next((self.root / "archives").glob("*/*.zip"))
        orig = archive.read_bytes()
        archive.write_bytes(orig + b"extra")
        try:
            self.assertEqual(self.check(self.filled(), dataset=self.dev), "EXPLAIN_ARCHIVE_DIGEST")
        finally:
            archive.write_bytes(orig)
