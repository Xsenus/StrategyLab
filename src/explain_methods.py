"""Explain one L32 mean daily excess return from a verified development experiment."""

import argparse
import calendar
from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import numpy as np

from audit_methods import CASES, audit
import compare_methods as methods
from dataset import read_dataset, require_id, verified
from portfolio import INITIAL
from search import compact
from verify_methods import artifact, pinned_manifest, require
from vision import (DAY, HEADER, HOST, LIMIT, NUMBER, START, STOP, DataError,
                    decode_page, endpoint, months, sha)

METRICS = ("edge", "stress", "late")
BEGIN = date(2020, 1, 1)


def physical_lines(data, code):
    # str.splitlines() also treats VT, FF, FS, GS and RS as newlines in ASCII.
    require(not any(c in data for c in (11, 12, 28, 29, 30)), code)


def archive_bytes(path):
    """Read only a bounded regular file at the expected location below the resolved root."""
    try:
        require(path.resolve(strict=True) == path and path.is_file(), "EXPLAIN_ARCHIVE_PATH")
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
    except (OSError, RuntimeError) as error:
        raise DataError("EXPLAIN_ARCHIVE_PATH") from error
    require(len(data) <= LIMIT, "EXPLAIN_ARCHIVE_SIZE")
    return data


def verify_month(root, symbol, month, page, lines, *, validation=False):
    # Derive the filename locally. Never follow a URL, cache index or mutable 'latest'.
    filename = endpoint(symbol, month, validation).rsplit("/", 1)[1]
    digest = require_id(page["sha256"])
    relative = Path("archives") / digest / filename
    path = root / relative
    proof = archive_bytes(path.with_suffix(".zip.CHECKSUM"))
    require(proof.split() == [digest.encode(), filename.encode()], "EXPLAIN_ARCHIVE_PROOF")
    data = archive_bytes(path)
    require(sha(data) == digest, "EXPLAIN_ARCHIVE_DIGEST")
    rows = decode_page(data, filename, month, validation)
    # The importer has checked the single member, its size and ASCII contents.
    # Inspect the same bounded bytes, including days trimmed before the warmup.
    member = filename[:-4] + ".csv"
    with ZipFile(BytesIO(data)) as archive:
        physical_lines(archive.read(member), "EXPLAIN_ARCHIVE_LINES")
    start = max(month, START)
    offset = (start - START).days + 1  # CSV header, then the trimmed first month
    expected = [",".join(("BINANCE", symbol, *row)) for row in rows]
    require(lines[offset:offset + len(rows)] == expected, "EXPLAIN_ARCHIVE_ROWS")
    entry = dict(file=relative.as_posix(), member=member, firstArchiveLine=start.day,
                 firstSourceLine=offset + 1, rows=len(rows))
    # DEMO uses the provider's filename and URL template for import compatibility only.
    if not page.get("demo", False):
        entry["url"] = page["url"]
    return entry


def archive_line(day):
    # Monthly members have no header and contain every UTC day starting with day 1.
    return dict(month=day[:7], line=date.fromisoformat(day).day)


def source(root, version, symbol, bars, *, verify_archives=False, validation=False):
    """Check that the reported physical line numbers identify the original observations."""
    manifest = pinned_manifest(root, version, validation=validation, code="EXPLAIN_SOURCE")
    demo = manifest.get("demo", False)
    item = manifest["series"][symbol]
    folder = Path("snapshots") / require_id(item["id"])
    snapshot = json.loads(verified(root / folder / "manifest.json", item["manifest_sha256"]))
    raw_csv = verified(root / folder / "source.csv", snapshot["source_sha256"])
    physical_lines(raw_csv, "EXPLAIN_SOURCE_LINES")
    lines = raw_csv.decode("ascii").splitlines()
    require(len(lines) == len(bars) + 1 and lines[0] == HEADER, "EXPLAIN_SOURCE")
    fields = HEADER.split(",")
    for line, bar in zip(lines[1:], bars, strict=True):
        values = line.split(",")
        require(len(values) == len(fields), "EXPLAIN_SOURCE")
        for field, raw in zip(fields, values, strict=True):
            if field in ("venue", "symbol", "day_utc"):
                require(raw == bar[field], "EXPLAIN_SOURCE")
            else:
                require(NUMBER.fullmatch(raw) and Decimal(raw) == Decimal(bar[field]), "EXPLAIN_SOURCE")

    archives = {}
    if verify_archives:
        root = root.resolve(strict=True)
    require(isinstance(item["pages"], list) and len(item["pages"]) == len(list(months(validation))),
            "EXPLAIN_ARCHIVE")
    for month, page in zip(months(validation), item["pages"], strict=True):
        first = max(month, START)
        last = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        require(page["first"] == str(first) and page["last"] == str(last)
                and page["url"] == f"https://{HOST}{endpoint(symbol, month, validation)}", "EXPLAIN_ARCHIVE")
        entry = dict(sha256=require_id(page["sha256"]), ingestedUtc=page["ingested_utc"])
        if verify_archives:
            entry.update(verify_month(root, symbol, month, page, lines, validation=validation))
        archives[month.strftime("%Y-%m")] = entry
    result = dict(snapshot=item["id"], manifestSha256=item["manifest_sha256"],
                  file=(folder / "source.csv").as_posix(), sourceSha256=snapshot["source_sha256"],
                  barsSha256=snapshot["bars_sha256"], createdUtc=manifest["created_utc"],
                  publicationUtc=None, author=None, archives=archives)
    if demo:
        result.update(demo=True, author="StrategyLab · DEMO")
    if verify_archives:
        count = sum(entry["rows"] for entry in archives.values())
        require(count == len(bars), "EXPLAIN_ARCHIVE_ROWS")
        result["archiveVerification"] = dict(status="MATCH", months=len(archives), rows=count)
    return result


