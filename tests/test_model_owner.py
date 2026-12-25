"""Synthetic tests for the one-call owner. No service, scheduled task or database."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/StrategyLab.Web"
PROBE = ROOT / "checks/WorkerBudgetProbe"


@unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
class ProfileOwner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for project in (WEB, PROBE):
            subprocess.run(["dotnet", "build", project, "-c", "Release"],
                           check=True, stdout=subprocess.PIPE, timeout=90)

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        self.env.update(TEMP=str(self.home), TMP=str(self.home))
        self.packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"

    def test_owner_requires_explicit_request_and_release(self):
        args = [shutil.which("dotnet"), WEB / "bin/Release/net10.0/StrategyLab.Web.dll", "--model-owner"]
        sentinel = self.home / "sl-model-unrelated"
        sentinel.mkdir()
        (sentinel / "keep").touch()
        for data, code in ((b"", 2), (b"\x00", 2), (b"\x01", 3),
                           (b"\x01" + os.fsencode(sentinel), 3), (b"\x01\x02", 0)):
            with self.subTest(code=code, size=len(data)):
                result = subprocess.run(args, cwd=self.home, env=self.env, input=data,
                                        capture_output=True, timeout=25)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stderr, b"")
                if code == 2:
                    self.assertEqual(result.stdout, b"")
                else:
                    name, path = json.loads(result.stdout)
                    self.assertRegex(name, r"^StrategyLab\.[0-9a-f]{32}$")
                    self.assertEqual(Path(path).parent, self.home)
                    self.assertFalse(Path(path).exists())
                    self.assertFalse((self.packages / name).exists())
                self.assertTrue((sentinel / "keep").is_file())

    def prepare_worker(self, code, *, workspace=None):
        src = (workspace or self.home) / "src"
        src.mkdir()
        for name in ("model_windows.py", "worker_windows.py"):
            shutil.copyfile(ROOT / "src" / name, src / name)
        (src / "agents_lab.py").touch()
        (src / "search.py").write_text(code, encoding="ascii")

    def test_owner_launch_from_apphost_with_portable_runtime(self):
        self.prepare_worker("""
import model_windows as model
with model._workspace() as (root, name):
    assert root.is_dir() and name
print("released")
""")
        env = dict(self.env, DOTNET_ROOT_X64=str(Path(shutil.which("dotnet")).resolve().parent))
        result = subprocess.run(
            [PROBE / "bin/Release/net10.0/WorkerBudgetProbe.exe", sys.executable, self.home, "4096", "model"],
            cwd=self.home, env=env, input=b"", capture_output=True, timeout=35)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"released")
        self.assertFalse(list(self.home.glob("sl-model-*")))

    def test_owner_releases_working_directory_while_cleanup_is_pending(self):
        # Keep the lease outside the application tree. A locked file delays
        # cleanup long enough to observe the owner's cwd after host exit.
        workspace = self.home / "application"
        workspace.mkdir()
        self.prepare_worker("""
import json, time
from pathlib import Path
import model_windows as model

with model._workspace() as (root, name):
    Path("lease.json").write_text(json.dumps([str(root), name]), encoding="utf-8")
    Path("ready").touch()
    time.sleep(40)
""", workspace=workspace)
        args = [shutil.which("dotnet"), PROBE / "bin/Release/net10.0/WorkerBudgetProbe.dll",
                sys.executable, workspace, "4096", "model"]
        ready = workspace / "ready"
        retired = self.home / "retired"
        with subprocess.Popen(args, cwd=workspace, env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as host:
            try:
                deadline = time.monotonic() + 25
                while not ready.exists() and host.poll() is None and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue(ready.exists())
                path, name = json.loads((workspace / "lease.json").read_bytes())
                lease, package = Path(path), self.packages / name
                self.assertEqual(lease.parent, self.home)
                with (lease / "held").open("xb"):
                    host.kill()
                    host.wait(timeout=10)
                    deadline = time.monotonic() + 3
                    while True:
                        try:
                            workspace.rename(retired)
                            break
                        except PermissionError as exc:
                            if exc.winerror not in (5, 32):
                                raise
                            if time.monotonic() >= deadline:
                                break
                            time.sleep(.025)
                    self.assertTrue(package.is_dir())
            finally:
                if host.poll() is None:
                    host.kill()
                host.wait(timeout=10)
        deadline = time.monotonic() + 15
        while (lease.exists() or package.exists()) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(lease.exists())
        self.assertFalse(package.exists())
        self.assertTrue((retired / "ready").is_file(), "owner kept the application directory open")

    def test_locked_file_prevents_cleanup_acknowledgement(self):
        # Hold a single synthetic file open through the owner's cleanup retry.
        # The worker must see a disconnect, never a successful ACK or a timeout.
        self.prepare_worker("""
import json
from pathlib import Path
import model_windows as model

locked = None
try:
    with model._workspace() as (root, name):
        locked = (root / "held").open("xb")
        Path("created.json").write_text(json.dumps([str(root), name]), encoding="utf-8")
except TimeoutError:
    raise
except OSError as exc:
    if locked is None or getattr(exc, "winerror", None) not in (109, 233):
        raise
    print("disconnected")
else:
    raise AssertionError("Unexpected cleanup acknowledgement")
finally:
    if locked is not None:
        locked.close()
""")
        result = subprocess.run(
            [shutil.which("dotnet"), PROBE / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, self.home, "4096", "check-model"],
            cwd=self.home, env=self.env, input=b"", capture_output=True, timeout=35)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(result.stdout.strip(), b"disconnected")
        self.assertEqual(result.stderr.strip(), b"AUDIT_FAILED")
        path, name = json.loads((self.home / "created.json").read_bytes())
        self.assertTrue((Path(path) / "held").is_file())
        self.assertFalse((self.packages / name).exists())
