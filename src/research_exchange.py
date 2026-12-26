"""Bounded research messages between the trusted host and two read-only workers."""

from datetime import date
import json
import random

from dataset import require_id
from grid_exchange import check_detail, frame, frames
from night_verifier import receipt
from research import BUDGET, NIGHT, TEST, calibration_ideas, candidate_pool, select_candidates
from search import PLAN_SHA, calculation_key, compact, data_credit, research_sources
from search_storage import publish_report
from vision import DataError, STOP, sha

METRICS = ("edge", "stress", "late", "dd", "holdDD", "cycles")
CRITIQUE = ("id", "symbol", "family", "period", "net") + METRICS
MAX_CALL = 64 * 1024


def require(condition):
    if not condition:
        raise DataError("AUDIT_RESEARCH_EXCHANGE")


def parse(raw):
    value = json.loads(raw)
    require(compact(value) == raw)
    return value


class Task:
    """No file names, commands, seed or budget are supplied by the worker to the host."""

    def __init__(self, series, enabled, reply):
        self.series = series
        self.enabled = enabled
        self.reply = reply

    def model(self):
        return self if self.enabled else None

    def propose(self, pool, training, seed, budget):
        frame(b"A", compact([sha(compact(pool)), training]))
        return self.reply()

    def critique(self, row, daily, seed):
        frame(b"C", compact([{k: row[k] for k in CRITIQUE}, daily]))
        return self.reply()

    def progress(self, n):
        frame(b"P", str(n).encode("ascii"))

    def finish(self, report, details):
        frame(b"R", compact([report, [details[row["id"] + ".json"].decode() for row in report["rows"]]]))


def metric_row(row, idea, critique=False):
    metrics = METRICS + (("net",) if critique else ())
    require(set(row) == set(idea).union(metrics) and type(row["period"]) is int)
    require(all(row[k] == v for k, v in idea.items()))
    require(all(type(row[k]) in (int, float) and abs(row[k]) <= 1e12 for k in metrics))
    require(type(row["cycles"]) is int and row["cycles"] >= 0 and
            0 <= row["dd"] <= 100 and 0 <= row["holdDD"] <= 100)


class Plan:
    demo = False

    def __init__(self, spec, version, previous, enabled):
        require(type(spec) is dict and "day" in spec and compact(spec) == compact(dict(NIGHT, day=spec["day"])))
        day = date.fromisoformat(spec["day"])
        require(day.isoformat() == spec["day"])
        self.seed = day.toordinal()
        self.version = require_id(version)
        self.spec = spec
        self.enabled = enabled
        self.calibration = calibration_ideas(self.seed)
        pool = candidate_pool()
        require(type(previous) is list and set(previous) <= {row["id"] for row in pool})
        self.previous = sorted(set(previous))
        used = set(previous).union(row["id"] for row in self.calibration)
        self.available = {idea["id"]: idea for idea in pool if idea["id"] not in used}
        if len(self.available) < 2 * BUDGET:
            raise DataError("POOL_EXHAUSTED")

    def sequence(self, verifying):
        count = BUDGET * (2 if self.enabled else 1)
        if not verifying:
            total = len(self.calibration)
            for i in range(1, total + 1):
                yield b"P", 2 + int(65 * i / total)
        if self.enabled:
            yield b"A", None
        for i in range(count):
            if self.enabled:
                yield b"C", i
            if not verifying:
                yield b"P", 68 + int(25 * (i + 1) / count)
        if verifying:
            yield b"V", None
        else:
            yield b"P", 95
            yield b"R", None

    def publish(self, root, primary, verifier):
        require(primary.plan is self and verifier.plan is self and not primary.verifying and verifier.verifying)
        primary.complete()
        verifier.complete()
        report, details = primary.result
        require(primary.calls == verifier.calls and receipt(report, details) == verifier.result)
        sources = research_sources(self.enabled, False) + [
            "model_windows", "worker_windows", "grid_exchange", "grid_windows",
            "research_exchange", "research_windows", "research_entry",
        ]
        fingerprint = calculation_key(self.spec, self.version, self.previous, sources)
        body = compact(dict(report, fingerprint=fingerprint))
        digest = sha(body)
        publish_report(root / "search" / digest, {**details, "summary.json": body})
        return digest


class Receiver:
    """A fresh session for each role. No primary result is an input to verification."""

    def __init__(self, plan, verifying, model, reply, progress):
        self.plan = plan
        self.verifying = verifying
        self.expected = plan.sequence(verifying)
        self.model = model
        self.reply = reply
        self.progress = progress
        self.buffer = bytearray()
        self.calls = []
        self.result = None
        if not plan.enabled:
            self.ids = random.Random(plan.seed).sample(list(plan.available), BUDGET)

    def complete(self):
        require(not self.buffer and self.result is not None and next(self.expected, None) is None)

    def feed(self, chunk):
        for kind, body in frames(self.buffer, chunk):
            tag, index = next(self.expected, (None, None))
            require(kind == tag)
            if kind == b"P":
                require(body == str(index).encode("ascii"))
                self.progress(index)
            elif kind in (b"A", b"C"):
                require(len(body) <= MAX_CALL)
                request = parse(body)
                require(type(request) is list and len(request) == 2)
                response = compact(self.call(index, *request))
                require(len(response) <= MAX_CALL)
                self.calls.append((sha(body), sha(response)))
                self.reply(len(self.calls), response)
            elif kind == b"V":
                require(len(body) <= MAX_CALL)
                self.result = body
            else:
                envelope = parse(body)
                require(type(envelope) is list and len(envelope) == 2)
                self.result = self.report(*envelope)

    def call(self, index, first, second):
        plan = self.plan
        if index is None:
            pool = list(plan.available.values())
            require(first == sha(compact(pool)) and type(second) is list and len(second) == len(plan.calibration))
            for row, idea in zip(second, plan.calibration):
                metric_row(row, idea)
            picks, enabled = select_candidates(pool, second, plan.seed, model_factory=lambda: self.model)
            require(enabled)
            self.ids = [p["id"] for p in picks]
            return picks
        metric_row(first, plan.available[self.ids[index]], critique=True)
        require(type(second) is list and len(second) == (STOP - TEST).days)
        require(all(type(x) in (float, int) for x in second))
        return self.model.critique(first, second, plan.seed)

    def report(self, report, texts):
        plan = self.plan
        require(report["source"] == data_credit(plan.demo))
        require("fingerprint" not in report and report["dataset"] == plan.version and report["protocol"] == PLAN_SHA)
        require(compact(report["spec"]) == compact(plan.spec))
        study = report["research"]
        require(study["model"] is plan.enabled and study["previous"] == plan.previous and study["seed"] == plan.seed)
        rows = report["rows"]
        require(type(rows) is list and type(texts) is list and len(rows) == len(texts) == len(self.ids))
        require({row["id"] for row in rows} == set(self.ids))
        details = {}
        for row, text in zip(rows, texts):
            idea = plan.available[row["id"]]
            require(all(row[k] == v for k, v in idea.items()))
            raw = text.encode()
            detail = parse(raw)
            require(sha(raw) == row["hash"] and detail["id"] == idea["id"])
            check_detail(detail, TEST, (STOP - TEST).days)
            details[idea["id"] + ".json"] = raw
        return report, details
