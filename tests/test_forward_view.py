"""Local Forward dashboard tests using synthetic data only."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = TESTS.parent / "apps/StrategyLab.Web"


class ForwardView(unittest.TestCase):
    def test_pinned_manifests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Probe.csproj").write_text(
                """
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""",
                encoding="ascii",
            )
            for name in (
                "Contracts",
                "DirectorStudy",
                "ForwardSnapshot",
                "EvolutionStudy",
                "QueueGate",
            ):
                shutil.copyfile(WEB / f"{name}.cs", root / f"{name}.cs")
            shutil.copyfile(
                WEB.parent / "StrategyLab.Data/SnapshotFiles.cs",
                root / "SnapshotFiles.cs",
            )
            shutil.copyfile(TESTS / "forward_snapshot.cs", root / "Program.cs")
            build = subprocess.run(
                ["dotnet", "build", "-c", "Release"],
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            result = subprocess.run(
                ["dotnet", "bin/Release/net10.0/Probe.dll"],
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("FORWARD_SNAPSHOTS_OK", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser logic")
    def test_filters_and_paper_costs(self):
        subprocess.run(["node", TESTS / "forward_view.cjs"], check=True, timeout=20)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser logic")
    def test_morning_studies_and_partial_failure(self):
        subprocess.run(["node", TESTS / "morning_studies.cjs"], check=True, timeout=20)
