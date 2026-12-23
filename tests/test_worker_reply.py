"""L46. Split worker messages at real framing boundaries, without PostgreSQL."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1] / "apps/StrategyLab.Web"


class WorkerReply(unittest.TestCase):
    def test_fragmentation_deadline_and_diagnostic_tail(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
            for name in ("WorkerPipe.cs", "WorkerError.cs"):
                shutil.copyfile(WEB / name, folder / name)
            shutil.copyfile(Path(__file__).with_name("worker_reply.cs"), folder / "Program.cs")
            build = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=folder,
                                   capture_output=True, text=True, timeout=90)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            check = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll"], cwd=folder,
                                   capture_output=True, text=True, timeout=20)
            self.assertEqual((check.returncode, check.stdout.strip(), check.stderr), (0, "OK", ""))
