"""Exercise the actual runner budget with small, isolated Python allocations."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "checks/WorkerBudgetProbe"
HOST = PROBE / "bin/Release/net10.0/WorkerBudgetProbe.dll"

SCRIPT = """
import subprocess, sys
assert sys.argv[1:3] == ['worker', '--root']
if sys.argv[3] in ("stall-input", "stall-exit"):
    import time
    print("ready", flush=True)
    time.sleep(15)
    sys.exit(0)
mode = sys.stdin.read()
if mode == "solo":
    space = bytearray(84 << 20)
    print("ok")
elif mode == "large":
    space = bytearray(180 << 20)
elif mode == "tree":
    space = bytearray(84 << 20)
    child = subprocess.run([sys.executable, "-B", "-c",
        "space=bytearray(84 << 20)"], capture_output=True)
    print("denied" if b"MemoryError" in child.stderr else "unexpected")
elif mode == "abandon":
    import os
    lock = os.open("parent.live", os.O_CREAT | os.O_RDWR | os.O_TEMPORARY)
    child = subprocess.Popen([sys.executable, "-B", "-c",
        "import os,time; lock = os.open('child.live', os.O_CREAT | os.O_RDWR | os.O_TEMPORARY);"
        "print('started', flush=True); time.sleep(20)"], stdout=subprocess.PIPE)
    assert child.stdout.readline().strip() == b"started"
    assert os.path.exists("parent.live") and os.path.exists("child.live")
    print("child-ready", flush=True)
    child.wait()
else:
    raise ValueError(mode)
"""


class WorkerBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        subprocess.run(["dotnet", "build", str(PROBE), "-c", "Release", "--nologo"],
                       check=True, stdout=subprocess.PIPE, timeout=90)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        src = cls.work / "src"
        src.mkdir()
        shutil.copyfile(ROOT / "src/worker_windows.py", src / "worker_windows.py")
        (src / "search.py").write_text(SCRIPT, encoding="utf-8")

    def launch(self, mode, *flags):
        return subprocess.run(["dotnet", str(HOST), sys.executable, "example", "160", *flags],
                              cwd=self.work, input=mode.encode(), capture_output=True, timeout=30)

    def test_worker_below_limit(self):
        run = self.launch("solo")
        self.assertEqual((run.returncode, run.stdout.strip(), run.stderr), (0, b"ok", b""))

    def stalled(self, mode, action):
        run = subprocess.run(["dotnet", str(HOST), sys.executable, mode, "160", action],
                             cwd=self.work, input=b"", capture_output=True, timeout=10)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        return run.stdout.strip()

    def test_deadline_while_worker_ignores_full_pipe(self):
        self.assertEqual(self.stalled("stall-input", "timeout"), b"timeout")

    def test_deadline_reaches_slow_lease_renewal_with_full_pipe(self):
        self.assertEqual(self.stalled("stall-input", "slow-pulse"), b"interrupted 1")

    def test_late_lease_acknowledgement_does_not_hold_worker_open(self):
        self.assertEqual(self.stalled("stall-exit", "late-ack"), b"interrupted 1")

    def test_lost_lease_while_worker_ignores_full_pipe(self):
        self.assertEqual(self.stalled("stall-input", "revoke"), b"revoked 2")

    def test_lost_lease_while_waiting_for_worker_to_exit(self):
        self.assertEqual(self.stalled("stall-exit", "revoke"), b"revoked 2")

    @unittest.skipUnless(sys.platform == "win32", "Windows job objects")
    def test_worker_and_audit_share_one_memory_limit(self):
        run = self.launch("tree")
        self.assertEqual((run.returncode, run.stdout.strip(), run.stderr.strip()),
                         (3, b"denied", b"MEMORY_LIMIT"))

    @unittest.skipUnless(sys.platform == "win32", "Windows job objects")
    def test_single_allocation_is_bounded(self):
        run = self.launch("large")
        self.assertEqual((run.returncode, run.stderr.strip()), (3, b"MEMORY_LIMIT"))

    @unittest.skipUnless(sys.platform == "win32", "Windows job objects")
    def test_missing_budget_never_falls_through_to_search(self):
        run = subprocess.run([sys.executable, "-B", "src/worker_windows.py", "missing-budget",
                              "worker", "--root", "test"], cwd=self.work,
                             input=b"solo", capture_output=True, timeout=10)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (84, b"", b""))

    @unittest.skipUnless(sys.platform == "win32", "Windows job objects")
    def test_loss_of_host_closes_parent_and_child(self):
        # Both processes hold delete-on-close files. The host exits as soon
        # as they are ready, without disposing the job or sending a signal.
        started = time.monotonic()
        run = self.launch("abandon", "abandon")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b"", b""))
        while list(self.work.glob("*.live")) and time.monotonic() - started < 10:
            time.sleep(0.05)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(list(self.work.glob("*.live")), [])
