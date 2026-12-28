"""Offline sensitivity analysis of a verified capital study. No new selection."""

import argparse
import calendar
import json
from pathlib import Path
import shutil
import sys

import capital as lab
from dataset import bounded_bytes, publish, require_id
from search_checkpoint import compact
from search_storage import disk_errors, limit as disk_limit
from vision import DataError, sha


SCHEMA = "capital-stress-v1"
LIMIT = 512 * 1024
ARMS = ("portfolio", "genetic", "fixed", "random", "hold")


class StressError(ValueError):
    """Only public reasons and fixed labels may be printed."""


def period(n, scale):
    # Round halves up, then restrict to the original signal domain.
    return max(5, min(120, (n * scale + 50) // 100))


def shifted(gene, scale):
    return [gene[0], period(gene[1], scale), *gene[2:]]


def neighbors(fold, scale):
    choice = {name: shifted(fold["selection"][name], scale) for name in ("winner", "randomWinner")}
    # Retain cash, membership and weights, without carrying forward training
    # scores as if they were measured for the neighboring parameters.
    allocation = {}
    for state, group in fold["allocation"].items():
        members = [
            dict(candidate=shifted(m["candidate"], scale), weightBps=m["weightBps"])
            for m in group["members"]
        ]
        allocation[state] = dict(cashBps=group["cashBps"], members=members)
    return choice, allocation


def scenarios(plan):
    day = 1440 // lab.FRAMES[plan["frame"]]

    def case(extra=0, scale=100, stress=False):
        return dict(
            extraBars=extra, periodPct=scale,
            feeBps=plan["stressBps" if stress else "feeBps"],
            slipBps=plan["stressSlipBps" if stress else "slipBps"],
        )

    return dict(base=case(), costs=case(stress=True), dayLater=case(day),
                dayLaterCosts=case(day, stress=True), period75=case(scale=75),
                period125=case(scale=125))


def delayed(targets, extra):
    # The simulator already executes the previous close. Add exactly one
    # calendar day, without wrapping the tail or shifting the price grid.
    if not 0 <= extra < len(targets):
        raise StressError("DELAY_RANGE")
    return [0] * extra + targets[:len(targets) - extra]


def windows(bars, plan, folds):
    grid = lab.months(plan["symbol"], plan["start"], plan["through"])
    train = plan["trainMonths"]
    if len(folds) != plan["testMonths"] or len(grid) != train + len(folds):
        raise StressError("WINDOW_COUNT")
    offsets = [0]
    day = 1440 // lab.FRAMES[plan["frame"]]
    for month in grid:
        days = calendar.monthrange(*map(int, month.split("-")))[1]
        offsets.append(offsets[-1] + days * day)
    if len(bars) != offsets[-1] or any(
        bars[i]["time_utc"] != month + "-01T00:00:00Z" for i, month in zip(offsets[:-1], grid, strict=True)
    ):
        raise StressError("CALENDAR")
    for i, fold in enumerate(folds):
        j = i + train
        if (fold["month"] != grid[j] or fold["trainStart"] != grid[i]
                or fold["trainBars"] != offsets[j] - offsets[i]
                or fold["testBars"] != offsets[j + 1] - offsets[j]):
            raise StressError("WINDOW_SCOPE")
    for i, fold in enumerate(folds):
        j = i + train
        yield fold, bars[offsets[i]:offsets[j]], bars[offsets[j]:offsets[j + 1]]


def check_reference(case, arm, metrics, saved):
    if case == "base" and any(saved[key] != value for key, value in metrics.items()):
        raise StressError("REFERENCE_MISMATCH", arm, case)
    if case == "costs" and metrics["netPct"] != saved["stressPct"]:
        raise StressError("REFERENCE_MISMATCH", arm, case)


def assess(fold, train, test, cases):
    training = lab.Signals(train)
    prices, tradable, _, original = lab.decisions(training, test, fold["selection"], fold["allocation"])
    result, cache = {}, {}
    reference_runs = checks = 0
    for name, spec in cases.items():
        scale = spec["periodPct"]
        arms = original
        if scale != 100:
            choice, allocation = neighbors(fold, scale)
            _, _, _, arms = lab.decisions(training, test, choice, allocation)
        results = {}
        for arm in ARMS:
            if scale != 100 and arm == "hold":
                continue  # passive holding has no adjustable signal period
            checks += 1
            targets = delayed(arms[arm], spec["extraBars"])
            fee, slip = spec["feeBps"], spec["slipBps"]
            # The final close only marks the position. The last two targets
            # cannot execute. Earlier blocked attempts still affect counts.
            key = fee, slip, tuple(targets[:-2])
            if key not in cache:
                cache[key], _ = lab.simulate(prices, tradable, targets, 1, fee, slip, audit=True)
            metrics = cache[key]
            if name in ("base", "costs"):
                check_reference(name, arm, metrics, fold["results"][arm])
            results[arm] = dict(metrics, deltaPp=metrics["netPct"] - fold["results"][arm]["netPct"])
        result[name] = results
        if name == "costs":
            reference_runs = len(cache)
    periods_used = sorted({gene[1] for gene in (
        fold["selection"]["winner"], fold["selection"]["randomWinner"], *lab.members(fold["allocation"])
    )})
    return dict(
        month=fold["month"], noAllocation=fold["noAllocation"],
        periods=[dict(base=n, period75=period(n, 75), period125=period(n, 125))
                 for n in periods_used],
        checks=checks, simulations=len(cache), additionalSimulations=len(cache) - reference_runs, results=result,
    )


def summarize(rows, name, arm):
    metrics = [row["results"][name][arm] for row in rows]
    returns = [m["netPct"] for m in metrics]
    positive = [v for v in returns if v > 0]
    return dict(
        meanPct=sum(returns) / len(rows), worstPct=min(returns), worstDdPct=max(m["ddPct"] for m in metrics),
        meanDeltaPp=sum(m["deltaPp"] for m in metrics) / len(rows),
        idleMonths=sum(m["fills"] == 0 for m in metrics), positiveMonths=len(positive),
        worseMonths=sum(m["deltaPp"] < 0 for m in metrics),
        largestPositiveSharePct=100 * max(positive) / sum(positive) if positive else None,
    )


def analyze(root, digest):
    source = lab.replay(root, require_id(digest))
    plan = source["plan"]
    bars = lab.load(root, plan["symbol"], plan["snapshot"], plan["frame"])
    cases = scenarios(plan)
    rows = [assess(fold, train, test, cases) for fold, train, test in windows(bars, plan, source["folds"])]
    checks = sum(row["checks"] for row in rows)
    simulations = sum(row["simulations"] for row in rows)
    return dict(
        schema=SCHEMA, accepted=False, sourceSha256=digest, planSha256=sha(compact(plan)),
        codeSha256=sha(Path(__file__).read_bytes().replace(b"\r\n", b"\n")),
        symbol=plan["symbol"], frame=plan["frame"], snapshot=plan["snapshot"],
        scenarios=cases, windows=rows, checks=checks, simulations=simulations,
        reused=checks - simulations, additionalSimulations=sum(row["additionalSimulations"] for row in rows),
        summary={name: {arm: summarize(rows, name, arm) for arm in rows[0]["results"][name]} for name in cases},
    )


def run(root, digest, *, save=False, expected=None):
    if save and expected is not None:
        raise StressError("MODE")
    folder = root / "capital" / "stress"
    if expected is not None:
        stored = bounded_bytes(folder / require_id(expected) / "stress.json", LIMIT, "STRESS_SIZE")
        if sha(stored) != expected or json.loads(stored)["sourceSha256"] != require_id(digest):
            raise StressError("STORED_MISMATCH")
    report = analyze(root, digest)
    raw = compact(report)
    if len(raw) > LIMIT:
        raise StressError("STRESS_SIZE")
    pin = sha(raw)
    status = "CAPITAL_STRESS_COMPUTED"
    if expected is not None:
        if raw != stored:
            raise StressError("REPLAY_MISMATCH")
        status = "CAPITAL_STRESS_VERIFIED"
    if save:
        path = folder / pin
        if not path.exists():
            reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256)
            if shutil.disk_usage(root).free < reserve + len(raw):
                raise StressError("DISK_LIMIT")
        publish(path, {"stress.json": raw})
        status = "CAPITAL_STRESS_SAVED"
    return dict(status=status, stressSha256=pin, report=report)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("digest", help="SHA-256 of the original capital report")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--save", action="store_true", help="Save a separate immutable stress report")
    mode.add_argument("--expect", help="Reproduce the saved stress report with this SHA-256")
    args = cli.parse_args(argv)
    try:
        with disk_errors():
            result = run(args.root, args.digest, save=args.save, expected=args.expect)
    except StressError as err:
        print("CAPITAL_STRESS_FAILED", *err.args, file=sys.stderr)
        return 2
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError) as err:
        code = str(err) if isinstance(err, DataError) and str(err) in ("DISK_LIMIT", "DISK_CONFIG") else "INVALID_INPUT"
        print("CAPITAL_STRESS_FAILED", code, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
