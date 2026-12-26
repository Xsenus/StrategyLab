"""Local synthetic receivers shared by the Windows model and queue tests."""

from contextlib import contextmanager, ExitStack
from pathlib import Path
import json
import select
import shutil
import socket

from loopback_model import attempt


def parse(raw):
    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Duplicate observation")
        return values

    return json.loads(raw, object_pairs_hook=unique)


def verify(report, *, arrivals, roles=("proposal", "critique")):
    if arrivals:
        raise ValueError("Unexpected loopback connection or datagram")
    if type(report) is not dict or set(report) != {"exempt", *roles}:
        raise ValueError("Missing observations")
    if type(report["exempt"]) is not list or len(report["exempt"]) != len(roles) or any(
        flag is not False for flag in report["exempt"]
    ):
        raise ValueError("Missing check or loopback exemption")
    for role in roles:
        replies = report[role]
        if type(replies) is not list or len(replies) != 4:
            raise ValueError("Incomplete observation")
        for tcp, udp in (replies[:2], replies[2:]):
            if tcp not in ("denied", "timeout") or udp not in ("denied", "submitted"):
                raise ValueError("Unexpected socket outcome")


def listen(case):
    sockets = case.enterContext(ExitStack())
    receivers = []
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            listener = sockets.enter_context(socket.socket(family, kind))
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
        case.assertEqual(attempt(ports, marker), ["connected", "submitted"] * 2)
        for listener in receivers:
            if listener.type == socket.SOCK_STREAM:
                with listener.accept()[0] as peer:
                    peer.settimeout(2)
                    case.assertEqual(peer.recv(8), marker)
            else:
                case.assertEqual(listener.recv(8), marker)
        case.assertFalse(select.select(receivers, [], [], .25)[0])

    def finish(report, roles=("proposal", "critique")):
        try:
            verify(report, arrivals=bool(select.select(receivers, [], [], .5)[0]), roles=roles)
            control(b"B")
        finally:
            sockets.close()
        # A timeout and a successful sendto are not explicit policy denials.
        print(json.dumps(dict(report, deliveryObserved=False, externalTested=False), sort_keys=True))

    control(b"A")
    return ports, finish


class QueueFeed:
    """Strip the temporary worker's one observation before forwarding the binary frames."""

    def __init__(self, feed):
        self.feed = feed
        self.header = bytearray()
        self.ready = False

    def __call__(self, data):
        if not self.ready:
            part, sep, data = data.partition(b"\n")
            if len(self.header) + len(part) > 256:
                raise ValueError("Oversized observation")
            self.header.extend(part)
            self.ready = bool(sep)
        if data:
            self.feed(data)

    def observation(self):
        if not self.ready:
            raise ValueError("Missing observation")
        return parse(self.header)


def queue_record(lines, roles):
    if len(lines) != len(roles):
        raise ValueError("Missing or repeated role")
    report = {"exempt": []}
    for expected, line in zip(roles, lines):
        record = parse(line)
        if (type(record) is not list or len(record) != 2 or
                type(record[1]) is not list or len(record[1]) != 2):
            raise ValueError("Invalid queue observation")
        flag, (role, replies) = record
        if role != expected:
            raise ValueError("Unexpected queue role")
        report["exempt"].append(flag)
        report[role] = replies
    return report


@contextmanager
def queue_loopback(case, *, research=False):
    ports, finish = listen(case)
    # Only the temporary sources used by WorkerBudgetProbe are instrumented.
    src = case.src
    for name in ("loopback_host.py", "loopback_model.py", "loopback_probe.py"):
        shutil.copyfile(Path(__file__).with_name(name), src / name)
    bridge = "research_windows.py" if research else "grid_windows.py"
    entry = "research_entry.py" if research else "grid_entry.py"
    log = case.home / "observations.jsonl"
    case.assertFalse(log.exists())
    case.inject(bridge, "def main():",
                f"import loopback_host\nloopback_host.observe_queue({str(log)!r})\n")
    role = '("verifier" if Path("verifier").exists() else "primary")' if research else 'spec["mode"]'
    target = "    index = 0" if research else "    sink = Sender(spec, version, job[\"saved\"])"
    case.inject(entry, target, f"""    from loopback_model import attempt
    role = {role}
    print(json.dumps([role, attempt({ports!r}, role[0].encode("ascii"))]), flush=True)""")
    yield
    roles = ("primary", "verifier") if research else ("explore", "validation")
    finish(queue_record(log.read_bytes().splitlines(), roles), roles)
