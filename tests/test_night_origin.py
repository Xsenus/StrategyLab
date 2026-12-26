"""Exercise the launcher and event reader without a scheduler or database."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("pwsh")


@unittest.skipUnless(SHELL, "PowerShell 7 is unavailable")
class OriginTests(unittest.TestCase):
    def test_windows_event_fields_and_task_filter(self):
        body = r"""
$ErrorActionPreference = 'Stop'
. ./checks/night_events.ps1
$key = [guid]'5b159cd8-c84f-4bb3-94fc-617cf574a3ac'
function New-TestEvent($id,$name,$number,$path) {
    $item = [pscustomobject]@{Id=$id; RecordId=$number; TimeCreated=[datetime]::UtcNow
        ActivityId=$key; Task=$name; Program=$path}
    $item | Add-Member ScriptMethod ToXml {
        $extra = if ($this.Id -eq 129) {
            "<Data Name='Path'>$($this.Program)</Data><Data Name='ProcessID'>812</Data>"
        } else { "<Data Name='InstanceId'>{$($this.ActivityId)}</Data>" }
        "<Event><EventData><Data Name='TaskName'>\$($this.Task)</Data>$extra</EventData></Event>"
    }
    return $item
}
$items = @(
    New-TestEvent 100 Lab 12
    New-TestEvent 129 Other 10 fake
    New-TestEvent 129 Lab 11 powershell.exe
    New-TestEvent 129 Lab 15 wrong.exe
)
ConvertTo-LabNightHistory $items Lab powershell.exe | ConvertTo-Json -Compress -Depth 3
"""
        output = subprocess.run([SHELL, "-NoProfile", "-NonInteractive", "-Command", body],
                                cwd=ROOT, timeout=30, check=True, capture_output=True)
        history = json.loads(output.stdout)
        self.assertEqual(len(history["events"]), 1)
        first, other = history["processes"]
        self.assertEqual(first["activity"], history["events"][0]["instance"])
        self.assertEqual((first["pid"], first["record"], first["launcher"]), (812, 11, True))
        self.assertFalse(other["launcher"])
        self.assertNotIn(b"wrong.exe", output.stdout)

    def test_actual_launcher_pid_database_separation_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "Start-Lab.ps1"
            shutil.copyfile(ROOT / script.name, script)
            (root / "checks").mkdir()
            shutil.copyfile(ROOT / "checks/night_temp.ps1", root / "checks/night_temp.ps1")
            project = root / "apps" / "StrategyLab.Web"
            project.mkdir(parents=True)
            shutil.copyfile(ROOT / "apps/StrategyLab.Web/NightOrigin.cs", project / "NightOrigin.cs")
            (project / "StrategyLab.Web.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
  </PropertyGroup>
</Project>""", encoding="ascii")
            (project / "Program.cs").write_text("""
NightOrigin.Record(Guid.Empty, new string('b', 64), DateTime.UtcNow);
""", encoding="ascii")
            subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=project,
                           check=True, capture_output=True, timeout=90)
            env = {k: v for k, v in os.environ.items() if not k.startswith("STRATEGYLAB_")}
            directory = root / "runs/night-origin"
            file = directory / "strategylab_test/00000000-0000-0000-0000-000000000000.json"
            for attempt in range(2):
                with subprocess.Popen([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                                       str(script), "-Nightly", "-TestDatabase"],
                                      cwd=root, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as proc:
                    out, err = proc.communicate(timeout=30)
                    self.assertEqual(proc.returncode, 0, (out, err))
                    if attempt == 0:
                        first = file.read_bytes()
                        self.assertEqual(json.loads(first)["pid"], proc.pid)
                    self.assertEqual(file.read_bytes(), first)
                    self.assertFalse((directory / "strategylab_dev").exists())
