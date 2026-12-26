"""The cross-platform part of the Windows grid boundary, using synthetic data."""

from io import BytesIO
import json
import os
from pathlib import Path
from random import Random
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
        return exchange.Receiver(self.home / directory, spec, VERSION, self.progress.append,
                                 series=self.data.return_value)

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

    def test_validation_rejects_consistent_wrong_samples_and_retries_from_checked_blocks(self):
        self.data.return_value = candles(VALIDATION_END)
        prices = Random(2548)
        for bars in self.data.return_value.values():
            close = 2000
            for bar in bars:
                close += prices.randint(-8, 8)
                bar["close"] = str(close)
        first = self.receiver(FIXED)
        expected, good = run_child(first.request())
        valid = json.loads(dict(good)[b"S"])
        original = engine.maxima

        def wrong_sample(delta, length, samples, seed):
            # A different sample changes the distribution. Let the producer
            # compute all dependent statistics, decisions and hashes normally.
            return original(delta, length, samples, seed + 1)

        with patch("search.maxima", side_effect=wrong_sample):
            changed, bad = run_child(first.request())
        invalid = json.loads(dict(bad)[b"S"])
        self.assertNotEqual(changed, expected)
        self.assertEqual(invalid["bootstrap"], sha(dict(bad)[b"T"]))
        self.assertNotEqual([r["p"] for r in invalid["rows"]], [r["p"] for r in valid["rows"]])
        self.assertEqual([x for x in good if x[0] == b"B"], [x for x in bad if x[0] == b"B"])
        with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
            first.feed(b"".join(packet(*msg) for msg in bad))
        self.assertIsNone(first.summary)
        with self.assertRaises(DataError):
            first.publish()
        self.assertFalse(list(first.cache.base.glob("*/summary.json")))
        retry = self.receiver(FIXED)
        self.assertEqual(len(retry.records), 36)
        with patch("search.decisions", side_effect=AssertionError):
            digest, messages = run_child(retry.request())
        self.assertFalse(any(tag == b"B" for tag, _ in messages))
        retry.feed(b"".join(packet(*msg) for msg in messages))
        self.assertEqual(digest, expected)
        self.assertEqual(retry.publish(), expected)
        self.assertFalse(list(retry.cache.base.glob(".resume-*")))

    def test_validation_checks_every_block_length_even_if_all_probabilities_are_unchanged(self):
        self.data.return_value = candles(VALIDATION_END)
        receiver = self.receiver(FIXED)
        _, messages = run_child(receiver.request())
        prefix = b"".join(packet(*msg) for msg in messages if msg[0] not in (b"T", b"S"))
        tests = json.loads(dict(messages)[b"T"])
        summary = json.loads(dict(messages)[b"S"])
        for length in ("14", "7", "28"):
            with self.subTest(length=length):
                values = tests[length]
                # The same multiset gives the same tail counts for all 36 rows.
                rotated = values[1:] + values[:1]
                self.assertNotEqual(rotated, values)
                data = compact({**tests, length: rotated})
                body = compact(dict(summary, bootstrap=sha(data)))
                current = self.receiver(FIXED, length)
                current.feed(prefix)
                with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                    current.feed(packet(b"T", data) + packet(b"S", body))
                self.assertIsNone(current.summary)
                self.assertFalse(list(current.cache.base.glob("*/summary.json")))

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

    def test_account_rejected_before_save_and_on_both_resume_paths(self):
        spec = dict(EXPLORE, min=20, max=20)
        _, frames = run_child(self.receiver(spec).request())
        original = next(data for kind, data in frames if kind == b"B")
        for field in ("fee", "sell_fee", "quantity", "cash", "action", "duplicate_buy", "curve", "price",
                      "hold", "delta", "counts", "turnover", "spark", "sham_blocked", "last_day"):
            block = json.loads(original[65:])
            row, text, delta = record = block[2][0]
            detail = json.loads(text)
            first, second = detail["trades"][:2]
            self.assertEqual((first["action"], second["action"]), ("BUY", "SELL"))
            if field == "sell_fee":
                second["fee"] = 0.0
            elif field == "duplicate_buy":
                second["action"] = "BUY"
            elif field == "curve":
                detail["curve"][2] -= 0.01
            elif field == "price":
                # A non-trading flat day. Only the pinned candles expose this.
                detail["prices"][0] += 1
            elif field == "hold":
                detail["hold"][2] -= 0.01
            elif field == "delta":
                delta[0], delta[1] = delta[1], delta[0]
                row["edge"] = float(exchange.np.mean(delta) * 10_000)
            elif field == "counts":
                row["fills"] += 1
                detail["metrics"]["fills"] += 1
            elif field == "turnover":
                row["turnover"] = detail["metrics"]["turnover"] = 0.0
            elif field == "spark":
                row["spark"][1] += 0.01
            elif field == "sham_blocked":
                detail["trades"].insert(0, dict(first, day="2019-01-01", signal="2018-12-31", action="BLOCKED",
                                                close=detail["prices"][0], cash=10000, quantity=0, fee=0,
                                                equity=10000))
            elif field == "last_day":
                detail["trades"].append(dict(first, day="2020-12-31", signal="2020-12-30"))
            else:
                first[field] = dict(fee=0.0, quantity=0.0, cash=999.0, action="BLOCKED")[field]
            record[1] = compact(detail).decode()
            row["hash"] = sha(record[1].encode())
            payload = compact(block)
            data = sha(payload).encode() + b"\n" + payload
            receiver = self.receiver(spec, directory=field)
            with self.subTest(field=field):
                with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                    receiver.feed(packet(b"B", data))
                path = receiver.cache.path(0)
                self.assertFalse(path.exists())
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                    self.receiver(spec, directory=field)
                with self.assertRaisesRegex(DataError, "CHECKPOINT_INVALID"):
                    search(self.home / field, spec, VERSION, resume=True)
                self.assertEqual(path.read_bytes(), data)
                self.assertFalse(list(path.parent.glob("*/summary.json")))

    def test_only_canonical_unclassified_grid_blocks_can_resume(self):
        for spec, end in ((dict(EXPLORE, min=20, max=20), STOP), (FIXED, VALIDATION_END)):
            self.data.return_value = candles(end)
            _, frames = run_child(self.receiver(spec).request())
            original = next(data for kind, data in frames if kind == b"B")
            for field in ("status", "reasons", "p", "core", "period", "unknown", "missing", "sharpe",
                          "stress", "late", "offset", "spacing", "duplicate", "member", "metrics",
                          "duplicate_detail", "detail_spacing", "trade"):
                with self.subTest(mode=spec["mode"], field=field):
                    block = json.loads(original[65:])
                    row, text, delta = record = block[2][0]
                    detail = json.loads(text)
                    if field == "offset":
                        block[1] = False
                    elif field == "missing":
                        del row["late"]
                    elif field == "member":
                        detail["unknown"] = 1
                    elif field == "metrics":
                        detail["stress"]["fills"] = True
                    elif field == "trade":
                        detail["trades"][0]["extra"] = 1
                    elif field not in ("spacing", "duplicate", "duplicate_detail", "detail_spacing"):
                        row[field] = dict(status="REVIEW", reasons=["changed"], p={"14": 0.1},
                                          core=int(row["core"]), period=float(row["period"]), unknown=0,
                                          sharpe=False, stress=True, late="0")[field]
                    record[1] = compact(detail).decode()
                    if field == "detail_spacing":
                        record[1] += " "
                    if field == "duplicate_detail":
                        record[1] = '{"id":"changed",' + record[1][1:]
                    row["hash"] = sha(record[1].encode())
                    payload = compact(block)
                    if field == "spacing":
                        payload += b" "
                    if field == "duplicate":
                        payload = payload.replace(b'"core":', b'"core":0,"core":', 1)
                    data = sha(payload).encode() + b"\n" + payload
                    folder = spec["mode"] + field
                    receiver = self.receiver(spec, folder)
                    path = receiver.cache.path(0)
                    with self.assertRaises(DataError):
                        receiver.block(0, data)
                    self.assertFalse(path.exists())
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    with self.assertRaises(DataError):
                        self.receiver(spec, folder)
                    with patch.object(engine, "maxima", side_effect=AssertionError("late rejection")):
                        with self.assertRaisesRegex(DataError, "CHECKPOINT_INVALID"):
                            search(self.home / folder, spec, VERSION, resume=True)
                    self.assertEqual(path.read_bytes(), data)
                    self.assertFalse(list(path.parent.glob("*/summary.json")))

    def test_scenario_repricing_must_match_before_save_and_on_resume(self):
        # The worker produces a consistent report, including both hashes,
        # but charges the base fee again instead of doubling transaction costs.
        self.data.return_value = candles(VALIDATION_END)
        receiver = self.receiver(FIXED)
        original = engine.replay

        def base_fee(prices, weights, tradable, first, fee):
            return original(prices, weights, tradable, first, 10)

        with patch("search.replay", side_effect=base_fee):
            _, messages = run_child(receiver.request())
        first = next(data for kind, data in messages if kind == b"B")
        rows = json.loads(first[65:])[2]
        self.assertTrue(all(row["stress"] == row["edge"] for row, _, _ in rows))
        with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
            receiver.block(0, first)
        self.assertFalse(receiver.cache.path(0).exists())
        self.assertFalse(list(receiver.cache.base.glob("*/summary.json")))
        receiver.cache.store(0, first)
        with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
            self.receiver(FIXED)
        self.assertEqual(receiver.cache.path(0).read_bytes(), first)

    def test_scenario_edges_and_details_are_checked_separately(self):
        spec = dict(EXPLORE, min=20, max=20)
        _, messages = run_child(self.receiver(spec).request())
        first = next(data for kind, data in messages if kind == b"B")
        for field in ("stress", "late", "metrics"):
            for part in ("row", "detail") if field != "metrics" else ("detail",):
                with self.subTest(field=field, part=part):
                    values = json.loads(first[65:])
                    record = values[2][0]
                    if part == "row":
                        record[0][field] += 1.0
                    else:
                        detail = json.loads(record[1])
                        detail[field]["gross_pct"] += 1.0
                        raw = compact(detail)
                        record[1] = raw.decode()
                        record[0]["hash"] = sha(raw)
                    payload = compact(values)
                    data = sha(payload).encode() + b"\n" + payload
                    receiver = self.receiver(spec, field + part)
                    with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
                        receiver.block(0, data)
                    self.assertFalse(receiver.cache.path(0).exists())

    def test_wrong_signal_with_consistent_accounts_is_rejected(self):
        spec = dict(EXPLORE, min=20, max=20)
        receiver = self.receiver(spec)
        with patch("search.strategy", return_value=[0] * len(self.data.return_value["BTC/USDT"])):
            _, messages = run_child(receiver.request())
        first = next(data for kind, data in messages if kind == b"B")
        with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
            receiver.block(0, first)
        self.assertFalse(receiver.cache.path(0).exists())

    def test_validation_window_must_agree_with_daily_returns(self):
        self.data.return_value = candles(VALIDATION_END)
        receiver = self.receiver(FIXED)
        _, frames = run_child(receiver.request())
        first = next(data for kind, data in frames if kind == b"B")
        values = json.loads(first[65:])
        row = values[2][0][0]
        row["windows"][0] += 1.0
        row["wins"] = sum(x > 0 for x in row["windows"])
        payload = compact(values)
        data = sha(payload).encode() + b"\n" + payload
        with self.assertRaisesRegex(DataError, "AUDIT_GRID_REPLY"):
            receiver.block(0, data)
        self.assertFalse(receiver.cache.path(0).exists())

    def test_valid_blocked_events_keep_the_old_position_until_a_fill(self):
        spec = dict(EXPLORE, min=20, max=20)
        bars = self.data.return_value["BTC/USDT"]
        for bar in bars:
            if bar["day_utc"] in ("2019-01-01", "2019-01-02", "2019-01-06"):
                bar["tradable"] = "false"
        receiver = self.receiver(spec)
        digest, frames = run_child(receiver.request())
        receiver.feed(b"".join(packet(*frame) for frame in frames))
        detail = json.loads(receiver.records[0][1])
        self.assertIn("BLOCKED", [t["action"] for t in detail["trades"]])
        self.assertEqual(receiver.publish(), digest)
        self.assertEqual(search(self.home / "other", spec, VERSION), digest)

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
