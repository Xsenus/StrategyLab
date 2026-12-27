"""Exercise the actual PowerShell entry point with a synthetic dotnet process."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

START = Path(__file__).resolve().parents[1] / "Start-Lab.ps1"
PWSH = shutil.which("pwsh")


@unittest.skipUnless(PWSH, "PowerShell 7 is unavailable")
class NightExit(unittest.TestCase):
    def test_schedule_probe_requires_both_success_and_exact_acknowledgement(self):
        # Substitute only the interpreter path in a temporary copy. Neither the
        # scheduler cmdlets nor the real task are invoked by CheckLauncher.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = START.with_name("Set-NightSchedule.ps1")
            source = script.read_text(encoding="utf-8")
            exe = r"Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'"
            self.assertEqual(source.count(exe), 1)
            source = source.replace(exe, "'" + PWSH.replace("'", "''") + "'")
            (root / script.name).write_text(source, encoding="utf-8")
            for reply, code, error_stream in (("STRATEGYLAB_LAUNCHER_OK", 0, False),
                                               ("STRATEGYLAB_LAUNCHER_OK", 1, False),
                                               ("STRATEGYLAB_LAUNCHER_OK", 0, True),
                                               ("UNKNOWN", 0, False)):
                emit = f"[Console]::Error.WriteLine('{reply}')" if error_stream else f"Write-Output '{reply}'"
                (root / START.name).write_text(
                    "param([switch] $CheckLauncher)\nif (-not $CheckLauncher) {exit 99}\n"
                    f"{emit}\nexit {code}\n", encoding="ascii")
                proc = subprocess.run(
                    [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                     str(root / script.name), "-Action", "CheckLauncher"],
                    cwd=root, capture_output=True, timeout=30)
                expected = not error_stream and reply == "STRATEGYLAB_LAUNCHER_OK" and code == 0
                self.assertEqual(proc.returncode == 0, expected, proc.stderr[-250:])
                self.assertIn(b"STRATEGYLAB_LAUNCHER_OK" if expected else b"LAUNCHER_UNAVAILABLE",
                              proc.stdout if expected else proc.stderr)
            self.assertFalse((root / "nightly.local.json").exists())

    def test_launcher_probe_never_reads_configuration_or_runs_the_worker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copyfile(START, root / START.name)
            (root / "history.local.json").write_text("intentionally invalid", encoding="ascii")
            (root / "strategylab_dev.dpapi").write_text("not a secret", encoding="ascii")
            for other in ([], ["-Nightly"], ["-Queue", "Stop"], ["-TestDatabase"]):
                proc = subprocess.run(
                    [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                     str(root / START.name), "-CheckLauncher", *other],
                    cwd=root, capture_output=True, timeout=30)
                self.assertEqual(proc.returncode == 0, not other)
                self.assertEqual(proc.stdout.strip(), b"" if other else b"STRATEGYLAB_LAUNCHER_OK")
            self.assertEqual(len(list(root.iterdir())), 3)

    def test_scheduled_exit_codes_survive_wrapper(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copyfile(START, root / START.name)
            if os.name == "nt":
                (root / "checks").mkdir()
                shutil.copyfile(START.parent / "checks/night_temp.ps1", root / "checks/night_temp.ps1")
                (root / "dotnet.cmd").write_text(
                    '@echo off\nif not "%2"=="--nightly" exit /b 99\n'
                    'echo nightly-probe\nexit /b %PROBE_EXIT%\n', encoding="ascii")
            else:
                stub = root / "dotnet"
                stub.write_text('#!/bin/sh\n[ "$2" = "--nightly" ] || exit 99\n'
                                'echo nightly-probe\nexit "$PROBE_EXIT"\n', encoding="ascii")
                stub.chmod(0o700)
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"])
            for name in list(env):
                if name.startswith("STRATEGYLAB_"):
                    del env[name]
            for code in (0, 3, 4, 5, 6):
                with self.subTest(code=code):
                    proc = subprocess.run(
                        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                         str(root / START.name), "-Nightly", "-TestDatabase"],
                        env=dict(env, PROBE_EXIT=str(code)), cwd=root, capture_output=True, timeout=30)
                    self.assertIn(b"nightly-probe", proc.stdout)
                    self.assertEqual(proc.returncode, code, proc.stderr[-250:])
