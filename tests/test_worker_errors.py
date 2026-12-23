"""Classify actual search.py errors after unrelated diagnostics, without a DB."""

from pathlib import Path
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "apps" / "StrategyLab.Web" / "WorkerError.cs"


class WorkerErrors(unittest.TestCase):
    def test_only_final_handled_code_reaches_registry(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <ImplicitUsings>enable</ImplicitUsings>
  </PropertyGroup>
</Project>""", encoding="ascii")
            (folder / "WorkerError.cs").write_bytes(SOURCE.read_bytes())
            (folder / "Program.cs").write_text(r"""
foreach (var code in new[] {"DISK_LIMIT", "DISK_CONFIG", "DISK_BUSY", "POOL_EXHAUSTED", "CHECKPOINT_INVALID"})
    Console.WriteLine(WorkerError.Classify(3, "RuntimeWarning: AUDIT_INPUT\r\n  " + code + "  \n \r\n"));
Console.WriteLine(WorkerError.Classify(3, "DISK_LIMIT\nDIGEST_MISMATCH bars.csv"));
Console.WriteLine(WorkerError.Classify(3, "warning\nAUDIT_ACTION_1"));
Console.WriteLine(WorkerError.Classify(3, "DISK_CONFIG\nunrelated"));
Console.WriteLine(WorkerError.Classify(3, "warning DISK_LIMIT"));
Console.WriteLine(WorkerError.Classify(3, "DISK_LIMIT_extra"));
Console.WriteLine(WorkerError.Classify(3, "\n \r\n"));
Console.WriteLine(WorkerError.Classify(1, "DISK_BUSY"));
""", encoding="ascii")
            subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=folder,
                           check=True, stdout=subprocess.PIPE, timeout=90)
            output = subprocess.check_output(["dotnet", "bin/Release/net10.0/Probe.dll"],
                                             cwd=folder, text=True, timeout=10)
            self.assertEqual(output.splitlines(), [
                "DISK_LIMIT", "DISK_CONFIG", "DISK_BUSY", "POOL_EXHAUSTED", "CHECKPOINT_INVALID",
                "DATA_CHANGED", "AUDIT_FAILED", *(["CALCULATION"] * 5)
            ])
