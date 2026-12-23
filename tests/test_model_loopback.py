"""Observe local TCP and UDP delivery. No DNS, external addresses or policy changes."""

from pathlib import Path
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

from loopback_model import attempt

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "checks" / "WorkerBudgetProbe"


def parse(raw):
    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Duplicate observation")
        return values

    return json.loads(raw, object_pairs_hook=unique)


def verify(report, *, arrivals):
    if arrivals:
        raise ValueError("Unexpected loopback connection or datagram")
    if type(report) is not dict or set(report) != {"exempt", "proposal", "critique"}:
        raise ValueError("Missing observations")
    if type(report["exempt"]) is not list or len(report["exempt"]) != 2 or any(
        flag is not False for flag in report["exempt"]
    ):
        raise ValueError("Missing check or loopback exemption")
    for role in ("proposal", "critique"):
        replies = report[role]
        if type(replies) is not list or len(replies) != 4:
            raise ValueError("Incomplete observation")
        for tcp, udp in (replies[:2], replies[2:]):
            if tcp not in ("denied", "timeout") or udp not in ("denied", "submitted"):
                raise ValueError("Unexpected socket outcome")


class ObservationChecks(unittest.TestCase):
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
    def test_model_does_not_reach_live_local_receivers(self):
        subprocess.run(["dotnet", "build", HOST, "-c", "Release"],
                       check=True, stdout=subprocess.PIPE, timeout=90)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = root / "src"
        src.mkdir()
        receivers = []
        for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                listener = self.enterContext(socket.socket(family, kind))
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                if family == socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                listener.bind((address, 0))
                listener.settimeout(2)
                if kind == socket.SOCK_STREAM:
                    listener.listen(4)
                receivers.append(listener)
        ports = [s.getsockname()[1] for s in receivers]

        def control(marker):
            self.assertEqual(attempt(ports, marker), ["connected", "submitted"] * 2)
            for listener in receivers:
                if listener.type == socket.SOCK_STREAM:
                    with listener.accept()[0] as peer:
                        peer.settimeout(2)
                        self.assertEqual(peer.recv(8), marker)
                else:
                    self.assertEqual(listener.recv(8), marker)
            self.assertFalse(select.select(receivers, [], [], .25)[0])

        for name in ("model_windows.py", "worker_windows.py"):
            shutil.copyfile(ROOT / "src" / name, src / name)
        shutil.copyfile(Path(__file__).with_name("loopback_host.py"), src / "search.py")
        code = Path(__file__).with_name("loopback_model.py").read_text(encoding="utf-8")
        (src / "agents_lab.py").write_text(code + f"\nPORTS = {ports!r}\n", encoding="utf-8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(root), TMP=str(root))
        control(b"A")
        result = subprocess.run(
            [shutil.which("dotnet"), HOST / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, root, "4096", "model"], cwd=root, input=b"", env=env,
            capture_output=True, timeout=85)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(list(root.glob("sl-model-*")), [])
        report = parse(result.stdout)
        verify(report, arrivals=bool(select.select(receivers, [], [], .5)[0]))
        control(b"B")
        # A timeout and a successful sendto are not explicit policy denials.
        print(json.dumps(dict(report, deliveryObserved=False, externalTested=False), sort_keys=True))
