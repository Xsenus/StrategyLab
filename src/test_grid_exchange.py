"""The cross-platform part of the Windows grid boundary, using synthetic data."""

from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import grid_exchange as exchange
import search as engine
from search import FIXED, compact, search
from test_search_checkpoint import EXPLORE, VERSION, candles
from vision import DataError, STOP, VALIDATION_END, sha


def packet(kind, data):
    return exchange.HEADER.pack(kind, len(data)) + data


def run_child(request):
    job = json.loads(request)
    sink = exchange.Sender(job["spec"], job["dataset"], job["saved"])
    out = BytesIO()
    with patch("sys.stdout") as stdout:
        stdout.buffer = out
        digest = search(Path("unused"), job["spec"], job["dataset"],
                        sink.progress, resume=True, sink=sink)
    messages = []
    out.seek(0)
    while header := out.read(exchange.HEADER.size):
        kind, length = exchange.HEADER.unpack(header)
        messages.append((kind, out.read(length)))
    return digest, messages


class GridExchange(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.enterContext(patch("search.read_dataset", return_value=candles()))
        self.enterContext(patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="96", STRATEGYLAB_RESERVE_MIB="0"))
        self.progress = []

    def receiver(self, spec=EXPLORE, directory="store"):
        return exchange.Receiver(self.home / directory, spec, VERSION, self.progress.append)

    def test_fragmented_frames_and_cached_retry_match_independent_rerun(self):
        for spec, end in ((EXPLORE, STOP), (FIXED, VALIDATION_END)):
            with self.subTest(mode=spec["mode"]):
                self.data.return_value = candles(end)
                directory = spec["mode"]
                receiver = self.receiver(spec, directory)
                digest, messages = run_child(receiver.request())
                stream = b"".join(packet(*message) for message in messages)
                for pos in range(0, len(stream), 257):
                    receiver.feed(stream[pos:pos + 257])
                self.assertEqual(self.progress[-1], 95)
                self.assertFalse(any((self.home / directory / "search").glob("*/summary.json")))
                with self.assertRaises(DataError):
                    self.receiver(spec, directory).publish()
                # Exit after calculation, before the host received cleanup confirmation.
                retry = self.receiver(spec, directory)
                with patch("search.strategy", side_effect=AssertionError), \
                        patch("search.decisions", side_effect=AssertionError):
                    again, replay = run_child(retry.request())
                self.assertFalse(any(tag == b"B" for tag, _ in replay))
                self.assertEqual(digest, again)
                retry.feed(b"".join(packet(*message) for message in replay))
                self.assertEqual(retry.publish(), digest)
                self.assertFalse(list((self.home / directory / "search").glob(".resume-*")))
                self.assertEqual(search(self.home / "reference", spec, VERSION), digest)

                def files(folder):
                    return {p.name: p.read_bytes() for p in (self.home / folder / "search" / digest).iterdir()}

                self.assertEqual(files("reference"), files(directory))

    def test_interruption_after_eight_resumes_only_two_under_original_quota(self):
        first = self.receiver()
        expected, messages = run_child(first.request())
        for kind, data in messages:
            first.feed(packet(kind, data))
            if kind == b"B":
                break
        self.assertEqual(len(first.records), 8)
        retry = self.receiver()
        with patch("search.strategy", wraps=engine.strategy) as count:
            _, messages = run_child(retry.request())
            self.assertEqual(count.call_count, 2)
        retry.feed(b"".join(packet(*message) for message in messages))
        with patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="0"):
            with self.assertRaisesRegex(DataError, "DISK_LIMIT"):
                retry.publish()
        self.assertFalse((self.home / "store/search" / expected).exists())
        self.assertEqual(retry.publish(), expected)

    def test_invalid_arrays_rejected_before_save_and_on_resume_even_with_matching_hashes(self):
        for bars in self.data.return_value.values():
            for bar in bars:
                bar["close"] = "100"
        _, messages = run_child(self.receiver().request())
        complete = b"".join(packet(*message) for message in messages)
        first = next(data for kind, data in messages if kind == b"B")
        start = complete.index(packet(b"B", first))
        original = json.loads(json.loads(first[65:])[2][0][1])
        self.assertEqual(original["trades"], [])
        good = self.receiver()
        good.feed(complete)
        good.publish()
        cases = [("trades", x) for x in (None, {}, "", [None], [dict(action="BUY")])]
        cases.append(("metrics", {}))
        for key in ("curve", "hold", "prices"):
            count = len(original[key])
            cases.extend([(key, "x" * count), (key, [False] * count), (key, dict.fromkeys(map(str, range(count))))])
        for i, (key, value) in enumerate(cases):
            with self.subTest(key=key, i=i):
                detail = dict(original)
                if value is None:
                    del detail[key]
                else:
                    detail[key] = value
                raw = compact(detail)
                block = json.loads(first[65:])
                record = block[2][0]
                record[1] = raw.decode()
                record[0]["hash"] = sha(raw)
                payload = compact(block)
                data = sha(payload).encode() + b"\n" + payload
                receiver = self.receiver(directory=str(i))
                with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                    receiver.feed(complete[:start] + packet(b"B", data))
                self.assertFalse(receiver.cache.path(0).exists())
                self.assertFalse(list(receiver.cache.base.glob("*/summary.json")))
                receiver.cache.base.mkdir(exist_ok=True, parents=True)
                receiver.cache.path(0).write_bytes(data)
                with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                    self.receiver(directory=str(i))

    def test_corrupt_missing_duplicate_and_out_of_order_frames_are_rejected(self):
        _, messages = run_child(self.receiver().request())
        complete = b"".join(packet(*message) for message in messages)
        final = messages[-1][1]
        prefix = complete[:-len(packet(b"S", final))]
        row = json.loads(final)
        row["rows"][0]["id"] = "../outside"
        block = next(payload for kind, payload in messages if kind == b"B")
        before = complete[:complete.index(packet(b"B", block))]
        bad = json.loads(block[65:])
        bad[2][0][0]["id"] = "../outside"
        payload = compact(bad)
        false_key = sha(payload).encode() + b"\n" + payload
        cases = [
            complete[:-1], complete + b"x", complete + packet(b"S", final),
            packet(b"S", final), packet(b"P", b"95"), packet(b"X", b"0"),
            exchange.HEADER.pack(b"P", 0), exchange.HEADER.pack(b"P", exchange.MAX_FRAME + 1),
            before + packet(b"B", block[:-1] + b"x"), before + packet(b"B", false_key),
            prefix + packet(b"S", compact(row)),
            prefix + packet(b"S", final[:-1] + b',"days":731}'),
        ]
        for key in ("dataset", "fingerprint", "protocol", "source", "windows", "spec"):
            cases.append(prefix + packet(b"S", compact(dict(json.loads(final), **{key: "changed"}))))
        for i, raw in enumerate(cases):
            with self.subTest(case=i):
                receiver = self.receiver(directory=str(i))
                with self.assertRaises(DataError):
                    receiver.feed(raw)
                    receiver.publish()
                self.assertFalse(any((self.home / str(i)).rglob("summary.json")))
        self.assertFalse((self.home / "outside.json").exists())
