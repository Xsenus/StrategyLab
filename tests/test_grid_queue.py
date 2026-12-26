"""Exercise the queued grid adapter on real AppContainers and synthetic inputs."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from loopback_probe import queue_loopback
from test_history import dataset, response, vision
import search

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "checks/WorkerBudgetProbe"
EXPLORE = dict(mode="explore", symbol="BTC", family="sma", min=20, max=29, step=1)


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class QueuedGrid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for project in (HOST, ROOT / "apps/StrategyLab.Data"):
            subprocess.run(["dotnet", "build", project, "-c", "Release"],
                           check=True, stdout=subprocess.PIPE, timeout=90)
        cls.reference = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        with patch.object(vision.Client, "get", side_effect=response):
            cls.dev = dataset.sync(cls.reference)
            cls.validation = dataset.sync(cls.reference / "validation", validation=True)

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.home / "study"
        self.src = self.home / "src"
        self.src.mkdir()
        for path in (ROOT / "src").glob("*.py"):
            if not path.name.startswith("test_") and path.name != "agents_lab.py":
                shutil.copyfile(path, self.src / path.name)
        (self.home / "protocol").mkdir()
        shutil.copyfile(search.PLAN, self.home / "protocol/search-v1.json")
        for name in ("", "validation"):
            for tree in ("snapshots", "versions"):
                shutil.copytree(self.reference / name / tree, self.data / name / tree)
            (self.data / name / "latest").write_text("0" * 64, encoding="ascii")
        self.output = self.data / "search"

    def run_host(self, spec, **settings):
        version = self.validation if spec == search.FIXED else self.dev
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(self.home), TMP=str(self.home), STRATEGYLAB_PASSWORD="TEST")
        env.update(settings)
        return subprocess.run(
            [shutil.which("dotnet"), HOST / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, self.data, "4096", "check-grid"],
            cwd=self.home, env=env, capture_output=True, timeout=150,
            input=json.dumps(dict(spec=spec, dataset=version, previous=[])).encode())

    def inject(self, filename, token, code):
        source = (ROOT / "src" / filename).read_text(encoding="utf-8")
        self.assertEqual(source.count(token), 1)
        (self.src / filename).write_text(source.replace(token, code + "\n" + token), encoding="utf-8")

    def compare(self, spec):
        result = self.run_host(spec)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertFalse(list(self.home.glob("sl-model-*")))
        self.assertFalse(list(self.output.glob(".resume-*")))
        version = self.validation if spec == search.FIXED else self.dev
        digest = search.search(self.reference, spec, version)
        self.assertEqual(result.stdout.decode().splitlines()[-1], digest)
        expected = self.reference / "search" / digest
        actual = self.output / digest
        self.assertEqual({p.name for p in actual.iterdir()}, {p.name for p in expected.iterdir()})
        for item in expected.iterdir():
            self.assertEqual((actual / item.name).read_bytes(), item.read_bytes(), item.name)

    def test_grid_loopback(self):
        with queue_loopback(self):
            self.compare(EXPLORE)
            self.compare(search.FIXED)

    def test_exact_pinned_inputs_and_no_access_to_host_reports_or_settings(self):
        self.output.mkdir()
        markers = [self.home / "operator", self.home / "separate", self.output / "other"]
        for marker in markers:
            marker.write_bytes(b"TEST")
        self.inject("grid_entry.py", "    protocol()", f"""
    import _winapi as win
    import os
    def denied(path, access):
        try:
            handle = win.CreateFile(str(path), access, 7, 0, win.OPEN_EXISTING, 0, 0)
        except PermissionError as error:
            if error.winerror == 5:
                return
            raise
        win.CloseHandle(handle)
        raise RuntimeError("excess access")
    files = [p for p in Path("study").rglob("*") if p.is_file()]
    assert len(files) == 8
    for path in files + [Path("src/search.py")]:
        denied(path, 2)
        denied(path, 4)
    for path in {list(map(str, markers))!r}:
        denied(path, 1)
    assert not any(key.startswith("STRATEGYLAB_") for key in os.environ)
""")
        self.compare(EXPLORE)
        self.compare(search.FIXED)
        for marker in markers:
            self.assertEqual(marker.read_bytes(), b"TEST")

    def test_missing_handshake_prevents_even_an_existing_digest(self):
        digest = search.search(self.data, EXPLORE, self.dev)
        (self.src / "grid_windows.py").write_text(
            f"import sys\nsys.stdin.read()\nprint('{digest}')\n", encoding="ascii")
        result = self.run_host(EXPLORE)
        self.assertEqual((result.returncode, result.stderr.strip()), (4, b"AUDIT_FAILED"))
        self.assertEqual(result.stdout.strip().decode(), digest)

    def test_locked_file_blocks_report_and_leaves_resumable_blocks(self):
        self.inject("grid_windows.py", "    # A missing cleanup acknowledgement", """
            held = (tmp / "held").open("xb")
