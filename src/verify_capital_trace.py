"""Read-only cross-check of one L13 ledger, its L23 metrics and source study."""

import argparse
import calendar
from datetime import datetime, timedelta
from decimal import Context, localcontext
import json
from pathlib import Path
import sys

from capital_reference import Account, Difference, INITIAL, RETURN_LIMIT, ZERO, check, compare, number
from dataset import bounded_bytes, require_id
from vision import sha


FRAMES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}
REGIMES = ("up", "down", "range", "volatile", "unknown")
EFFECTS = ("priceMove", "fees", "slippage")
ARMS = ("portfolio", "genetic", "fixed", "random", "hold")
CASES = ("costs", "dayLater", "dayLaterCosts", "period75", "period125")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def read(folder, name, pin, limit):
    raw = bounded_bytes(folder / require_id(pin) / (name + ".json"), limit, "SIZE")
    check(sha(raw) == pin, "DIGEST", name)
    value = json.loads(raw)
    check(encode(value) == raw, "FORMAT", name)
    return value


def settings(plan, stress, trace):
    arm, case = trace["arm"], trace["scenario"]
    check(arm in ARMS and case in CASES and not (arm == "hold" and case.startswith("period")), "SCENARIO")
    check(plan["schema"] == "capital-regimes-v1" and plan["initial"] == INITIAL and plan["testMonths"] == 3,
          "PLAN")
    check(stress["schema"] == "capital-stress-v1" and trace["schema"] == "capital-trace-v1"
          and stress["accepted"] is False and trace["accepted"] is False, "SCHEMA")
    check(stress["planSha256"] == sha(encode(plan)) and stress["snapshot"] == plan["snapshot"]
          and all(plan[k] == stress[k] == trace[k] for k in ("symbol", "frame")), "SCOPE")
    minutes = FRAMES[plan["frame"]]
    slip = plan["slipBps"]
    check(type(slip) is int and 0 <= slip <= 100 and plan["stressSlipBps"] == 2*slip
          and plan["feeBps"] == 10 and plan["stressBps"] == 20, "COSTS")
    extra = 1440 // minutes if case in ("dayLater", "dayLaterCosts") else 0
    scale = {"period75": 75, "period125": 125}.get(case, 100)
    factor = 2 if case in ("costs", "dayLaterCosts") else 1
    base = dict(extraBars=0, periodPct=100, feeBps=10, slipBps=slip)
    other = dict(extraBars=extra, periodPct=scale, feeBps=10*factor, slipBps=slip*factor)
    for name, key, spec in (("base", "baseSpec", base), (case, "scenarioSpec", other)):
        check(encode(trace[key]) == encode(stress["scenarios"][name]) == encode(spec), "SPEC", name)
    return minutes, arm, case, base, other


def signal(rows, index, side, arm, spec, opening, step, stamp):
    entry = rows[index][side]
    target = entry["targetBps"]
    check(type(target) is int and 0 <= target <= 10000, stamp, side, "targetBps")
    source = index - spec["extraBars"]
    if source < 0:
        check(entry["decisionCloseUtc"] is None and entry["regime"] is None and not target,
              stamp, side, "WARMUP")
    else:
        expected = (opening + source * step).strftime("%Y-%m-%dT%H:%M:%SZ")
        original = rows[source]["base"]
        check(entry["decisionCloseUtc"] == expected, stamp, side, "decisionCloseUtc")
        check(entry["regime"] in REGIMES and entry["regime"] == original["regime"], stamp, side, "regime")
        if arm == "hold" or spec["periodPct"] == 100:
            check(target == (10000 if arm == "hold" else original["targetBps"]), stamp, side, "targetBps")
    return target


