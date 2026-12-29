"""Paired, candle-level accounting for a previously verified capital stress report."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from math import fsum, isclose
from pathlib import Path
import shutil
import sys

import capital as lab
import capital_stress as stress
from dataset import bounded_bytes, publish, require_id
from search_checkpoint import compact
from search_storage import disk_errors, limit as disk_limit
from vision import DataError, sha


LIMIT = 64 * 1024 * 1024
CASES = ("costs", "dayLater", "dayLaterCosts", "period75", "period125")
EFFECTS = ("priceMove", "fees", "slippage")


class TraceError(ValueError):
    """Fixed public diagnostics only."""


def closes(bars, minutes):
    # time_utc labels the opening boundary. The signal first exists at the
    # closing boundary, including the last training close at month start.
    step = timedelta(minutes=minutes)
    result = []
    previous = None
    for bar in bars:
        value = datetime.fromisoformat(bar["time_utc"].replace("Z", "+00:00"))
        if value.tzinfo != timezone.utc or (previous is not None and value != previous + step):
            raise TraceError("CALENDAR")
        previous = value
        result.append((value + step).isoformat().replace("+00:00", "Z"))
    return result


def require_close(actual, expected):
    if not isclose(actual, expected, rel_tol=1e-11, abs_tol=1e-8):
        raise TraceError("BALANCE_MISMATCH")


def ledger(prices, live, targets, states, times, spec, expected):
    extra = spec["extraBars"]
    delayed = stress.delayed(targets, extra)
    metrics, entries = lab.simulate(prices, live, delayed, 1, spec["feeBps"], spec["slipBps"], audit=True)
    if metrics != {k: v for k, v in expected.items() if k != "deltaPp"}:
        raise TraceError("METRIC_MISMATCH")
    rows = []
    previous_units, previous_cash = 0.0, lab.INITIAL
    for i, entry in enumerate(entries, 1):
        signal = i - 1 - extra
        if entry["targetBps"] != (targets[signal] if signal >= 0 else 0):
            raise TraceError("TARGET_MISMATCH")
        units = entry["quantity"]
        change = units - previous_units
        require_close(entry["cash"], previous_cash - change * entry["fillPrice"] - entry["feePaid"])
        require_close(entry["equity"], entry["cash"] + units * prices[i])
        rows.append(dict(
            decisionCloseUtc=times[signal] if signal >= 0 else None,
            regime=states[signal] if signal >= 0 else None,
            targetBps=entry["targetBps"], action=entry["action"], quantityChange=change,
            fillPrice=entry["fillPrice"], feePaid=entry["feePaid"], slipPaid=entry["slipPaid"],
            quantity=units, cash=entry["cash"], equity=entry["equity"],
        ))
        previous_units, previous_cash = units, entry["cash"]
    return rows


def reconcile(prices, live, times, base, other, expected_delta):
    # Quantity entering a candle earns its price move. A fill at its close
    # affects the next interval. Charges and adverse prices are taken once.
    rows = []
    quantity_gap = equity_gap = 0.0
    for i, (a, b, stamp, tradable) in enumerate(zip(base, other, times[1:], live[1:], strict=True), 1):
        effects = dict(
            priceMove=quantity_gap * (prices[i] - prices[i - 1]),
            fees=a["feePaid"] - b["feePaid"],
            slippage=a["slipPaid"] - b["slipPaid"],
        )
        change = fsum(effects.values())
        gap = b["equity"] - a["equity"]
        require_close(gap, equity_gap + change)
        rows.append(dict(closeUtc=stamp, close=prices[i], tradable=tradable,
                         base=a, scenario=b, **effects, change=change, equityGap=gap))
        quantity_gap = b["quantity"] - a["quantity"]
        equity_gap = gap
    totals = {key: fsum(row[key] for row in rows) for key in EFFECTS}
    require_close(fsum(totals.values()), equity_gap)
    require_close(equity_gap * 100 / lab.INITIAL, expected_delta)
    return rows, totals


def trace_window(fold, train, test, arm, case, specs, reference, minutes):
    if reference["month"] != fold["month"]:
        raise TraceError("MONTH_MISMATCH")
    times = closes([train[-1], *test], minutes)
    training = lab.Signals(train)
    prices, live, states, original = lab.decisions(training, test, fold["selection"], fold["allocation"])
    changed = original
    scale = specs[case]["periodPct"]
    if scale != 100:
        choice, allocation = stress.neighbors(fold, scale)
        _, _, _, changed = lab.decisions(training, test, choice, allocation)
    results = reference["results"]
    a, b = results["base"][arm], results[case][arm]
    base = ledger(prices, live, original[arm], states, times, specs["base"], a)
    other = ledger(prices, live, changed[arm], states, times, specs[case], b)
    rows, totals = reconcile(prices, live, times, base, other, b["deltaPp"])
    largest = max(rows, key=lambda row: abs(row["change"]))
    return dict(
        month=fold["month"], bars=len(rows), initial=lab.INITIAL,
        basePct=a["netPct"], scenarioPct=b["netPct"], deltaPp=b["deltaPp"],
        baseFills=a["fills"], scenarioFills=b["fills"], effects=totals,
        largestChangeUtc=largest["closeUtc"] if largest["change"] else None,
        largestChange=largest["change"], rows=rows,
    )


def trace(root, digest, mark, arm, case):
    if arm not in stress.ARMS or case not in CASES or (arm == "hold" and case.startswith("period")):
        raise TraceError("SCENARIO")
    # Replay the exact L23 report before using the fitted rules. Recheck the
    # original bytes on the separate read, without following a latest pointer.
    verified = stress.run(root, require_id(digest), expected=require_id(mark))["report"]
    raw = bounded_bytes(root / "capital" / "studies" / digest / "report.json", lab.LIMIT, "SOURCE_SIZE")
    if sha(raw) != digest:
        raise TraceError("SOURCE_CHANGED")
    source = json.loads(raw)
    plan = source["plan"]
    bars = lab.load(root, plan["symbol"], plan["snapshot"], plan["frame"])
    windows = stress.windows(bars, plan, source["folds"])
    specs = verified["scenarios"]
    months = [
        trace_window(fold, train, test, arm, case, specs, reference, lab.FRAMES[plan["frame"]])
        for (fold, train, test), reference in zip(windows, verified["windows"], strict=True)
    ]
    n = len(months)
    contributions = {
        key: fsum(month["effects"][key] for month in months) * 100 / (n * lab.INITIAL)
        for key in EFFECTS
    }
    delta = verified["summary"][case][arm]["meanDeltaPp"]
    require_close(fsum(contributions.values()), delta)
    return dict(
        schema="capital-trace-v1", sourceSha256=digest, stressSha256=mark,
        codeSha256=sha(Path(__file__).read_bytes().replace(b"\r\n", b"\n")),
        symbol=plan["symbol"], frame=plan["frame"], arm=arm, scenario=case,
        baseSpec=specs["base"], scenarioSpec=specs[case], accepted=False,
        meanDeltaPp=delta, meanEffectsPp=contributions, windows=months,
    )


def run(root, digest, mark, arm="portfolio", case="dayLater", *, save=False, expected=None):
    if save and expected is not None:
        raise TraceError("MODE")
    folder = root / "capital" / "traces"
    if expected is not None:
        stored = bounded_bytes(folder / require_id(expected) / "trace.json", LIMIT, "TRACE_SIZE")
        if sha(stored) != expected:
            raise TraceError("STORED_MISMATCH")
    report = trace(root, digest, mark, arm, case)
    raw = compact(report)
    if len(raw) > LIMIT:
        raise TraceError("TRACE_SIZE")
    pin = sha(raw)
    status = "CAPITAL_TRACE_COMPUTED"
    if expected is not None:
        if raw != stored:
            raise TraceError("REPLAY_MISMATCH")
        status = "CAPITAL_TRACE_VERIFIED"
    if save:
        path = folder / pin
        if not path.exists():
            reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256)
            if shutil.disk_usage(root).free < reserve + len(raw):
                raise TraceError("DISK_LIMIT")
        publish(path, {"trace.json": raw})
        status = "CAPITAL_TRACE_SAVED"
    summary = [{k: v for k, v in month.items() if k != "rows"} for month in report["windows"]]
    return dict(report, status=status, traceSha256=pin, windows=summary)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("digest", help="Original capital report SHA-256")
    cli.add_argument("stress", help="Saved L23 stress report SHA-256")
    cli.add_argument("--arm", choices=stress.ARMS, default="portfolio")
    cli.add_argument("--scenario", choices=CASES, default="dayLater")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--save", action="store_true", help="Save the complete paired candle ledger")
    mode.add_argument("--expect", help="Reproduce the saved ledger with this SHA-256")
    args = cli.parse_args(argv)
    try:
        with disk_errors():
            result = run(args.root, args.digest, args.stress, args.arm, args.scenario,
                         save=args.save, expected=args.expect)
    except (TraceError, stress.StressError) as err:
        print("CAPITAL_TRACE_FAILED", *err.args, file=sys.stderr)
        return 2
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError) as err:
        code = str(err) if isinstance(err, DataError) and str(err) in ("DISK_LIMIT", "DISK_CONFIG") else "INVALID_INPUT"
        print("CAPITAL_TRACE_FAILED", code, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
