"""Audit one pinned language study against its preselected random controls."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from dataset import bounded_bytes, read_dataset, require_id
import language_lab as lab
from language_model import BUDGET, STRESSES, key
from research import checked_replay
from search_checkpoint import compact, replay
from strategy_catalog import FAMILIES, strategy
from vision import DataError, SYMBOLS, sha


def pinned(folder, name, digest):
    raw = bounded_bytes(folder / name, lab.size_limit(name), "STUDY_SIZE")
    if sha(raw) != digest or bounded_bytes(folder / "sha256", 64, "STUDY_SIZE") != digest.encode():
        raise DataError("STUDY_DIGEST")
    value = json.loads(raw)
    if not isinstance(value, dict) or compact(value) != raw:
        raise DataError("STUDY_FORMAT")
    return value


def validate_history(excluded):
    # A previous language plan consumes two distinct IDs per pair.
    if not isinstance(excluded, list) or len(excluded) % (2 * BUDGET):
        raise DataError("STUDY_EXCLUSIONS")
    if excluded:
        catalog = {key(s, f, n) for s in SYMBOLS for f in FAMILIES for n in range(5, 121)}
        if excluded != sorted(set(excluded)) or not catalog.issuperset(excluded):
            raise DataError("STUDY_EXCLUSIONS")


def execution(row, bars):
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]
    weights = strategy(bars, row["family"], row["period"])
    metrics, ledger, _, _ = checked_replay(replay, prices, weights, tradable, lab.SPLIT, 10)
    if (metrics["cycles"], metrics["net_pct"], metrics["max_dd_pct"]) != (
        row["cycles"], row["net"], row["dd"]
    ):
        raise DataError("STUDY_EXECUTION")
    buys = sum(r["action"] == "BUY" for r in ledger)
    blocked = sum(r["action"] == "BLOCKED" for r in ledger)
    # As in compare_methods, the final MARK has no opportunity to execute.
    signals = sha(bytes(r["signal"] for r in ledger[:-1]))
    return dict(id=row["id"], signalSha256=signals, buys=buys, blocked=blocked,
                executable=buys > 0 and blocked == 0, review=row["review"])


def summarize(pairs, arm):
    rows = [pair[arm] for pair in pairs]
    signals = {(p["symbol"], p[arm]["signalSha256"]) for p in pairs}
    executable = sum(r["executable"] for r in rows)
    return dict(
        slots=len(rows),
        duplicateIds=len(rows) - len({r["id"] for r in rows}),
        repeatedSignals=len(rows) - len(signals),
        noBuys=sum(r["buys"] == 0 for r in rows),
        blockedIdeas=sum(r["blocked"] > 0 for r in rows),
        executable=executable,
        executableShare=executable / len(rows),
        forReview=sum(r["review"] for r in rows),
    )


def compare(root, day, plan_sha256, report_sha256):
    if date.fromisoformat(day).isoformat() != day:
        raise DataError("STUDY_DAY")
    require_id(plan_sha256)
    require_id(report_sha256)
    base = root / "language"
    plan = pinned(base / "plans" / day, "plan.json", plan_sha256)
    report = pinned(base / "reports" / day, "summary.json", report_sha256)
    if (
        plan["day"] != day or report["day"] != day
        or report["schema"] != "language-study-v1" or report["planHash"] != plan_sha256
        or report["dataset"] != plan["dataset"]
        or len(plan["picks"]) != 2 * BUDGET or len(report["rows"]) != 2 * BUDGET
    ):
        raise DataError("STUDY_IDENTITY")

    validate_history(plan["excluded"])
    # Rebuild the menu, prompts and pair assignments from the recorded answers.
    # Require the original module hashes even when the numeric replay would agree.
    lab.validate_plan(plan)
    series = read_dataset(root, plan["dataset"], validation=False)
    result = lab.evaluate(plan, series)
    if compact(result) != compact(report):
        raise DataError("STUDY_REPLAY_MISMATCH")

    pairs = []
    rows = result["rows"]
    for idea, control in zip(rows[::2], rows[1::2], strict=True):
        symbol = idea["symbol"]
        left = execution(idea, series[symbol])
        right = execution(control, series[symbol])
        pairs.append(dict(
            symbol=symbol, challenge=idea["challenge"], language=left, control=right,
            sameSignals=left["signalSha256"] == right["signalSha256"],
        ))

    # One training and one test run, two neighbors and the three stress runs.
    cases = sum(2 + len(p["neighbors"]) + len(STRESSES) for p in plan["picks"][::2])
    return dict(
        schema="language-pairs-v1", status="REPRODUCED", accepted=False,
        day=day, dataset=plan["dataset"], planSha256=plan_sha256, reportSha256=report_sha256,
        controlType="reserved-random", paidCalls=result["paidCalls"], verifiedRows=len(rows),
        studyCasesPerArm=cases, executionChecksPerArm=len(pairs),
        arms={arm: summarize(pairs, arm) for arm in ("language", "control")},
        pairs=pairs,
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Local development history")
    cli.add_argument("day", metavar="YYYY-MM-DD")
    cli.add_argument("plan_sha256")
    cli.add_argument("report_sha256")
    args = cli.parse_args(argv)
    try:
        result = compare(args.root, args.day, args.plan_sha256, args.report_sha256)
    except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError, AttributeError):
        print("LANGUAGE_COMPARISON_FAILED", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
