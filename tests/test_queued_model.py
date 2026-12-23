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


class QueueFixture:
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

    def run_host(self, option, payload, timeout=30):
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(self.home), TMP=str(self.home))
        return subprocess.run(
            [shutil.which("dotnet"), HOST / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, self.data, "4096", option],
            cwd=self.home, env=env, input=payload, capture_output=True, timeout=timeout)


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class QueueModelTests(QueueFixture, unittest.TestCase):
    def invoke(self, day, success=True, *, enabled=True):
        job = dict(spec=dict(NIGHT, day=day), dataset=self.version, previous=[])
        reports = self.data / "search"
        before = set(reports.glob("*/summary.json"))
        option = "check-model" if enabled else "check-controls"
        result = self.run_host(option, json.dumps(job).encode(), timeout=320)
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
        summary = self.invoke("2026-02-02", enabled=False)
        self.assertFalse(summary["research"]["model"])
        self.assertEqual([row["proposal"]["arm"] for row in summary["rows"]], ["baseline"] * 3)

    def test_controls_require_an_absent_model_at_both_ends(self):
        # The worker exits successfully and claims controls with no calls.
        # Check before startup as well as after the worker changes the fixture.
        model = self.home / "src/agents_lab.py"
        entry = self.home / "src/search.py"
        for present, action in ((True, "pass"), (True, "model.unlink()"), (False, "model.touch()")):
            with self.subTest(action=action):
                if present:
                    model.touch()
                else:
                    model.unlink(missing_ok=True)
                entry.write_text("from pathlib import Path\nmodel = Path('src/agents_lab.py')\n"
                                 + action + "\n", encoding="utf-8")
                result = self.run_host("check-controls", b"")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertEqual(result.stderr.strip(), b"AUDIT_FAILED")

    def test_controls_cannot_hide_a_broken_profile_session(self):
        (self.home / "src/agents_lab.py").unlink()
        entry = self.home / "src/search.py"
        entry.write_text(r"""
import os
import sys
name = os.environ["STRATEGYLAB_MODEL_PIPE"]
with open("\\\\.\\pipe\\" + name, "r+b", buffering=0) as pipe:
    try:
        payload = sys.stdin.buffer.read()
        if payload:
            pipe.write(payload)
            pipe.read(1)
    except BrokenPipeError:
        pass
""", encoding="ascii")
        for payload in (b"", b"\x00", b"\x01"):
            with self.subTest(payload=payload):
                result = self.run_host("check-controls", payload)
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertEqual(result.stderr.strip(), b"AUDIT_FAILED")

    def test_missing_isolation_adapter_fails_before_publication(self):
        (self.home / "src/model_windows.py").unlink()
        self.invoke("2026-02-03", success=False)
