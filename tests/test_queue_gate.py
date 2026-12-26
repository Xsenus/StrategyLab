"""Exercise the compiled operator commands without a database, server or credentials."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

DLL = (Path(__file__).resolve().parents[1] / "apps" / "StrategyLab.Web" / "bin" /
       "Release" / "net10.0" / "StrategyLab.Web.dll")


class QueueGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for the browser clock fixture")
    def test_browser_stop_deadline_and_receipt(self):
        subprocess.run(["node", str(Path(__file__).with_name("queue_timeout.cjs"))],
                       check=True, timeout=15, cwd=self.root)

    def invoke(self, action, database):
        env = dict(os.environ)
        env.pop("STRATEGYLAB_DATABASE", None)
        env.pop("STRATEGYLAB_PASSWORD", None)
        if database is not None:
            env["STRATEGYLAB_DATABASE"] = database
        return subprocess.run(["dotnet", str(DLL), "--queue", action], env=env, cwd=self.root,
                              capture_output=True, timeout=40, text=True)

    def cli(self, action, database="strategylab_test", code=0):
        run = self.invoke(action, database)
        self.assertEqual(run.returncode, code, run.stderr)
        return run.stdout.strip()

    def test_invalid_target_never_creates_a_queue_file(self):
        for action in ("stop", "resume", "status"):
            for name in (None, "", "strategylab_tset", "STRATEGYLAB_TEST", "strategylab_dev "):
                with self.subTest(action=action, database=name):
                    run = self.invoke(action, name)
                    self.assertEqual((run.returncode, run.stdout, run.stderr.strip()),
                                     (2, "", "QUEUE_DATABASE_REQUIRED"))
                    self.assertEqual(list(self.root.iterdir()), [])

    def test_mistyped_resume_cannot_reopen_either_queue(self):
        dev, test = "strategylab_dev", "strategylab_test"
        for name in (dev, test):
            self.assertEqual(self.cli("Stop", name), name + " STOPPED")
        for target in (None, "strategylab_tset"):
            with self.subTest(database=target):
                run = self.invoke("Resume", target)
                self.assertEqual([self.cli("Status", name) for name in (dev, test)],
                                 [dev + " STOPPED", test + " STOPPED"])
                self.assertEqual((run.returncode, run.stdout, run.stderr.strip()),
                                 (2, "", "QUEUE_DATABASE_REQUIRED"))
        self.assertEqual(self.cli("Resume", test), test + " OPEN")
        self.assertEqual(self.cli("Status", dev), dev + " STOPPED")
        self.assertEqual(self.cli("Resume", dev), dev + " OPEN")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is unavailable")
    def test_launcher_selects_the_installation_and_restores_the_parent_target(self):
        # No password or DB service. Run the real launcher from another directory.
        repo = Path(__file__).resolve().parents[1]
        install = self.root / "sample install"
        release = install / DLL.parent.relative_to(repo)
        release.mkdir(parents=True)
        for name in ("StrategyLab.Web.dll", "StrategyLab.Web.deps.json",
                     "StrategyLab.Web.runtimeconfig.json", "Npgsql.dll"):
            shutil.copyfile(DLL.with_name(name), release / name)
        shutil.copyfile(repo / "Start-Lab.ps1", install / "Start-Lab.ps1")
        env = dict(os.environ, STRATEGYLAB_DATABASE="strategylab_dev")
        env.pop("STRATEGYLAB_PASSWORD", None)
        command = """
            $ErrorActionPreference = 'Stop'
            $script = Join-Path (Get-Location) 'sample install/Start-Lab.ps1'
            & $script -TestDatabase -Queue Stop
            $env:STRATEGYLAB_DATABASE
            & $script -Queue Status
            & $script -TestDatabase -Queue Status
            & $script -TestDatabase -Queue Resume
            $env:STRATEGYLAB_DATABASE
        """
        run = subprocess.run(["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                             cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [
            "strategylab_test STOPPED", "strategylab_dev", "strategylab_dev OPEN",
            "strategylab_test STOPPED", "strategylab_test OPEN", "strategylab_dev",
        ])
        self.assertEqual(list(self.root.glob("*.queue.local.lock")), [])
        self.assertEqual(sorted(p.name for p in install.glob("*.queue.local.lock")),
                         ["strategylab_dev.queue.local.lock", "strategylab_test.queue.local.lock"])

    def test_isolated_stores_restart_and_explicit_reopen(self):
        self.assertEqual(self.cli("Status"), "strategylab_test OPEN")
        self.assertEqual(self.cli("Stop"), "strategylab_test STOPPED")
        self.assertEqual(self.cli("Status", "strategylab_dev"), "strategylab_dev OPEN")
        self.cli("start", code=2)
        self.assertEqual(self.cli("Status"), "strategylab_test STOPPED")
        self.assertEqual(self.cli("Resume"), "strategylab_test OPEN")
        self.assertEqual(self.cli("Status"), "strategylab_test OPEN")

    def test_parallel_stop_and_damaged_state(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(self.cli, ["stop"] * 4))
        self.assertEqual(outcomes, ["strategylab_test STOPPED"] * 4)
        path = self.root / "strategylab_test.queue.local.lock"
        self.assertEqual(path.read_bytes(), b"\x01")
        for data in (b"damaged", b"\x00", b"\x01extra"):
            with self.subTest(data=data):
                path.write_bytes(data)
                self.assertEqual(self.cli("status"), "strategylab_test STOPPED")
                for action in ("stop", "resume"):
                    self.assertEqual(self.cli(action, code=3), "")
                    self.assertEqual(path.read_bytes(), data)

    def assert_unavailable(self, database="strategylab_test"):
        for action in ("status", "stop", "resume"):
            with self.subTest(action=action, database=database):
                result = self.invoke(action, database)
                self.assertEqual((result.returncode, result.stdout, result.stderr.strip()),
                                 (3, "", "Queue state unavailable"))

    def check_shared_state(self, *, symbolic):
        self.assertEqual(self.cli("stop", "strategylab_dev"), "strategylab_dev STOPPED")
        dev = self.root / "strategylab_dev.queue.local.lock"
        test = self.root / "strategylab_test.queue.local.lock"
        if symbolic:
            self.symlink(test, dev)
        else:
            test.hardlink_to(dev)
            self.assert_unavailable("strategylab_dev")
        self.assert_unavailable()
        self.assertEqual(dev.read_bytes(), b"\x01")
        test.unlink()
        self.assertEqual(self.cli("status", "strategylab_dev"), "strategylab_dev STOPPED")
        self.assertEqual(self.cli("status"), "strategylab_test OPEN")
        self.assertEqual(self.cli("stop"), "strategylab_test STOPPED")
        self.assertEqual(self.cli("resume"), "strategylab_test OPEN")
        self.assertEqual(self.cli("status", "strategylab_dev"), "strategylab_dev STOPPED")

    @staticmethod
    def symlink(link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                raise unittest.SkipTest("Windows symlink privilege unavailable") from error
            raise

    def test_hardlink_never_shares_queue_control(self):
        self.check_shared_state(symbolic=False)

    def test_symlink_never_shares_queue_control(self):
        self.check_shared_state(symbolic=True)

    def test_dangling_symlink_cannot_create_the_target(self):
        target = self.root / "not-a-queue"
        self.symlink(self.root / "strategylab_test.queue.local.lock", target)
        self.assert_unavailable()
        self.assertFalse(target.exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX named pipes")
    def test_pipe_cannot_report_an_open_queue(self):
        os.mkfifo(self.root / "strategylab_test.queue.local.lock")
        self.assert_unavailable()

    def test_unavailable_state_is_never_reported_as_open(self):
        (self.root / "strategylab_test.queue.local.lock").mkdir()
        self.assertEqual(self.cli("status", code=3), "")
