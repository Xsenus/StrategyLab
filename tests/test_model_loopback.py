"""Observe local TCP and UDP delivery. No DNS, external addresses or policy changes."""

from pathlib import Path
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

from loopback_probe import QueueFeed, listen, parse, queue_record, verify

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "checks" / "WorkerBudgetProbe"


class ObservationChecks(unittest.TestCase):
    def test_queue_observation_preserves_binary_frames_at_every_split(self):
        observation = ["primary", ["timeout", "submitted"] * 2]
        prefix = json.dumps(observation).encode() + b"\r\n"
        frames = b"\x00\n\xffabc\r\n"
        raw = prefix + frames
        for split in range(len(raw) + 1):
            forwarded = bytearray()
            probe = QueueFeed(forwarded.extend)
            probe(raw[:split])
            probe(raw[split:])
            self.assertEqual(probe.observation(), observation)
            self.assertEqual(forwarded, frames)
        probe = QueueFeed(self.fail)
        probe(prefix[:-1])
        with self.assertRaises(ValueError):
            probe.observation()
        with self.assertRaises(ValueError):
            probe(b"x" * 257 + b"\n")

    def test_queue_requires_exact_roles_and_independent_observations(self):
        roles = ("primary", "verifier")
        rows = [json.dumps([False, [role, ["timeout", "submitted"] * 2]]) for role in roles]
        verify(queue_record(rows, roles), arrivals=False, roles=roles)
        for bad in (rows[:1], rows + rows, rows[::-1], rows[:1] * 2,
                    [rows[0], "{}"], [rows[0], rows[1].replace("false", "0")],
                    [rows[0], rows[1].replace("timeout", "connected")]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(queue_record(bad, roles), arrivals=False, roles=roles)

    def test_duplicate_fields_cannot_hide_a_failure(self):
        record = dict(exempt=[False, False], proposal=["timeout", "submitted"] * 2,
                      critique=["denied", "denied"] * 2)
        valid = json.dumps(record)
        verify(parse(valid), arrivals=False)
        for key in record:
            bad = [True, False] if key == "exempt" else ["connected", "submitted"] * 2
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Duplicate"):
                parse(json.dumps({key: bad})[:-1] + "," + valid[1:])

    def test_connections_datagrams_exemptions_and_missing_evidence_are_rejected(self):
        record = dict(exempt=[False, False], proposal=["timeout", "submitted"] * 2,
                      critique=["denied", "denied"] * 2)
        verify(record, arrivals=False)
        with self.assertRaises(ValueError):
            verify(record, arrivals=True)
        for bad in ([False], [True, False], [False, True], [0, False]):
            with self.assertRaises(ValueError):
                verify(dict(record, exempt=bad), arrivals=False)
        for role in ("proposal", "critique"):
            for bad in ([], ["timeout", "submitted"], ["connected", "denied"] * 2,
                        ["timeout", "submitted", "refused", "submitted"]):
                with self.assertRaises(ValueError):
                    verify({**record, role: bad}, arrivals=False)


@unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
class ModelLoopback(unittest.TestCase):
    def test_live_arrival_overrides_reported_denials(self):
        roles = ("primary", "verifier")
        report = dict(exempt=[False, False], primary=["denied"] * 4, verifier=["denied"] * 4)
        for i, (family, address) in enumerate(((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))):
            for j, kind in enumerate((socket.SOCK_STREAM, socket.SOCK_DGRAM)):
                with self.subTest(address=address, kind=kind), socket.socket(family, kind) as client:
                    ports, finish = listen(self)
                    client.settimeout(2)
                    target = address, ports[2 * i + j]
                    if kind == socket.SOCK_STREAM:
                        client.connect(target)
                    else:
                        self.assertEqual(client.sendto(b"X", target), 1)
                    with self.assertRaisesRegex(ValueError, "Unexpected loopback"):
                        finish(report, roles)

    def test_model_does_not_reach_live_local_receivers(self):
        subprocess.run(["dotnet", "build", HOST, "-c", "Release"],
                       check=True, stdout=subprocess.PIPE, timeout=90)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = root / "src"
        src.mkdir()
        ports, finish = listen(self)
        for name in ("model_windows.py", "worker_windows.py"):
            shutil.copyfile(ROOT / "src" / name, src / name)
        shutil.copyfile(Path(__file__).with_name("loopback_host.py"), src / "search.py")
        code = Path(__file__).with_name("loopback_model.py").read_text(encoding="utf-8")
        (src / "agents_lab.py").write_text(code + f"\nPORTS = {ports!r}\n", encoding="utf-8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(root), TMP=str(root))
        result = subprocess.run(
            [shutil.which("dotnet"), HOST / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, root, "4096", "model"], cwd=root, input=b"", env=env,
            capture_output=True, timeout=85)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(list(root.glob("sl-model-*")), [])
        finish(parse(result.stdout))
