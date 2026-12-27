"""Exercise real receipt and rollback code with an in-memory Npgsql adapter."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/StrategyLab.Web"
sys.path.insert(0, str(ROOT / "checks"))
import registry_evidence as evidence  # noqa: E402
from search import search  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

DEV, TEST = evidence.DEV, evidence.TEST


class RegistryEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("RegistryAccess.cs", "RegistryEvidence.cs", "RegistryCopy.cs", "RegistryComparison.cs",
                     *evidence.SQL.values()):
            shutil.copyfile(WEB / name, work / name)
        shutil.copyfile(Path(__file__).with_name("registry_evidence_probe.cs"), work / "Probe.cs")
        (work / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <AssemblyName>StrategyLab.Web</AssemblyName>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <InformationalVersion>1.0.0+0000000000000000000000000000000000000001</InformationalVersion>
    <IncludeSourceRevisionInInformationalVersion>false</IncludeSourceRevisionInInformationalVersion>
    <RestoreSources>$(MSBuildProjectDirectory)</RestoreSources>
    <NuGetAudit>false</NuGetAudit>
  </PropertyGroup>
  <ItemGroup>
    <EmbeddedResource Include="*.sql" LogicalName="%(Filename)%(Extension)" />
  </ItemGroup>
</Project>""", encoding="ascii")
        subprocess.run(["dotnet", "build", "-c", "Release"], cwd=work, check=True, timeout=90,
                       stdout=subprocess.PIPE)
        cls.install = work / "Проверка оператора"
        helpers = cls.install / "checks"
        helpers.mkdir(parents=True)
        cls.helper = helpers / "registry_evidence.ps1"
        shutil.copyfile(evidence.WINDOWS_HELPER, cls.helper)
        binaries = cls.install / "apps/StrategyLab.Web/bin/Release/net10.0"
        shutil.copytree(work / "bin/Release/net10.0", binaries)
        cls.dll = binaries / "StrategyLab.Web.dll"
        cls.data = work / "synthetic"
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(cls.data)
        spec = dict(mode="explore", symbol="BTC", family="sma", min=20, max=20, step=1)
        digest = search(cls.data, spec, version)
        key = json.loads((cls.data / "search" / digest / "summary.json").read_bytes())["fingerprint"]
        when = "2026-12-20T15:00:00Z"
        job = dict(id="21312a52-e35d-4e2c-bcfb-0ae05ff9f69b", spec=spec, dataset=version, state="completed",
                   progress=100, attempts=1, created_at=when, updated_at=when, lease=None, error=None, fingerprint=key)
        result = dict(fingerprint=key, digest=digest, variants=1, created_at=when)
        cls.raw = encode(dict(schema=1, jobs=[job], results=[result]))
        cls.archive = work / "archive.registry.local.json"
        cls.archive.write_bytes(cls.raw)

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(evidence.backup, "DLL", self.dll))
        self.enterContext(patch.object(evidence, "WINDOWS_HELPER", self.helper))

    def capture(self, name, database, operation="check", scenario="local-test-secret"):
        output = self.base / name
        args = dict(root=self.data, archive=self.archive, digest=sha(self.raw)) if operation == "drill" else {}
        with patch.dict(os.environ, STRATEGYLAB_DATABASE=database, STRATEGYLAB_PASSWORD=scenario):
            response = evidence.observe(operation, output, **args)
        raw = (output / evidence.RECEIPT).read_bytes()
        self.assertEqual(response["sha256"], sha(raw))
        self.assertNotIn(scenario.encode(), raw)
        self.assertNotIn(str(self.base).encode(), raw)
        self.assertNotIn(b"21312a52", raw)
        return output, sha(raw)

    def test_drill_binds_both_roles_exact_input_and_rollback(self):
        first = self.capture("before", TEST, "before")
        dev = self.capture("dev", DEV)
        drill = self.capture("drill", TEST, "drill")
        with patch.object(evidence.subprocess, "run", side_effect=AssertionError):
            checked = evidence.review(*dev, *drill, before=first[0], before_digest=first[1],
                                      archive_digest=sha(self.raw))
        self.assertEqual(checked["comparison"], "ROWS_MATCH")
        self.assertEqual(checked["serverVersionNum"], 170008)
        self.assertEqual(checked["build"]["assemblySha256"], sha(self.dll.read_bytes()))
        self.assertEqual(checked["build"]["commit"], "0" * 39 + "1")
        self.assertEqual(checked["permanent"]["jobs"], 2)
        self.assertEqual(checked["restored"], dict(jobs=1, results=1, sha256=sha(self.raw)))
        self.assertEqual(checked["drill"], "ROLLED_BACK")
        self.assertFalse(checked["accepted"] or checked["migrationExecutionVerified"])
        for wrong in (None, sha(self.raw + b" ")):
            with self.assertRaisesRegex(DataError, "EVIDENCE_ARCHIVE"):
                evidence.review(*dev, *drill, archive_digest=wrong)
        self.assertEqual(self.archive.read_bytes(), self.raw)

    def test_offline_review_rejects_more_restored_results_than_jobs(self):
        dev = self.capture("dev", DEV)
        folder, _ = self.capture("drill", TEST, "drill")
        path = folder / evidence.RECEIPT
        item = json.loads(path.read_bytes())
        item["restored"]["results"] = 2
        path.write_bytes(encode(item))
        with self.assertRaisesRegex(DataError, "EVIDENCE_ARCHIVE"):
            evidence.review(*dev, folder, sha(path.read_bytes()), archive_digest=sha(self.raw))

    def test_after_drill_cli_compares_permanent_rows_and_preserves_legacy_output(self):
        prior = self.capture("before", TEST, "before")
        dev = self.capture("dev", DEV)
        drill = self.capture("drill", TEST, "drill")
        post = self.capture("after", TEST)
        check = json.loads((post[0] / evidence.RECEIPT).read_bytes())
        cmd = [sys.executable, "-I", "-B", evidence.__file__, "review",
               "--dev", dev[0], "--dev-sha256", dev[1], "--before", prior[0], "--before-sha256", prior[1],
               "--test", drill[0], "--test-sha256", drill[1], "--archive-sha256", sha(self.raw)]
        env = {k: v for k, v in os.environ.items() if not k.startswith("STRATEGYLAB_")}
        legacy = evidence.review(*dev, *drill, before=prior[0], before_digest=prior[1], archive_digest=sha(self.raw))
        self.assertFalse(any(k.startswith("after") for k in legacy))
        result = subprocess.run(cmd + ["--after", post[0], "--after-sha256", post[1]],
                                capture_output=True, env=env, timeout=20)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        expected = dict(legacy, afterComparison="ROWS_MATCH", afterSha256=post[1],
                        afterStartedUtc=check["startedUtc"], afterCheckedUtc=check["finishedUtc"])
        self.assertEqual(json.loads(result.stdout), expected)
        for extra, code in ((["--after", post[0]], "EVIDENCE_AFTER"),
                            (["--after-sha256", post[1]], "EVIDENCE_AFTER"),
                            (["--after", post[0], "--after-sha256", "0" * 64], "DIGEST_MISMATCH")):
            with self.subTest(extra=extra):
                result = subprocess.run(cmd + extra, capture_output=True, env=env, timeout=20)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertEqual(json.loads(result.stderr), {"error": code})

    def test_after_requires_a_check_of_test_after_a_drill_even_without_before(self):
        dev = self.capture("dev", DEV)
        drill = self.capture("drill", TEST, "drill")
        post = self.capture("after", TEST)
        with self.assertRaisesRegex(DataError, "EVIDENCE_AFTER"):
            evidence.review(*dev, *post, after=post[0], after_digest=post[1])
        for wrong in (dev, drill, self.capture("before", TEST, "before")):
            with self.subTest(folder=wrong[0]), self.assertRaisesRegex(DataError, "EVIDENCE_OPERATION"):
                evidence.review(*dev, *drill, archive_digest=sha(self.raw), after=wrong[0], after_digest=wrong[1])
        with self.assertRaisesRegex(DataError, "EVIDENCE_ARCHIVE"):
            evidence.review(*dev, *drill, after=post[0], after_digest=post[1])
        with patch.object(evidence.subprocess, "run", side_effect=AssertionError):
            body = evidence.review(*dev, *drill, archive_digest=sha(self.raw), after=post[0], after_digest=post[1])
        self.assertEqual((body["comparison"], body["afterComparison"]), ("NO_BASELINE", "ROWS_MATCH"))
        self.assertFalse(body["accepted"] or body["migrationExecutionVerified"])
        empty = self.capture("empty-drill", TEST, "drill", "empty")
        check = self.capture("empty-check", TEST, scenario="empty")
        body = evidence.review(*dev, *empty, archive_digest=sha(self.raw), after=check[0], after_digest=check[1])
        self.assertEqual((body["comparison"], body["afterComparison"]), ("NO_BASELINE", "INCOMPLETE_BASELINE"))

    def test_reissued_after_receipt_must_match_drill_environment_time_and_rows(self):
        dev = self.capture("dev", DEV)
        drill = self.capture("drill", TEST, "drill")
        end = json.loads((drill[0] / evidence.RECEIPT).read_bytes())["finishedUtc"]
        folder, _ = self.capture("after", TEST)
        path = folder / evidence.RECEIPT
        original = json.loads(path.read_bytes())
        original["startedUtc"] = end

        def review(item):
            raw = encode(item)
            path.write_bytes(raw)
            return evidence.review(*dev, *drill, archive_digest=sha(self.raw), after=folder, after_digest=sha(raw))

        self.assertEqual(review(original)["afterComparison"], "ROWS_MATCH")
        for section, key, value, code in (
            ("permanent", "jobs", 3, "EVIDENCE_ROWS_CHANGED"),
            ("permanent", "results", 1, "EVIDENCE_ROWS_CHANGED"),
            ("permanent", "sha256", "0" * 64, "EVIDENCE_ROWS_CHANGED"),
            ("oids", "devLogin", 999, "EVIDENCE_INSTANCE"),
            ("build", "structureSha256", "0" * 64, "EVIDENCE_BUILD"),
            (None, "serverVersionNum", 170009, "EVIDENCE_INSTANCE"),
            (None, "startedUtc", "2020-03-01T00:00:00.000000Z", "EVIDENCE_CLOCK"),
        ):
            changed = deepcopy(original)
            (changed[section] if section else changed)[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(DataError, code):
                review(changed)

    def test_current_check_needs_no_previous_migration_or_credentials_for_review(self):
        prior = self.capture("before", TEST, "before", "empty")
        dev = self.capture("dev", DEV)
        test = self.capture("test", TEST, scenario="empty")
        cmd = [sys.executable, "-I", "-B", evidence.__file__, "review", "--dev", dev[0],
               "--dev-sha256", dev[1], "--test", test[0], "--test-sha256", test[1]]
        env = {k: v for k, v in os.environ.items() if not k.startswith("STRATEGYLAB_")}
        result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        body = json.loads(result.stdout)
        self.assertEqual((body["comparison"], body["drill"]), ("NO_BASELINE", "NOT_RUN"))
        self.assertEqual(evidence.review(*dev, *test, before=prior[0], before_digest=prior[1])["comparison"],
                         "INCOMPLETE_BASELINE")
        with self.assertRaisesRegex(DataError, "EVIDENCE_OPERATION"):
            evidence.review(*dev, *prior)
        with self.assertRaisesRegex(DataError, "EVIDENCE_OPERATION"):
            evidence.review(*dev, *dev)
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            evidence.review(*dev, test[0], "0" * 64)

    def test_reissued_receipt_cannot_mask_mismatched_build_rows_or_database(self):
        prior = self.capture("before", TEST, "before")
        dev = self.capture("dev", DEV)
        test = self.capture("test", TEST)
        path = test[0] / evidence.RECEIPT
        original = json.loads(path.read_bytes())
        for section, key, value, code in (
            ("permanent", "jobs", 3, "EVIDENCE_ROWS_CHANGED"),
            ("permanent", "sha256", "0" * 64, "EVIDENCE_ROWS_CHANGED"),
            ("permanent", "jobs", True, "EVIDENCE_FORMAT"),
            ("oids", "test", 999, "EVIDENCE_INSTANCE"),
            ("build", "assemblySha256", "0" * 64, "EVIDENCE_BUILD"),
            (None, "finishedUtc", "2020-03-01T00:00:00.000000Z", "EVIDENCE_CLOCK"),
            (None, "startedUtc", "2020-03-01T00:00:00.000000Z", "EVIDENCE_CLOCK"),
            (None, "password", "unexpected", "EVIDENCE_FORMAT"),
            (None, "serverVersionNum", 180000, "EVIDENCE_FORMAT"),
        ):
            changed = deepcopy(original)
            (changed[section] if section else changed)[key] = value
            path.write_bytes(encode(changed))
            with self.subTest(key=key, value=value), self.assertRaisesRegex(DataError, code):
                evidence.review(*dev, test[0], sha(path.read_bytes()), before=prior[0], before_digest=prior[1])

    def test_diagnostics_never_publish_on_access_copy_or_rollback_error(self):
        for scenario, code in (("bad-permissions", "REGISTRY_ISOLATION"), ("bad-schema", "REGISTRY_COLUMNS"),
                               ("policy-changed", "EVIDENCE_PROBE"), ("bad-copy", "EVIDENCE_PROBE"),
                               ("bad-rollback", "EVIDENCE_PROBE")):
            with self.subTest(scenario=scenario), self.assertRaisesRegex(DataError, code):
                self.capture(scenario, TEST, "drill", scenario)
            self.assertFalse((self.base / scenario).exists())

    def test_wrong_login_or_unverified_input_stops_before_connection(self):
        output = self.base / "receipt"
        with patch.object(evidence.subprocess, "run", side_effect=AssertionError):
            for op in ("before", "drill"):
                with self.assertRaisesRegex(DataError, "EVIDENCE_CONFIGURATION"):
                    self.capture(op, DEV, op)
            with patch.dict(os.environ, STRATEGYLAB_DATABASE=TEST, STRATEGYLAB_PASSWORD="local-test-secret"):
                with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                    evidence.observe("drill", output, root=self.data, archive=self.archive, digest="0" * 64)
                raw = encode(dict(json.loads(self.raw), results=[]))
                file = self.base / "empty.registry.local.json"
                file.write_bytes(raw)
                with self.assertRaisesRegex(DataError, "REGISTRY_SCHEMA"):
                    evidence.observe("drill", output, root=self.data, archive=file, digest=sha(raw))
                with self.assertRaisesRegex(DataError, "EVIDENCE_DESTINATION"):
                    evidence.observe("drill", self.data / "new", root=self.data, archive=self.archive,
                                     digest=sha(self.raw))
        self.assertFalse(output.exists())

    def test_release_host_refuses_missing_credentials_before_connection(self):
        dll = WEB / "bin/Release/net10.0/StrategyLab.Web.dll"
        for database, args in (("", ["check"]), (DEV, ["drill"]), (DEV, ["before"]),
                               (TEST, []), (TEST, ["drill", "check"])):
            with self.subTest(database=database, args=args):
                env = dict(os.environ, STRATEGYLAB_DATABASE=database, STRATEGYLAB_PASSWORD="")
                result = subprocess.run(["dotnet", dll, "--registry-evidence", *args],
                                        capture_output=True, env=env, input=b"", timeout=10)
                self.assertEqual((result.returncode, result.stdout, result.stderr.strip()),
                                 (2, b"", b"REGISTRY_EVIDENCE_CONFIGURATION"))

    def test_capture_rejects_wrong_archives_and_unrelated_binary_even_on_success(self):
        folder, _ = self.capture("test", TEST, "drill")
        original = json.loads((folder / evidence.RECEIPT).read_bytes())
        for field, key, value, code in (
            ("restored", "sha256", "1" * 64, "EVIDENCE_ARCHIVE"),
            ("restored", "results", 2, "EVIDENCE_ARCHIVE"),
            ("restored", "jobs", 2, "EVIDENCE_ARCHIVE"),
            ("build", "migrationSha256", "1" * 64, "EVIDENCE_BUILD"),
            ("build", "structureSha256", "1" * 64, "EVIDENCE_BUILD"),
        ):
            item = deepcopy(original)
            item[field][key] = value
            answer = subprocess.CompletedProcess([], 0, encode(item), b"")
            with self.subTest(key=key), patch.object(subprocess, "run", return_value=answer), \
                    self.assertRaisesRegex(DataError, code):
                self.capture("wrong", TEST, "drill")
            self.assertFalse((self.base / "wrong").exists())

    def test_capture_limits_child_environment_and_redacts_driver_errors(self):
        output = self.base / "new"
        failure = subprocess.CompletedProcess([], 3, b"private data", b"private error")
        with patch.dict(os.environ, STRATEGYLAB_DATABASE=DEV, STRATEGYLAB_PASSWORD="local-test-secret",
                        OTHER_SECRET="hidden"), patch.object(subprocess, "run", return_value=failure) as child:
            with self.assertRaisesRegex(DataError, "^EVIDENCE_PROBE$"):
                evidence.observe("check", output)
        self.assertNotIn("OTHER_SECRET", child.call_args.kwargs["env"])
        self.assertNotIn("STRATEGYLAB_PASSWORD", child.call_args.kwargs["env"])
        self.assertNotIn("local-test-secret", str(child.call_args.args))
        self.assertEqual(child.call_args.kwargs["input"], b"")
        self.assertFalse(output.exists())

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required for the DPAPI helper")
    def test_dpapi_selects_one_login_and_passes_exact_archive_bytes(self):
        output = self.base / "proof"
        with patch.dict(os.environ, STRATEGYLAB_DATABASE=DEV, STRATEGYLAB_PASSWORD="bad-copy"):
            with self.assertRaisesRegex(DataError, "REGISTRY_DPAPI"):
                evidence.observe("check", output, windows_dpapi="test")
            self.assertFalse(output.exists())
            if sys.platform == "win32":
                # Only a disposable test credential, in the mock host's private directory.
                subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command",
                                "ConvertTo-SecureString 'test-scenario' -AsPlainText -Force | "
                                "ConvertFrom-SecureString | Set-Content -LiteralPath strategylab_test.dpapi"],
                               cwd=self.install, check=True, capture_output=True, timeout=30)
                receipt = evidence.observe("drill", output, root=self.data, archive=self.archive,
                                           digest=sha(self.raw), windows_dpapi="test")
                self.assertEqual(receipt["status"], "ROLLED_BACK")
                self.assertEqual(json.loads((output / evidence.RECEIPT).read_bytes())["restored"]["sha256"],
                                 sha(self.raw))
                with self.assertRaisesRegex(DataError, "REGISTRY_DPAPI"):
                    evidence.observe("check", self.base / "other", windows_dpapi="dev")
            self.assertEqual(os.environ["STRATEGYLAB_PASSWORD"], "bad-copy")
            self.assertEqual(os.environ["STRATEGYLAB_DATABASE"], DEV)
