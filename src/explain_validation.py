"""Trace a validation result to its UTC bars and a matching local Git revision, offline."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import numpy as np

from dataset import ROOT, read_dataset, require_id
from explain_methods import METRICS, account, archive_line, source
from portfolio import INITIAL
from search import FIXED, PLAN_SHA, compact, decisions, folds, grid, protocol, replay, search
from verify_methods import artifact, require
from vision import DAY, START, STOP, SYMBOLS, VALIDATION_END, DataError, sha

MODULES = ("search", "search_checkpoint", "portfolio", "dataset", "vision", "lab",
           "lean_sma", "qt_reference", "indicators")
FIRST = (STOP - START).days
DAYS = (VALIDATION_END - STOP).days


@dataclass
class Verified:
    summary: dict
    digest: str
    producer: dict
    series: dict
    sources: dict
    samples: dict
    replay_digest: str


def producer(commit, summary):
    """Read Git objects, never import or check out code from the producer."""
    require(isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit), "TRACE_COMMIT")

    def git(*args):
        try:
            return subprocess.check_output(
                ["git", "--no-replace-objects", "-C", ROOT, *args], timeout=15, stderr=subprocess.PIPE,
                env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0"))
        except (OSError, subprocess.SubprocessError) as error:
            raise DataError("TRACE_COMMIT") from error

    require(git("cat-file", "-t", commit).strip() == b"commit", "TRACE_COMMIT")
    shallow = git("rev-parse", "--is-shallow-repository").strip() != b"false"
    files, code = {}, {}
    for name in (*MODULES, "protocol"):
        path = "protocol/search-v1.json" if name == "protocol" else f"src/{name}.py"
        digest = sha(git("cat-file", "blob", f"{commit}:{path}"))
        if name == "protocol":
            require(digest == PLAN_SHA, "PROTOCOL_CHANGED")
        else:
            code[name] = digest
        change = None
        if not shallow:
            rev, author, when = git("log", "-1", "--no-show-signature", "--format=%H%x00%an%x00%aI",
                                    commit, "--", path).decode("utf-8").rstrip("\r\n").split("\0")
            change = dict(commit=rev, author=author, authoredAt=when)
        files[path] = dict(sha256=digest, lastChange=change)
    key = dict(spec=FIXED, previous=[], version=summary["dataset"], protocol=PLAN_SHA,
               code=code, numpy=np.__version__, python=sys.version.split()[0])
    require(sha(compact(key)) == summary["fingerprint"], "TRACE_PRODUCER")
    return dict(revision=commit, fingerprint=summary["fingerprint"], files=files, shallow=shallow,
                python=key["python"], numpy=key["numpy"])


def stage(data, target, version):
    """Only copy the two pinned series. Neither cache indexes nor other versions are consulted."""
    def take(name, digest):
        path = data / name
        require(path.resolve(strict=True) == path and path.is_file(), "TRACE_PATH")
        raw = artifact(data, name, digest)
        copy = target / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(raw)
        return raw

    folder = Path("versions") / version
    manifest = json.loads(take(folder / "manifest.json", version))
    require(manifest["profile"] == "vision-spot/validation-2021-2023/v1"
            and set(manifest["series"]) == set(SYMBOLS), "TRACE_DATASET")
    take(folder / "quality.json", manifest["quality_sha256"])
    for symbol in SYMBOLS:
        item = manifest["series"][symbol]
        folder = Path("snapshots") / require_id(item["id"])
        meta = json.loads(take(folder / "manifest.json", item["manifest_sha256"]))
        take(folder / "source.csv", meta["source_sha256"])
        take(folder / "bars.csv", meta["bars_sha256"])


def utc(value):
    instant = datetime.fromisoformat(value)
    require(instant.utcoffset() == timedelta(0), "TRACE_TIME")
    return instant


def choices():
    return {f"{symbol[:3]}-{family}-{period}": (symbol, family, period, core)
            for symbol, family, period, core in grid(FIXED)}


def verify(root, version, digest, commit):
    protocol()
    folder = root.resolve(strict=True) / "search" / require_id(digest)
    raw = artifact(folder, "summary.json", digest)
    summary = json.loads(raw)
    require(summary["dataset"] == require_id(version), "TRACE_DATASET")
    require(compact(summary) == raw and summary["protocol"] == PLAN_SHA and summary["spec"] == FIXED
            and summary["first"] == str(STOP) and summary["last"] == str(VALIDATION_END - DAY)
            and summary["days"] == DAYS and summary["capital"] == INITIAL, "TRACE_HEADER")
    origin = producer(commit, summary)
    expected = choices()
    rows = {r["id"]: r for r in summary["rows"]}
    require(len(rows) == len(summary["rows"]) == len(expected) and rows.keys() == expected.keys(), "TRACE_RULES")
    members = {key + ".json": rows[key]["hash"] for key in expected}
    members["bootstrap.json"] = summary["bootstrap"]
    for name, pin in members.items():
        artifact(folder, name, pin)

    data = root.resolve(strict=True) / "validation"
    with tempfile.TemporaryDirectory() as work:
        temporary = Path(work).resolve()
        stage(data, temporary / "validation", version)
        bars = read_dataset(temporary / "validation", version, validation=True)
        sources = {}
        for symbol in SYMBOLS:
            info = source(data, version, symbol, bars[symbol], verify_archives=True, validation=True)
            created = utc(info["createdUtc"])
            for page in info["archives"].values():
                require(utc(page["ingestedUtc"]) <= created, "TRACE_TIME")
            sources[symbol] = info

        # A newer verifier can have a different source fingerprint. Check the
        # original separately above. No other header or calculated field may differ.
        fresh = search(temporary, FIXED, version)
        rebuilt = temporary / "search" / fresh
        replayed = json.loads(artifact(rebuilt, "summary.json", fresh))
        require(compact(dict(replayed, fingerprint=summary["fingerprint"])) == raw, "TRACE_REPLAY")
        for name, pin in members.items():
            require(artifact(folder, name, pin) == artifact(rebuilt, name, pin), "TRACE_REPLAY")
        samples = json.loads(artifact(rebuilt, "bootstrap.json", summary["bootstrap"]))
    return Verified(summary, digest, origin, bars, sources, samples, fresh)


def check_selection(rule, metric, day):
    require(rule in choices(), "TRACE_RULE")
    require(metric in METRICS, "EXPLAIN_METRIC")
    require(day is None or type(day) is date and STOP <= day < VALIDATION_END, "EXPLAIN_DAY")


def availability(day):
    return str(date.fromisoformat(day) + DAY) + "T00:00:00Z"


def operands(bars, position, family, period, signal):
    # Rebuild the comparison directly, without rounding prices or a moving average.
    start = position - period + int(family == "sma")
    require(start >= 0 and family in ("sma", "momentum"), "TRACE_SIGNAL")
    with localcontext() as ctx:
        ctx.prec = 34
        left = Decimal(bars[position]["close"])
        if family == "sma":
            left *= period
            right = sum(Decimal(b["close"]) for b in bars[start:position + 1])
        else:
            right = Decimal(bars[start]["close"])
        require(int(left > right) == signal, "TRACE_SIGNAL")
    first = bars[start]["day_utc"]
    return dict(first=first, sourceLine=start + 2, archive=archive_line(first),
                left=str(left), comparison=">", right=str(right))


def explain(verified, rule, metric, day=None):
    check_selection(rule, metric, day)
    symbol, family, period, _ = choices()[rule]
    bars = verified.series[symbol]
    saved = next(r for r in verified.summary["rows"] if r["id"] == rule)
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]
    weights = decisions([b["close"] for b in bars], family, period, True)
    lag = 2 if metric == "late" else 1
    fee = 20 if metric == "stress" else 10
    targets = [0] + weights[:-1] if lag == 2 else weights
    stats, ledger, _, returns = replay(prices, targets, tradable, FIRST, fee)
    benchmark, hold, _, baseline = replay(prices, [1] * len(bars), tradable, FIRST, fee)
    excess = returns - baseline
    require(len(excess) == DAYS and float(excess.mean() * 10_000) == saved[metric], "EXPLAIN_VALUE")
    previous = reference = INITIAL
    rows = []
    for i, (entry, other) in enumerate(zip(ledger, hold, strict=True), FIRST):
        bar = bars[i]
        if day is None or bar["day_utc"] == str(day):
            a = account(entry, previous, bars, i, lag)
            b = account(other, reference, bars, i, 1)
            for side in (a, b):
                side["signalArchive"] = archive_line(side["signalDay"])
                side["assumedSignalAvailableUtc"] = availability(side["signalDay"])
            a["comparison"] = operands(bars, i - lag, family, period, a["signal"])
            delta = a["dailyReturn"] - b["dailyReturn"]
            require(delta == excess[i - FIRST], "EXPLAIN_VALUE")
            rows.append(dict(day=bar["day_utc"], archive=archive_line(bar["day_utc"]), sourceLine=i + 2,
                             assumedAvailableUtc=availability(bar["day_utc"]), close=bar["close"],
                             tradable=tradable[i], rule=a, hold=b,
                             excessBps=delta * 10_000, contributionBps=delta * 10_000 / DAYS))
        previous, reference = entry["equity"], other["equity"]

    # All p-values and classifications refer to the unrounded BASE excess,
    # including when the selected daily account is the stress or delayed case.
    if metric != "edge":
        returns = replay(prices, weights, tradable, FIRST, 10)[3]
        baseline = replay(prices, [1] * len(bars), tradable, FIRST, 10)[3]
    primary = returns - baseline
    threshold = primary.mean()
    adjusted = {}
    for length, values in verified.samples.items():
        count = int(np.count_nonzero(np.asarray(values) >= threshold))
        p = (1 + count) / (1 + len(values))
        require(p == saved["p"][length], "EXPLAIN_VALUE")
        adjusted[length] = dict(atLeast=count, samples=len(values), p=p)
    windows = []
    for i, (start, begin, end) in enumerate(folds()):
        value = float(primary[(begin - STOP).days:(end - STOP).days].mean() * 10_000)
        require(value == saved["windows"][i], "EXPLAIN_VALUE")
        windows.append(dict(trainFrom=str(start), first=str(begin), last=str(end - DAY), edgeBps=value))
    return dict(scope="validation-2021-2023", explainerSha256=sha(Path(__file__).read_bytes()),
                **({"demo": True} if verified.sources[symbol].get("demo") else {}),
                dataset=verified.summary["dataset"], protocol=PLAN_SHA,
                summarySha256=verified.digest, producer=verified.producer, replaySha256=verified.replay_digest,
                checked=dict(archives=sum(len(s["archives"]) for s in verified.sources.values()),
                             rows=sum(map(len, verified.series.values())), variants=len(verified.summary["rows"]),
                             files=2 + len(verified.summary["rows"])),
                source=verified.sources[symbol], rule=saved, metric=metric, valueBps=saved[metric],
                formula="10000 * mean((rule[t]/rule[t-1]-1) - (hold[t]/hold[t-1]-1))",
                unit="bp/day", feeBps=fee, lagDays=lag, holdLagDays=1, initialUsdt=INITIAL,
                firstDay=str(STOP), lastDay=str(VALIDATION_END - DAY), days=DAYS,
                metrics=stats, benchmark=benchmark, rows=rows, folds=windows, adjusted=adjusted,
                adjustedMetric="edge", adjustedFormula="(1 + atLeast) / (1 + samples)",
                bootstrapSha256=verified.summary["bootstrap"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Contains search/ and validation/")
    parser.add_argument("--dataset", required=True, help="Pinned validation manifest SHA-256")
    parser.add_argument("--sha256", required=True, help="Pinned summary SHA-256")
    parser.add_argument("--commit", required=True, help="Full SHA of the producer in the local repository")
    parser.add_argument("--rule", required=True)
    parser.add_argument("--metric", choices=METRICS, required=True)
    parser.add_argument("--day", type=date.fromisoformat, help="Restrict output to one UTC date, not verification")
    args = parser.parse_args(argv)
    try:
        check_selection(args.rule, args.metric, args.day)
        checked = verify(args.root, args.dataset, args.sha256, args.commit)
        print(json.dumps(explain(checked, args.rule, args.metric, args.day), sort_keys=True, allow_nan=False))
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError,
            ImportError, AttributeError, IndexError, StopIteration, subprocess.SubprocessError):
        print("TRACE_INPUT", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