def verify_month(opening, fold, reference, window, config):
    minutes, arm, case, base, other = config
    month = opening.strftime("%Y-%m")
    check(fold["month"] == reference["month"] == window["month"] == month, "MONTH", month)
    count = calendar.monthrange(opening.year, opening.month)[1] * 1440 // minutes
    rows = window["rows"]
    check(len(rows) == count == window["bars"] == fold["testBars"] and window["initial"] == INITIAL,
          "LENGTH", month)
    check(sum(r["tradable"] is False for r in rows) == fold["blockedBars"], month, "blockedBars")
    step = timedelta(minutes=minutes)
    a, b = Account(base), Account(other)
    effects = dict.fromkeys(EFFECTS, ZERO)
    previous = ZERO
    peak, peak_utc = ZERO, None
    for i, row in enumerate(rows):
        stamp = (opening + (i + 1) * step).strftime("%Y-%m-%dT%H:%M:%SZ")
        check(row["closeUtc"] == stamp and type(row["tradable"]) is bool, "CALENDAR", stamp)
        price = number(row["close"], stamp, "close")
        check(price > 0, stamp, "close")
        move = (b.units - a.units) * (price - previous)
        previous = price
        for side, account, spec in (("base", a, base), ("scenario", b, other)):
            target = signal(rows, i, side, arm, spec, opening, step, stamp)
            values = account.step(price, row["tradable"], target, i == count - 1)
            check(row[side]["action"] == values.pop("action"), stamp, side, "action")
            for key, value in values.items():
                scale = price if key in ("quantity", "quantityChange") else 1
                compare(row[side], key, value, stamp, side, scale=scale)

        # Compute charges from the two cumulative totals, independently of L13.
        current = dict(priceMove=effects["priceMove"] + move, fees=a.fees - b.fees,
                       slippage=a.slippage - b.slippage)
        for key in EFFECTS:
            compare(row, key, current[key] - effects[key], stamp)
        compare(row, "change", sum(current.values()) - sum(effects.values()), stamp)
        compare(row, "equityGap", b.equity - a.equity, stamp)
        effects = current
        # The stored float breaks ties in the published ordering.
        published = number(row["change"], stamp, "change")
        if abs(published) > abs(peak):
            peak, peak_utc = published, stamp

    check(window["largestChangeUtc"] == peak_utc and number(window["largestChange"], month, "LARGEST") == peak, month, "LARGEST")
    for key in EFFECTS:
        compare(window["effects"], key, effects[key], month)
    errors, nets = [], []
    compare(reference["results"]["base"][arm], "deltaPp", ZERO, month, "base")
    for side, name, account in (("base", "base", a), ("scenario", case, b)):
        metrics = reference["results"][name][arm]
        net, error = account.verify(metrics, count, month, name)
        errors.append(error)
        nets.append(net)
        errors.append(compare(window, side+"Pct", net, month) / 100)
        check(type(window[side+"Fills"]) is int and window[side+"Fills"] == account.fills, month, side+"Fills")
    _, gap = a.verify(fold["results"][arm], count, month, "study")
    errors.append(gap)
    if case == "costs":
        errors.append(compare(fold["results"][arm], "stressPct", nets[1], month, "study") / 100)
    delta = nets[1] - nets[0]
    compare(window, "deltaPp", delta, month)
    compare(reference["results"][case][arm], "deltaPp", delta, month)
    return dict(month=month, pairs=count, baseFills=a.fills, scenarioFills=b.fills,
                basePct=float(nets[0]), scenarioPct=float(nets[1]), maxReturnError=float(max(errors))), effects


def verify(study, stress, trace):
    plan = study["plan"]
    config = settings(plan, stress, trace)
    _, arm, case, _, _ = config
    check(len(study["folds"]) == len(stress["windows"]) == len(trace["windows"]) == 3, "WINDOW_COUNT")
    end = datetime.strptime(plan["through"], "%Y-%m")
    total = dict.fromkeys(EFFECTS, ZERO)
    windows = []
    for i in range(3):
        year, m = divmod(end.year * 12 + end.month - 3 + i, 12)
        opening = datetime(year, m + 1, 1)
        result, effects = verify_month(opening, study["folds"][i], stress["windows"][i], trace["windows"][i], config)
        windows.append(result)
        for key in EFFECTS:
            total[key] += effects[key] * 100 / (3 * INITIAL)
    for key in EFFECTS:
        compare(trace["meanEffectsPp"], key, total[key], "MEAN")
    mean = sum(total.values())
    compare(stress["summary"][case][arm], "meanDeltaPp", mean, "STRESS")
    compare(trace, "meanDeltaPp", mean, "TRACE")
    return dict(status="CAPITAL_REFERENCE_MATCH", accepted=False, frame=plan["frame"], arm=arm,
                scenario=case, pairs=sum(m["pairs"] for m in windows), windows=windows,
                meanDeltaPp=float(mean), maxReturnError=max(m["maxReturnError"] for m in windows),
                returnLimit=float(RETURN_LIMIT))


def run(root, digest, mark, pin):
    folder = root / "capital"
    study = read(folder / "studies", "report", digest, 2 * 1024**2)
    stress = read(folder / "stress", "stress", mark, 512 * 1024)
    trace = read(folder / "traces", "trace", pin, 64 * 1024**2)
    check(stress["sourceSha256"] == trace["sourceSha256"] == digest and trace["stressSha256"] == mark, "SOURCE")
    with localcontext(Context(prec=50)):
        result = verify(study, stress, trace)
    return dict(result, sourceSha256=digest, stressSha256=mark, traceSha256=pin)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("digest")
    cli.add_argument("stress")
    cli.add_argument("trace")
    args = cli.parse_args(argv)
    try:
        result = run(args.root, args.digest, args.stress, args.trace)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except Difference as err:
        print("CAPITAL_REFERENCE_FAILED", *err.args, file=sys.stderr)
        return 2
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError):
        print("CAPITAL_REFERENCE_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
