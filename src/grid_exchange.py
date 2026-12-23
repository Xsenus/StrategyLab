"""Bounded grid results from a read-only worker. File names belong to the host."""

from datetime import date
import json
import struct
import sys

import numpy as np

from dataset import require_id
from search import calculation_key, classify, compact, folds, grid, protocol, report_header
from search_checkpoint import BLOCK, Checkpoints, verify_account
from search_storage import publish_report
from vision import DAY, DataError, SCORE, STOP, VALIDATION_END, sha

HEADER = struct.Struct("!cI")
MAX_FRAME = 8 * 1024 * 1024
MAX_REQUEST = 128 * 1024 * 1024


def require(condition):
    if not condition:
        raise DataError("AUDIT_GRID_REPLY")


def frame(kind, data):
    require(0 < len(data) <= MAX_FRAME)
    sys.stdout.buffer.write(HEADER.pack(kind, len(data)))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def frames(buffer, chunk):
    buffer.extend(chunk)
    while len(buffer) >= HEADER.size:
        kind, size = HEADER.unpack_from(buffer)
        require(0 < size <= MAX_FRAME)
        end = HEADER.size + size
        if len(buffer) < end:
            return
        data = bytes(buffer[HEADER.size:end])
        del buffer[:end]
        yield kind, data


class Sender(Checkpoints):
    """Reuse the ordinary checkpoint encoder without opening any writable files."""

    def __init__(self, spec, version, saved):
        key = calculation_key(spec, version)
        begin, end = interval(spec)
        super().__init__(None, key, grid(spec), (end - begin).days)
        self.saved = {int(i): record for i, record in saved.items()}

    def load(self):
        return self.saved

    def store(self, start, raw):
        frame(b"B", raw)

    def progress(self, value):
        frame(b"P", str(value).encode("ascii"))

    def finish(self, summary, bootstrap):
        if bootstrap is not None:
            frame(b"T", bootstrap)
        frame(b"S", summary)


def interval(spec):
    return (STOP, VALIDATION_END) if spec["mode"] == "validation" else (SCORE, STOP)


def numbers(values, count):
    return type(values) is list and len(values) == count and all(type(x) in (float, int) for x in values)


def check_detail(detail, begin, days):
    # The chart, trade table and CSV exporter need arrays even for a flat
    # portfolio. A matching checksum cannot establish their shape.
    require(all(numbers(detail.get(k), days) for k in ("curve", "hold", "prices")))
    require(isinstance(detail.get("metrics"), dict)
            and type(detail["metrics"].get("invested_pct")) in (float, int))
    trades = detail.get("trades")
    require(type(trades) is list and len(trades) <= days)
    previous = begin - DAY
    for trade in trades:
        require(type(trade) is dict and trade.get("action") in ("BUY", "SELL", "BLOCKED"))
        require(all(type(trade.get(k)) in (int, float) for k in ("close", "quantity", "fee", "cash", "equity")))
        require(type(trade.get("day")) is str and previous.isoformat() < trade["day"] < str(begin + days * DAY))
        try:
            day = date.fromisoformat(trade["day"])
        except ValueError as exc:
            raise DataError("AUDIT_GRID_REPLY") from exc
        require(str(day) == trade["day"] and trade.get("signal") == str(day - DAY))
        previous = day


