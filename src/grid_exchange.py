"""Bounded grid results from a read-only worker. File names belong to the host."""

from datetime import date
import json
import struct
import sys

import numpy as np

from dataset import require_id
from indicators import strategy
from search import calculation_key, classify, compact, decisions, folds, grid, maxima, protocol, replay, report_header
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
        for index, record in self.saved.items():
            self.check_record(index, record)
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
                                 self.choices, (self.end - self.begin).days, record_error="AUDIT_GRID_REPLY")
        self.benchmarks = {}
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
        symbol = self.choices[index][0]
        detail = json.loads(text)
        check_detail(detail, self.begin, self.cache.days)
        verify_account(row, detail, self.begin, self.cache.days, bars=self.series[symbol],
                       delta=delta, windows=folds() if self.validation else (), code="AUDIT_GRID_REPLY")
        self.check_scenarios(index, row, detail)

    def check_scenarios(self, index, row, detail):
        # Use the pinned calendar and the requested rule, never the worker's
        # operation dates or rounded chart. A delayed signal can even change
        # which orders are blocked on non-tradable days.
        symbol, family, period, _ = self.choices[index]
        bars = self.series[symbol]
        closes = [bar["close"] for bar in bars]
        prices = list(map(float, closes))
        tradable = [bar["tradable"] == "true" for bar in bars]
        first = len(bars) - self.cache.days
        weights = decisions(closes, family, period, True) if self.validation else strategy(bars, family, period)
        if symbol not in self.benchmarks:
            self.benchmarks[symbol] = {
                fee: replay(prices, [1] * len(bars), tradable, first, fee)[3] for fee in (10, 20)
            }

        metrics, ledger, _, _ = replay(prices, weights, tradable, first, 10)
        require(compact(metrics) == compact(detail["metrics"]))
        expected = [(bars[i]["day_utc"], event["action"]) for i, event in enumerate(ledger, first)
                    if event["action"] in ("BUY", "SELL", "BLOCKED")]
        require(expected == [(trade["day"], trade["action"]) for trade in detail["trades"]])

        for key, targets, fee in (("stress", weights, 20), ("late", [0] + weights[:-1], 10)):
            metrics, _, _, returns = replay(prices, targets, tradable, first, fee)
            require(compact(metrics) == compact(detail[key]))
            excess = returns - self.benchmarks[symbol][fee]
            require(row[key] == float(excess.mean() * 10_000))

    def block(self, start, data):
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
                               folds() if self.validation else [], demo=getattr(self.series, "demo", False))
        if self.validation:
            header["bootstrap"] = sha(self.bootstrap)
        rows = [dict(self.records[i][0]) for i in range(len(self.choices))]
        if self.validation:
            # Rebuild the joint null distribution from the checked, full-precision
            # daily returns, in protocol order (also on a checkpoint-only retry).
            # A matching hash and p-values from the same worker are insufficient.
            config = self.plan["bootstrap"]
            matrix = np.column_stack([self.records[i][2] for i in range(len(rows))])
            tests = {str(k): maxima(matrix, k, config["resamples"], config["seed"])
                     for k in config["block_days"]}
            require(compact({k: v.tolist() for k, v in tests.items()}) == self.bootstrap)
            for i, row in enumerate(rows):
                mean = np.mean(self.records[i][2])
                row["p"] = {k: float((1 + np.count_nonzero(v >= mean)) / (len(v) + 1))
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
