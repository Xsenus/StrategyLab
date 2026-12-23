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
    def test_scheduled_exit_codes_survive_wrapper(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copyfile(START, root / START.name)
            if os.name == "nt":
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