class Receiver:
    """Only accept the next block, progress or report from this exact request."""

    def __init__(self, root, spec, version, progress, *, series):
        self.series = series
        self.spec = spec
        self.version = require_id(version)
        self.progress = progress
        self.validation = spec["mode"] == "validation"
        self.plan = protocol()
        self.choices = grid(spec)
        self.begin, self.end = interval(spec)
        self.cache = Checkpoints(root / "search", calculation_key(spec, version),
                                 self.choices, (self.end - self.begin).days)
        self.records = self.cache.load()
        for index, record in self.records.items():
            self.check_record(index, record)
        self.buffer = bytearray()
        self.expected = iter(self.sequence(set(self.records)))
        self.bootstrap = None
        self.summary = None

    def request(self):
        data = compact(dict(spec=self.spec, dataset=self.version, saved=self.records))
        require(len(data) <= MAX_REQUEST)
        return data

    def sequence(self, saved):
        count = len(self.choices)
        for i in range(count):
            if i not in saved and ((i + 1) % BLOCK == 0 or i + 1 == count):
                yield b"B", (i // BLOCK) * BLOCK
            yield b"P", 3 + int(85 * (i + 1) / count)
        yield b"P", 95
        if self.validation:
            yield b"T", None
        yield b"S", None

    def feed(self, chunk):
        for kind, data in frames(self.buffer, chunk):
            tag, index = next(self.expected, (None, None))
            require(kind == tag)
            if kind == b"P":
                require(data == str(index).encode("ascii"))
                self.progress(index)
            elif kind == b"B":
                self.block(index, data)
            elif kind == b"T":
                self.bootstrap = data
            else:
                self.check_summary(data)
                self.summary = data

    def check_record(self, index, record):
        row, text, delta = record
        symbol, family, period, core = self.choices[index]
        key = f"{symbol[:3]}-{family}-{period}"
        detail = json.loads(text)
        require(compact(detail) == text.encode() and detail["id"] == key)
        require(row["id"] == key and row["core"] is core and row["symbol"] == symbol
                and row["family"] == family and row["period"] == period
                and row["hash"] == sha(text.encode()) and row["status"] == "EXPLORE"
                and row["reasons"] == [] and "p" not in row)
        check_detail(detail, self.begin, self.cache.days)
        verify_account(row, detail, self.begin, self.cache.days, bars=self.series[symbol],
                       delta=delta, windows=folds() if self.validation else (), code="AUDIT_GRID_REPLY")

    def block(self, start, data):
        require(sha(data[65:]).encode("ascii") + b"\n" == data[:65])
        fields = json.loads(data[65:])
        require(compact(fields) == data[65:] and type(fields[1]) is int)
        records = self.cache.decode(data, start)
        for i, record in enumerate(records, start):
            require(i not in self.records)
            self.check_record(i, record)
            self.records[i] = record
        # Quotas and the shared lock live on the trusted side. A complete block
        # may survive interruption. It is never a published report.
        self.cache.store(start, data)

    def check_summary(self, body):
        require(len(self.records) == len(self.choices))
        header = report_header(self.spec, self.version, self.cache.fingerprint, self.begin, self.end,
                               folds() if self.validation else [])
        if self.validation:
            header["bootstrap"] = sha(self.bootstrap)
        rows = [dict(self.records[i][0]) for i in range(len(self.choices))]
        if self.validation:
            tests = json.loads(self.bootstrap)
            config = self.plan["bootstrap"]
            require(compact(tests) == self.bootstrap and set(tests) == {str(k) for k in config["block_days"]})
            for values in tests.values():
                require(isinstance(values, list) and len(values) == config["resamples"]
                        and all(type(x) in (float, int) for x in values))
            for i, row in enumerate(rows):
                mean = np.mean(self.records[i][2])
                row["p"] = {k: float((1 + np.count_nonzero(np.asarray(v) >= mean)) / (len(v) + 1))
                            for k, v in tests.items()}
                row["status"], row["reasons"] = classify(row)
                require(row["status"] != "INVALID")
        rows.sort(key=lambda r: (not r["core"], -r["edge"], r["turnover"], r["id"]))
        header["rows"] = rows
        require(compact(header) == body)

    def publish(self):
        require(not self.buffer and self.summary is not None and next(self.expected, None) is None)
        files = {"summary.json": self.summary}
        for i, (symbol, family, period, _) in enumerate(self.choices):
            files[f"{symbol[:3]}-{family}-{period}.json"] = self.records[i][1].encode()
        if self.validation:
            files["bootstrap.json"] = self.bootstrap
        digest = sha(self.summary)
        publish_report(self.cache.base / digest, files, blocks=self.cache.blocks)
        return digest
