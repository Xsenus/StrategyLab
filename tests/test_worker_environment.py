"""Launch a synthetic child using the same start info as the web and night runners."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROBE = Path(__file__).resolve().parents[1] / "checks" / "WorkerProbe"

SCRIPT = """
import json, os, sys
import numpy
import local_module
print(json.dumps({
    "test_values_inherited": any("fake-worker-marker" in v for v in os.environ.values()),
    "application": sorted(k for k in os.environ if k.startswith("STRATEGYLAB_")),
    "limit": os.getenv("STRATEGYLAB_SEARCH_MIB"),
    "reserve": os.getenv("STRATEGYLAB_RESERVE_MIB"),
    "threads": os.getenv("OPENBLAS_NUM_THREADS"),
    "flags": [sys.flags.ignore_environment, sys.flags.no_user_site,
              sys.flags.utf8_mode, sys.flags.dont_write_bytecode],
    "args": sys.argv[1:],
    "can_import": int(numpy.sum([local_module.VALUE, 1]))
}))
"""


class WorkerEnvironment(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Requires Windows process launch")
    def test_temp_failure_is_reported_before_starting_the_worker(self):
        subprocess.run(["dotnet", "build", str(PROBE), "-c", "Release", "--nologo"],
                       check=True, stdout=subprocess.PIPE, timeout=90)
        dll = PROBE / "bin" / "Release" / "net10.0" / "WorkerProbe.dll"
        with tempfile.TemporaryDirectory() as work:
            home = Path(work)
            folder = home / "src"
            folder.mkdir()
            (folder / "search.py").write_text("from pathlib import Path\nPath('entered').touch()\n", encoding="utf-8")
            long_path = home
            while len(str(long_path)) < 320:
                long_path /= "m" * 70
            long_path.mkdir(parents=True)
            base = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
            for env, code in ((dict(base, TMP=str(long_path), TEMP=work), 206),
                              (dict(base, TEMP=str(long_path)), 206),
                              (dict(base, TMP=".", TEMP=work), 3),
                              (dict(base, TMP=str(home / "missing"), TEMP=work), 3)):
                with self.subTest(code=code, tmp=env.get("TMP")):
                    result = subprocess.run(["dotnet", dll, sys.executable, work], cwd=work, env=env,
                                            input=b"", capture_output=True, timeout=12)
                    self.assertEqual(result.returncode, 3, result.stderr)
                    self.assertEqual(result.stderr.strip(), f"WORKER_UNAVAILABLE {code}".encode())
                    self.assertEqual(result.stdout, b"")
                    self.assertFalse((home / "entered").exists())

    def test_worker_launch_and_allowlist(self):
        subprocess.run(["dotnet", "build", str(PROBE), "-c", "Release", "--nologo"],
                       check=True, stdout=subprocess.PIPE, timeout=90)
        dll = PROBE / "bin" / "Release" / "net10.0" / "WorkerProbe.dll"
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "src"
            folder.mkdir()
            (folder / "search.py").write_text(SCRIPT, encoding="utf-8")
            (folder / "local_module.py").write_text("VALUE = 41", encoding="utf-8")
            env = os.environ.copy()
            for key in ("STRATEGYLAB_PASSWORD", "STRATEGYLAB_DATABASE", "STRATEGYLAB_DATA",
                        "PGPASSWORD", "GH_TOKEN", "PYTHONPATH", "PYTHONHOME", "ANOTHER_KEY"):
                env[key] = "fake-worker-marker"
            env.update(STRATEGYLAB_SEARCH_MIB="0", STRATEGYLAB_RESERVE_MIB="384",
                       OPENBLAS_NUM_THREADS="6")
            root = str(Path(work) / "снимки & тест")
            result = subprocess.run(["dotnet", str(dll), sys.executable, root],
                                    cwd=work, env=env, input=b"", stdout=subprocess.PIPE,
                                    check=True, timeout=35)
            data = json.loads(result.stdout)
            self.assertFalse(data["test_values_inherited"])
            self.assertEqual(data["application"], ["STRATEGYLAB_RESERVE_MIB", "STRATEGYLAB_SEARCH_MIB"])
            self.assertEqual((data["limit"], data["reserve"], data["threads"]), ("0", "384", "1"))
            self.assertEqual(data["args"], ["worker", "--root", root])
            self.assertEqual(data["flags"], [1, 1, 1, 1])
            self.assertEqual(data["can_import"], 42)
