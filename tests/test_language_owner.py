"""The parent releases the language workspace even if Python exits mid-inference."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HOST = """
using System.Diagnostics;
if (args is ["--model-owner"]) return await ModelProfiles.OwnAsync();
var start = new ProcessStartInfo(args[0]) {
    UseShellExecute = false, CreateNoWindow = true,
    ArgumentList = { "-B", "-E", "-s", args[1], args[2], args[3] }
};
start.Environment.Clear();
foreach (var key in new[] {"SystemRoot", "WINDIR"})
    start.Environment[key] = Environment.GetEnvironmentVariable(key);
await using var profiles = ModelProfiles.PrepareLanguage(start, args[2]);
using var worker = Process.Start(start) ?? throw new IOException();
await worker.WaitForExitAsync();
if (args[3] == "interrupt") return worker.ExitCode == 27 ? 0 : 3;
return worker.ExitCode == 0 && await profiles.ConfirmAsync(true, CancellationToken.None) ? 0 : 4;
"""
SIMULATED = """
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "src"))
from language_model import workspace
from model_windows import container

with workspace(Path(sys.argv[1])) as (root, profile):
    assert profile
    folder = root / "inference"
    with container(folder, profile):
        (folder / "placeholder").write_text("test",encoding="ascii")
        if sys.argv[2] == "interrupt":
            os._exit(27)
"""


@unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
class LanguageOwnerTests(unittest.TestCase):
    def test_normal_and_interrupted_model_session(self):
        with tempfile.TemporaryDirectory() as scratch:
            build = Path(scratch).resolve()
            assets = build / "local assets"
            assets.mkdir()
            project = build / "Probe.csproj"
            project.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                "<TargetFramework>net10.0</TargetFramework><OutputType>Exe</OutputType>"
                "<Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings>"
                "</PropertyGroup></Project>",
                encoding="utf-8",
            )
            for name in ("ModelProfiles.cs", "WorkerProcess.cs"):
                shutil.copyfile(ROOT / "apps/StrategyLab.Web" / name, build / name)
            (build / "Program.cs").write_text(HOST, encoding="utf-8")
            script = build / "exercise.py"
            script.write_text(SIMULATED, encoding="utf-8")
            subprocess.run(
                ["dotnet", "build", str(project), "-c", "Release"],
                check=True,
                timeout=90,
            )
            for case in ("normal", "interrupt"):
                subprocess.run(
                    [
                        "dotnet",
                        str(build / "bin/Release/net10.0/Probe.dll"),
                        sys.executable,
                        str(script),
                        str(assets),
                        case,
                    ],
                    cwd=ROOT,
                    check=True,
                    timeout=50,
                )
                self.assertEqual(list(assets.iterdir()), [])
