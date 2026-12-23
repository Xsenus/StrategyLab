"""Real Windows host and independent verifier, with synthetic candles only."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision
from research import NIGHT, select_candidates

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "checks" / "WorkerBudgetProbe"


class ModeTests(unittest.TestCase):
    def test_incomplete_queue_context_cannot_load_the_ordinary_model(self):
        for env in (
            {"STRATEGYLAB_WINDOWS_QUEUE": "1"},
            {"STRATEGYLAB_MODEL_PIPE": "missing-marker"},
            {"STRATEGYLAB_WINDOWS_QUEUE": "0", "STRATEGYLAB_MODEL_PIPE": "bad"},
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch("agents_lab.propose", side_effect=AssertionError("Unrestricted call")), \
                    self.assertRaisesRegex(vision.DataError, "AUDIT_MODEL_ISOLATION"):
                select_candidates([], [], 1)


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class QueueModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for project in (HOST, ROOT / "apps" / "StrategyLab.Data"):
            subprocess.run(["dotnet", "build", project, "-c", "Release"],
                           check=True, stdout=subprocess.PIPE, timeout=90)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.data = cls.work / "synthetic"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.data)

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, mask in (("src", "*.py"), ("protocol", "*.json")):
            (self.home / name).mkdir()
            for source in (ROOT / name).glob(mask):
                if not source.name.startswith("test_"):
                    shutil.copyfile(source, self.home / name / source.name)

    def invoke(self, day, success=True):
        job = dict(spec=dict(NIGHT, day=day), dataset=self.version, previous=[])
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(self.home), TMP=str(self.home))
        reports = self.data / "search"
        before = set(reports.glob("*/summary.json"))
        result = subprocess.run(
            [shutil.which("dotnet"), HOST / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, self.data, "4096", "model"],
            cwd=self.home, env=env, input=json.dumps(job).encode(), capture_output=True, timeout=320)
        self.assertEqual(list(self.home.glob("sl-model-*")), [])
        if not success:
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn(b"AUDIT_MODEL_ISOLATION", result.stderr)
            self.assertEqual(set(reports.glob("*/summary.json")), before)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = result.stdout.decode().splitlines()[-1]
        summary = (reports / digest / "summary.json").read_bytes()
        self.assertEqual(vision.sha(summary), digest)
        return json.loads(summary)

    def test_both_interpreters_use_fresh_profiles_for_proposal_and_six_critiques(self):
        # Record successful calls in both trusted interpreters. Never let the
        # model itself create evidence or write outside of its profile.
        trail = self.home / "events.jsonl"
        with (self.home / "src/model_windows.py").open("a", encoding="utf-8") as file:
            file.write(f"""
if __name__ == 'model_windows':
    original_request = _request
    def _request(op, args):
        assert 'agents_lab' not in sys.modules
        result = original_request(op, args)
        with open({str(trail)!r}, 'a', encoding='utf-8') as stream:
            print(json.dumps([os.getpid(), op]), file=stream)
        return result
""")
        summary = self.invoke("2026-02-01")
        self.assertTrue(summary["research"]["model"])
        self.assertEqual(len(summary["rows"]), 6)
        processes = {}
        for line in trail.read_text(encoding="utf-8").splitlines():
            pid, op = json.loads(line)
            processes.setdefault(pid, []).append(op)
        self.assertEqual(len(processes), 2)
        for calls in processes.values():
            self.assertEqual(calls, ["propose"] + ["critique"] * 6)

    def test_no_optional_model_still_runs_three_controls(self):
        (self.home / "src/agents_lab.py").unlink()
        summary = self.invoke("2026-02-02")
        self.assertFalse(summary["research"]["model"])
        self.assertEqual([row["proposal"]["arm"] for row in summary["rows"]], ["baseline"] * 3)

    def test_missing_isolation_adapter_fails_before_publication(self):
        (self.home / "src/model_windows.py").unlink()
        self.invoke("2026-02-03", success=False)
