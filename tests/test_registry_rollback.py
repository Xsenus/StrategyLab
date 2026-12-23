"""Run the real queue worker against an in-memory transaction, without PostgreSQL."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/StrategyLab.Web"

# A tiny successful calculation. The runner still checks both artifact hashes and the spec.
WORKER = """
from hashlib import sha256
import json
from pathlib import Path
import sys

request = json.load(sys.stdin)
detail = b"{}"
summary = json.dumps(dict(
    spec=request["spec"], dataset=request["dataset"], fingerprint="a" * 64,
    rows=[dict(id="ETH-momentum-10", hash=sha256(detail).hexdigest())],
)).encode()
digest = sha256(summary).hexdigest()
dest = Path(sys.argv[-1]) / "search" / digest
dest.mkdir(parents=True, exist_ok=True)
(dest / "ETH-momentum-10.json").write_bytes(detail)
(dest / "summary.json").write_bytes(summary)
print(digest)
"""


class RegistryRollback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.work / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
        for name in ("Contracts", "Nightly", "NightOrigin", "QueueGate", "Registry", "WorkerBudget",
                     "WorkerError", "WorkerPipe", "WorkerProcess", "StudyApi", "StudyFreeze", "ReviewEvidence"):
            shutil.copyfile(WEB / f"{name}.cs", cls.work / f"{name}.cs")
        # Capture the actual linked source. Trigger it only once the selected SQL call is pending.
        runner = (WEB / "Runner.cs").read_text(encoding="utf-8")
        (cls.work / "Runner.cs").write_text(
            "using CancellationTokenSource = CaptureDeadline;\n" + runner, encoding="utf-8")
        shutil.copyfile(Path(__file__).with_name("registry_rollback.cs"), cls.work / "Program.cs")
        (cls.work / "src").mkdir()
        shutil.copyfile(ROOT / "src/worker_windows.py", cls.work / "src/worker_windows.py")
        (cls.work / "src/search.py").write_text(WORKER, encoding="ascii")
        build = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=cls.work,
                               capture_output=True, text=True, timeout=90)
        if build.returncode:
            raise AssertionError(build.stdout + build.stderr)

    def check_attempt(self, stage, cause, expected):
        run = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll", sys.executable, stage, cause],
                             cwd=self.work, capture_output=True, text=True, timeout=25)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), expected)

    def test_deadline_during_insert(self):
        self.check_attempt("insert", "deadline", "rollback failed TIME_LIMIT 0")

    def test_shutdown_during_insert(self):
        self.check_attempt("insert", "shutdown", "rollback running - 0")

    def test_deadline_during_state_update(self):
        self.check_attempt("update", "deadline", "rollback failed TIME_LIMIT 0")

    def test_shutdown_during_state_update(self):
        self.check_attempt("update", "shutdown", "rollback running - 0")

    def test_cancel_after_final_update_before_commit(self):
        self.check_attempt("before-commit", "deadline", "rollback failed TIME_LIMIT 0")
        self.check_attempt("before-commit", "shutdown", "rollback running - 0")

    def test_cancellation_after_commit_started_waits_for_confirmation(self):
        for cause in ("deadline", "shutdown"):
            with self.subTest(cause=cause):
                self.check_attempt("commit", cause, "commit completed - 1")

    def test_normal_publication(self):
        self.check_attempt("update", "none", "commit completed - 1")
