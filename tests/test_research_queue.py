"""Run the Windows research queue with temporary sources and synthetic candles."""

import json
import os
from pathlib import Path
import sys
import unittest

from loopback_probe import queue_loopback
from test_queued_model import NIGHT, QueueFixture, vision
from search import compact, search


@unittest.skipUnless(sys.platform == "win32", "Requires Windows pipes")
class ReplayDeadline(unittest.TestCase):
    def test_receive_budget_starts_after_staging_and_rejects_late_callback(self):
        from contextlib import nullcontext
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        from grid_exchange import HEADER
        import model_windows as sandbox
        from research_exchange import Plan
        import research_windows as host

        plan = Plan(dict(NIGHT, day="2026-02-05"), vision.sha(b"demo"), [], False)
        for wait, callback, accepted in ((1, 0, True), (179, 0.9, True), (180, 0, False),
                                         (179, 1, False), (179, 22, False)):
            with self.subTest(wait=wait, callback=callback), tempfile.TemporaryDirectory() as tmp:
                elapsed = 0
                delivered = []

                def stage(folder, *, research):
                    nonlocal elapsed
                    self.assertTrue(research)
                    folder.mkdir()
                    elapsed += 181

                def launch(folder, sid, source, *, feed, seconds):
                    self.assertEqual((elapsed, seconds), (181, 180))

                    def finished(process, delay):
                        nonlocal elapsed
                        elapsed += wait
                        return 0

                    def consume(data):
                        nonlocal elapsed
                        delivered.append(data)
                        elapsed += callback
                        feed(data)

                    read, write = os.pipe()
                    with os.fdopen(read, "rb", buffering=0) as reader, os.fdopen(write, "wb", buffering=0) as writer, \
                            patch.object(sandbox, "wait", finished), patch.object(sandbox, "exit_code", return_value=True):
                        writer.write(HEADER.pack(b"V", 1) + b"x")
                        sandbox._receive(None, reader, consume, seconds)

                with patch.object(sandbox, "_workspace", return_value=nullcontext((Path(tmp), "profile"))), \
                        patch.object(sandbox, "container", return_value=nullcontext(None)), \
                        patch.object(host, "stage_runtime", stage), patch.object(sandbox, "launch", launch), \
                        patch.object(sandbox, "time", SimpleNamespace(monotonic=lambda: elapsed)):
                    if accepted:
                        self.assertEqual(host.role(plan, b"{}", True).result, b"x")
                    else:
                        with self.assertRaises(TimeoutError):
                            host.role(plan, b"{}", True)
                self.assertEqual(len(delivered), int(wait < 180))


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class ResearchQueue(QueueFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.src = self.home / "src"
        self.store = self.data / "search"
        self.job = dict(spec=dict(NIGHT, day="2026-02-05"), dataset=self.version,
                        previous=["BTC-sma-and-momentum-5"])
        self.events = self.home / "profiles.jsonl"
        with (self.src / "model_windows.py").open("a", encoding="utf-8") as file:
            file.write(f"""
original = _workspace
@contextmanager
def _workspace(channel="STRATEGYLAB_MODEL_PIPE"):
    assert 'agents_lab' not in sys.modules
    with original(channel) as (folder, name):
        with open({str(self.events)!r}, 'a') as log:
            print(json.dumps([channel, str(folder), name]), file=log)
        yield folder, name
""")

    def inject(self, filename, token, code):
        target = self.src / filename
        source = target.read_text(encoding="utf-8")
        self.assertEqual(source.count(token), 1)
        target.write_text(source.replace(token, code + "\n" + token), encoding="utf-8")

    def execute(self, *, enabled=False, error=None):
        before = set(self.store.glob("*/summary.json"))
        if not enabled:
            (self.src / "agents_lab.py").unlink()
        result = self.run_host("research" if enabled else "research-controls", compact(self.job), timeout=320)
        if error:
            self.assertEqual((result.returncode, result.stderr.strip()), error)
            self.assertEqual(set(self.store.glob("*/summary.json")), before)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertFalse(list(self.home.glob("sl-model-*")))
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        expected = ["STRATEGYLAB_RESEARCH_PIPE"] + (["STRATEGYLAB_MODEL_PIPE"] * 7 if enabled else [])
        self.assertEqual([x[0] for x in events], 2 * expected)
        self.assertEqual(len({x[2] for x in events}), len(events))
        for _, folder, profile in events:
            self.assertFalse(Path(folder).exists())
            self.assertFalse((Path(os.environ["LOCALAPPDATA"]) / "Packages" / profile).exists())
        digest = result.stdout.decode().splitlines()[-1]
        data = (self.store / digest / "summary.json").read_bytes()
        self.assertEqual(vision.sha(data), digest)
        summary = json.loads(data)
        self.assertIs(summary["research"]["model"], enabled)
        self.assertEqual(len(summary["rows"]), 6 if enabled else 3)
        self.assertEqual(summary["research"]["previous"], self.job["previous"])
        return digest, summary

    def test_research_loopback(self):
        with queue_loopback(self, research=True):
            self.execute(enabled=False)

    def test_isolated_roles_with_fresh_model_calls_match_direct_result(self):
        canary = self.home / "operator"
        canary.write_bytes(b"TEST")
        self.inject("research_entry.py", "    index = 0", f"""
    import os
    import _winapi as win
    from night_verifier import FIELDS
    assert not any(k.startswith("STRATEGYLAB_") for k in os.environ)
    assert not Path("src/agents_lab.py").exists() and not Path("agents_lab.py").exists()
    assert not list(Path.cwd().rglob("*.csv"))
    assert not list(Path.cwd().glob("reply-*.json"))
    assert set(job) == {{"series", "spec", "version", "previous"}}
    assert all(set(row) == set(FIELDS) for series in job["series"].values() for row in series)
    for path, access in [({str(canary)!r}, 1), ("request.json", 2), ("src/search.py", 4)]:
        try:
            handle = win.CreateFile(path, access, 7, 0, win.OPEN_EXISTING, 0, 0)
        except PermissionError as error:
            assert error.winerror == 5
        else:
            win.CloseHandle(handle)
            raise RuntimeError("excess access")
""")
        digest, actual = self.execute(enabled=True)
        reference = search(self.data, self.job["spec"], self.version, previous=self.job["previous"])
        expected = json.loads((self.store / reference / "summary.json").read_bytes())
        self.assertNotEqual(actual.pop("fingerprint"), expected.pop("fingerprint"))
        self.assertEqual(compact(actual), compact(expected))
        for row in actual["rows"]:
            name = row["id"] + ".json"
            self.assertEqual((self.store / digest / name).read_bytes(), (self.store / reference / name).read_bytes())

    def test_controls_still_require_two_isolated_profiles(self):
        self.execute()

    def test_exit_zero_and_digest_without_profiles_cannot_pass(self):
        (self.src / "research_windows.py").write_text(
            'import sys\nsys.stdin.read()\nprint("0"*64)\n', encoding="ascii")
        self.execute(error=(4, b"AUDIT_FAILED"))
        self.assertFalse(self.events.exists())

    def test_divergent_primary_does_not_publish(self):
        self.inject("research_exchange.py", '        frame(b"R",',
                    '        report["research"]["paidCalls"] = 1')
        self.execute(error=(3, b"AUDIT_RESEARCH_ISOLATION"))
        self.assertEqual(len(self.events.read_text().splitlines()), 2)
        self.assertFalse(list(self.home.glob("sl-model-*")))

    def test_lost_cleanup_ack_for_verifier_prevents_writes(self):
        self.inject("research_windows.py", "    return receiver", """
            if verifying:
                held = (tmp / "held").open("xb")
""")
        self.execute(error=(3, b"AUDIT_RESEARCH_ISOLATION"))
        self.assertEqual(len(self.events.read_text().splitlines()), 2)
        self.assertEqual(len(list(self.home.glob("sl-model-*/held"))), 1)
