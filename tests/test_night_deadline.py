"""Shorten the console clock only in a disposable copy. No database or scheduled task."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1] / "apps/StrategyLab.Web"


class NightDeadline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.root / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
        source = (WEB / "Nightly.cs").read_text(encoding="utf-8")
        clock = "new CancellationTokenSource(TimeSpan.FromMinutes(33))"
        if source.count(clock) != 1:
            raise AssertionError("Unexpected console budget")
        (cls.root / "Nightly.cs").write_text(source.replace(clock, "Probe.Timer"), encoding="utf-8")
        shutil.copyfile(WEB / "QueueGate.cs", cls.root / "QueueGate.cs")
        shutil.copyfile(WEB.parent / "StrategyLab.Data/SnapshotFiles.cs", cls.root / "SnapshotFiles.cs")
        shutil.copyfile(Path(__file__).with_name("night_deadline.cs"), cls.root / "Program.cs")
        subprocess.run(["dotnet", "build", "-c", "Release"], cwd=cls.root, check=True,
                       stdout=subprocess.PIPE, timeout=90)

    def invoke(self, phase):
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            result = subprocess.run(["dotnet", self.root / "bin/Release/net10.0/Probe.dll", phase],
                                    cwd=work, capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip(), result.stderr.strip()

    def test_deadline_covers_waits_late_answers_and_dispatch(self):
        for phase in ("idle", "gate", "worker", "report", "late-cancelled", "snapshot", "insert", "claim"):
            with self.subTest(phase=phase):
                inserted = int(phase == "insert")
                claimed = int(phase in ("idle", "worker", "claim"))
                runs = int(phase == "worker")
                self.assertEqual(self.invoke(phase),
                                 (f"exit=5 inserts={inserted} claims={claimed} runs={runs}",
                                  "Nightly time limit reached."))

    def test_only_the_console_deadline_maps_to_five(self):
        for phase, code in (("completed", 0), ("cancelled", 0), ("failed", 3), ("missing", 4), ("stopped", 6)):
            with self.subTest(phase=phase):
                output, error = self.invoke(phase)
                self.assertEqual(output.splitlines()[-1], f"exit={code} inserts=0 claims=0 runs=0")
                self.assertNotIn("Nightly time limit", error)
        self.assertEqual(self.invoke("foreign"), ("uncaught cancellation", ""))