""")
        result = self.run_host(EXPLORE)
        self.assertEqual((result.returncode, result.stderr.strip()), (3, b"AUDIT_GRID_ISOLATION"))
        self.assertEqual(len(list(self.home.glob("sl-model-*/held"))), 1)
        self.assertFalse(list(self.output.glob("*/summary.json")))
        self.assertEqual(len(list(self.output.glob(".resume-*"))), 2)
        shutil.copyfile(ROOT / "src/grid_windows.py", self.src / "grid_windows.py")
        # Use a separate temp root after the intentionally failed cleanup.
        other = self.home / "retry"
        other.mkdir()
        result = self.run_host(EXPLORE, TEMP=str(other), TMP=str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(list(other.glob("sl-model-*")))
        self.assertFalse(list(self.output.glob(".resume-*")))
        self.assertEqual(result.stdout.decode().splitlines()[-1], search.search(self.reference, EXPLORE, self.dev))

    def test_rehashed_fee_from_container_cannot_reach_checkpoint_or_report(self):
        # Alter the serialized block after calculation inside the disposable
        # AppContainer. Recompute both hashes so only the ledger exposes it.
        self.inject("grid_exchange.py", '        frame(b"B", raw)', r"""
        block = json.loads(raw[65:])
        record = block[2][0]
        detail = json.loads(record[1])
        assert detail["trades"][0]["fee"] > 0
        detail["trades"][0]["fee"] = 0.0
        record[1] = compact(detail).decode()
        record[0]["hash"] = sha(record[1].encode())
        payload = compact(block)
        raw = sha(payload).encode() + b"\n" + payload
""")
        result = self.run_host(EXPLORE)
        self.assertEqual((result.returncode, result.stderr.strip()), (3, b"AUDIT_GRID_ISOLATION"))
        self.assertFalse(list(self.output.glob(".resume-*")))
        self.assertFalse(list(self.output.glob("*/summary.json")))
        self.assertFalse(list(self.home.glob("sl-model-*")))
        shutil.copyfile(ROOT / "src/grid_exchange.py", self.src / "grid_exchange.py")
        self.compare(EXPLORE)

    def test_double_fee_drift_rejects_first_block_and_allows_clean_retry(self):
        self.inject("grid_entry.py", "    protocol()", """
    import search as engine
    original = engine.replay
    engine.replay = lambda prices, weights, tradable, first, fee: original(prices, weights, tradable, first, 10)
""")
        result = self.run_host(search.FIXED)
        self.assertEqual((result.returncode, result.stderr.strip()), (3, b"AUDIT_GRID_ISOLATION"))
        self.assertFalse(list(self.output.glob("*/summary.json")))
        self.assertFalse(list(self.output.glob(".resume-*")))
        self.assertFalse(list(self.home.glob("sl-model-*")))
        shutil.copyfile(ROOT / "src/grid_entry.py", self.src / "grid_entry.py")
        self.compare(search.FIXED)

    def test_validation_seed_drift_leaves_only_reusable_blocks(self):
        # Simulate different bootstrap settings in the calculation process.
        # All rows, p-values and file checksums are generated by normal search.
        self.inject("grid_entry.py", "    protocol()", """
    import search as engine
    original = engine.maxima
    engine.maxima = lambda delta, length, samples, seed: original(delta, length, samples, seed + 1)
""")
        result = self.run_host(search.FIXED)
        self.assertEqual((result.returncode, result.stderr.strip()), (3, b"AUDIT_GRID_ISOLATION"))
        self.assertFalse(list(self.output.glob("*/summary.json")))
        self.assertFalse(list(self.output.glob("*/bootstrap.json")))
        self.assertFalse(list(self.home.glob("sl-model-*")))
        self.assertEqual(len(list(self.output.glob(".resume-*"))), 5)
        shutil.copyfile(ROOT / "src/grid_entry.py", self.src / "grid_entry.py")
        self.compare(search.FIXED)

    def test_quota_zero_blocks_only_new_publication(self):
        result = self.run_host(EXPLORE, STRATEGYLAB_SEARCH_MIB="0")
        self.assertEqual((result.returncode, result.stderr.strip()), (3, b"DISK_LIMIT"))
        self.assertFalse(list(self.output.glob("*/summary.json")))
        self.assertFalse(list(self.output.glob(".resume-*")))
        digest = search.search(self.data, EXPLORE, self.dev)
        result = self.run_host(EXPLORE, STRATEGYLAB_SEARCH_MIB="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode().splitlines()[-1], digest)
        self.assertFalse(list(self.home.glob("sl-model-*")))
