"""Compile and exercise the real endpoints on synthetic snapshots without a database."""
from pathlib import Path
import subprocess
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
WEB = TESTS.parent / "apps" / "StrategyLab.Web"


class StudyApi(unittest.TestCase):
    def test_routes_and_pinned_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
            for src in [WEB / "StudyApi.cs", WEB / "Contracts.cs", TESTS / "study_probe.cs"]:
                (root / src.name).write_bytes(src.read_bytes())
            build = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=root,
                                   text=True, capture_output=True, timeout=90)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            result = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll"], cwd=root,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("STUDY_ROUTES_PASS", result.stdout)