def account(row, before, bars, i, lag):
    signal = bars[i - lag]
    return dict(signalDay=signal["day_utc"], signalLine=i - lag + 2, signalClose=signal["close"],
                signal=row["signal"], held=row["held"], action=row["action"],
                notional=row["notional"], cost=row["cost"], cash=row["cash"],
                quantity=row["quantity"], equityBefore=before, equity=row["equity"],
                dailyReturn=row["equity"] / before - 1)


def explain_value(bars, idea, benchmarks, metric, day):
    """Rebuild the selected rule and its correct benchmark, even for a one-day query."""
    number = METRICS.index(metric)
    fee, lag = CASES[number]
    targets = methods.strategy(bars, idea["family"], idea["period"])
    if lag == 2:
        targets = [0] + targets[:-1]
    rule = methods.run_case(bars, targets, fee)[1]
    hold = methods.run_case(bars, [1] * len(bars), fee)[1]
    # The delayed case compares against the ordinary one-day 10 bps benchmark.
    ref = benchmarks[0 if fee == 10 else 1]
    require(sha(compact(rule)) == idea["ledgers"][number] and sha(compact(hold)) == ref,
            "EXPLAIN_LEDGER")
    count = (STOP - BEGIN).days
    require(len(rule) == len(hold) == count, "EXPLAIN_WINDOW")
    previous_rule = previous_hold = INITIAL
    deltas, rows = [], []
    for i, (a, b) in enumerate(zip(rule, hold, strict=True), (BEGIN - START).days):
        candle = bars[i]
        require(candle["day_utc"] == str(START + i * DAY), "EXPLAIN_WINDOW")
        portfolio = account(a, previous_rule, bars, i, lag)
        benchmark = account(b, previous_hold, bars, i, 1)
        previous_rule, previous_hold = a["equity"], b["equity"]
        delta = portfolio["dailyReturn"] - benchmark["dailyReturn"]
        deltas.append(delta)
        if day is None or candle["day_utc"] == str(day):
            rows.append(dict(day=candle["day_utc"], sourceLine=i + 2, close=candle["close"],
                             tradable=candle["tradable"] == "true", rule=portfolio, hold=benchmark,
                             excessBps=delta * 10_000, contributionBps=delta * 10_000 / count))
    # Preserve the protocol's reduction order; do not sum rounded display fields.
    value = float(np.mean(deltas) * 10_000)
    require(compact(value) == compact(idea[metric]), "EXPLAIN_VALUE")
    require(len(rows) == (1 if day else count), "EXPLAIN_DAY")
    return dict(metric=metric, valueBps=value, unit="bp/day",
                formula="10000 * mean((rule[t]/rule[t-1]-1) - (hold[t]/hold[t-1]-1))",
                firstDay=str(BEGIN), lastDay=str(STOP - DAY), days=count, initialUsdt=INITIAL,
                feeBps=fee, lagDays=lag, holdLagDays=1, ruleLedgerSha256=idea["ledgers"][number],
                holdLedgerSha256=ref, rows=rows)


def explain(root, version, reports, digest, arm, slot, metric, day=None, *, verify_archives=False):
    require(arm in methods.ARMS and type(slot) is int and 1 <= slot <= 12, "EXPLAIN_SLOT")
    require(metric in METRICS, "EXPLAIN_METRIC")
    require(day is None or type(day) is date and BEGIN <= day < STOP, "EXPLAIN_DAY")
    proof = audit(root, version, reports, digest)
    require(proof["status"] == "MATCH", "EXPLAIN_BLOCKED")
    raw = artifact(reports.resolve() / digest, "primary.json", proof["evidenceSha256"])
    saved = json.loads(raw)
    idea = saved[arm][slot - 1]
    symbol = idea["symbol"]
    bars = read_dataset(root, version, validation=False)[symbol]
    provenance = source(root, version, symbol, bars, verify_archives=verify_archives)
    value = explain_value(bars, idea, saved["benchmarks"][symbol], metric, day)
    if verify_archives:
        for row in value["rows"]:
            row["archive"] = archive_line(row["day"])
            for side in ("rule", "hold"):
                row[side]["signalArchive"] = archive_line(row[side]["signalDay"])
    return dict(scope="development-only", dataset=version, protocol=saved["protocol"],
                **({"demo": True} if provenance.get("demo") else {}),
                summarySha256=digest, evidenceSha256=proof["evidenceSha256"],
                engineSha256=proof["engineSha256"], verifierSha256=proof["verifierSha256"],
                explainerSha256=sha(Path(__file__).read_bytes()), arm=arm, slot=slot,
                rule={k: idea[k] for k in ("id", "symbol", "family", "period", "seed")},
                source=provenance, **value)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--dataset", required=True, help="Pinned development dataset SHA-256")
    cli.add_argument("--reports", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Pinned L32 summary SHA-256")
    cli.add_argument("--arm", choices=methods.ARMS, required=True)
    cli.add_argument("--slot", type=int, required=True, help="One-based position in the arm (1..12)")
    cli.add_argument("--metric", choices=METRICS, required=True)
    cli.add_argument("--day", type=date.fromisoformat, help="Show just one UTC date in 2020")
    cli.add_argument("--verify-archives", action="store_true",
                     help="Require all local monthly ZIPs and checksum files and replay their CSV rows")
    args = cli.parse_args(argv)
    try:
        result = explain(args.root, args.dataset, args.reports, args.sha256,
                         args.arm, args.slot, args.metric, args.day, verify_archives=args.verify_archives)
        print(json.dumps(result, allow_nan=False, sort_keys=True))
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError,
            ImportError, AttributeError, IndexError, subprocess.SubprocessError):
        print("EXPLAIN_INPUT", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
