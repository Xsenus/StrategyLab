"""Temporary path checks. Never change the account or the machine environment."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
import night_readiness as ready  # noqa: E402

PWSH = shutil.which("pwsh")
GOOD = "C:\\short path"
FULL = "C:\\" + "x" * 255 + "\U0001f319"
LONG = FULL + "x"
# The two saved scopes are merged by variable, before preferring TMP.
CASES = (
    ({"TMP": GOOD}, {"TMP": LONG}, True),
    ({"TEMP": GOOD}, {"TMP": LONG}, False),
    ({"TEMP": LONG}, {"TMP": GOOD}, True),
    ({"TMP": "", "TEMP": GOOD}, {"TMP": LONG}, True),
    ({}, {"TEMP": GOOD}, True),
    ({}, {}, False),
    ({"TMP": "C:\\missing", "TEMP": GOOD}, {}, False),
    ({"TMP": "C:relative", "TEMP": GOOD}, {}, False),
    ({"TMP": r"\\server\share", "TEMP": GOOD}, {}, False),
    ({"TMPDIR": GOOD}, {}, False),
    ({"TMP": FULL}, {}, True),
    ({"TEMP": LONG}, {}, False),
)


class TemporaryPaths(unittest.TestCase):
    def test_terminal_uses_windows_units_before_probing_the_directory(self):
        for user, machine, valid in CASES:
            env = dict(machine, **user)
            # Replace the mapping only. Never assign long paths to the test process.
            with (self.subTest(env=env), patch.object(os, "name", "nt"),
                  patch.object(os, "environ", env),
                  patch.object(os.path, "isdir", side_effect=lambda p: p in (GOOD, FULL, LONG)) as exists):
                self.assertEqual(ready.diagnostic_temp(), valid)
                if (env.get("TMP") or env.get("TEMP")) != "C:\\missing" and not valid:
                    exists.assert_not_called()

    @unittest.skipUnless(PWSH, "PowerShell 7 is unavailable")
    def test_saved_settings_have_separate_precedence_and_no_terminal_override(self):
        source = (CHECKS / "night_temp.ps1").read_text(encoding="ascii")
        for old, new in (("[Environment]::GetEnvironmentVariable($Name, 'User')", "$row.user.$Name"),
                         ("[Environment]::GetEnvironmentVariable($Name, 'Machine')", "$row.machine.$Name"),
                         ("[Environment]::GetEnvironmentVariable($Name)", "'C:\\short path'"),
                         ("[IO.Directory]::Exists($value)", "($value -in $inputData.valid)")):
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = dict(rows=[dict(user=u, machine=m) for u, m, _ in CASES], valid=[GOOD, FULL, LONG])
            (root / "paths.json").write_text(json.dumps(data), encoding="ascii")
            script = root / "probe.ps1"
            script.write_text("$ErrorActionPreference = 'Stop'\n" + source + """
$inputData = Get-Content -Raw paths.json | ConvertFrom-Json
foreach ($row in $inputData.rows) {
    if (!(Test-LabNightTemp)) { exit 97 }
    (Test-LabNightTemp -Saved) | ConvertTo-Json -Compress
}
""", encoding="ascii")
            proc = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", script],
                                  capture_output=True, timeout=20, cwd=root)
            self.assertEqual(proc.returncode, 0, proc.stderr[-250:])
            self.assertEqual([json.loads(line) for line in proc.stdout.splitlines()],
                             [valid for _, _, valid in CASES])

    @unittest.skipUnless(PWSH and sys.platform == "win32", "Requires Windows PowerShell host")
    def test_night_entry_rejects_bad_temp_before_configuration_or_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "checks").mkdir()
            shutil.copyfile(CHECKS / "night_temp.ps1", root / "checks/night_temp.ps1")
            shutil.copyfile(CHECKS.parent / "Start-Lab.ps1", root / "Start-Lab.ps1")
            (root / "history.local.json").write_bytes(b"not valid JSON")
            wrapper = root / "probe.ps1"
            wrapper.write_text("""
function dotnet { exit 99 }
$env:TMP = $env:PROBE_PATH
$env:TEMP = $PWD.Path
& .\\Start-Lab.ps1 -Nightly -TestDatabase
exit $LASTEXITCODE
""", encoding="ascii")
            deep = root
            while len(str(deep)) <= 260:
                deep /= "a" * 70
            deep.mkdir(parents=True)
            env = {k: v for k, v in os.environ.items() if not k.startswith("STRATEGYLAB_")}
            for path in (root / "private", wrapper, ".", deep):
                with self.subTest(path=path):
                    proc = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", wrapper],
                                          cwd=root, env=dict(env, PROBE_PATH=str(path)),
                                          capture_output=True, timeout=15)
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(proc.stdout, b"")
                    self.assertEqual(proc.stderr.strip(), b"NIGHT_TEMP_UNAVAILABLE")
            self.assertFalse((root / "nightly.local.json").exists())
            self.assertFalse((root / "strategylab_test.queue.local.lock").exists())
