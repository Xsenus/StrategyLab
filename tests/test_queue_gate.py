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

    def cli(self, action, database="strategylab_test", code=0):
        env = dict(os.environ, STRATEGYLAB_DATABASE=database)
        env.pop("STRATEGYLAB_PASSWORD", None)
        run = subprocess.run(["dotnet", str(DLL), "--queue", action], env=env, cwd=self.root,
                             capture_output=True, timeout=40, text=True)
        self.assertEqual(run.returncode, code, run.stderr)
        return run.stdout.strip()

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
        path.write_bytes(b"damaged")
        self.assertEqual(self.cli("status"), "strategylab_test STOPPED")

    def test_unavailable_state_is_never_reported_as_open(self):
        (self.root / "strategylab_test.queue.local.lock").mkdir()
        self.assertEqual(self.cli("status", code=3), "")
