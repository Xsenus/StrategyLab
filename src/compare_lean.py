"""Compare every day in a pinned LEAN report against StrategyLab's Python ledger."""

import argparse
import json
import sys
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path

from dataset import ROOT, publish, read_dataset, require_id, verified
from history import default_root
from lean_replay import rules_for
from portfolio import simulate
from search import decisions
from vision import SCORE, START, STOP, SYMBOLS, DataError, encode, sha

TOLERANCE = Decimal("0.01")  # USDT, including the marked value of a quantity discrepancy
CASH_FLOOR = Decimal("-0.00000001")  # Same residual allowed by the LEAN adapter.


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise DataError("LEAN_DUPLICATE")
    return result


def amount(value):
    if type(value) not in (int, float, Decimal):
        raise DataError("LEAN_NUMERIC")
    number = Decimal(str(value))
    if not number.is_finite():
        raise DataError("LEAN_NUMERIC")
    return number


def fits_decimal(value):
    """Can System.Decimal represent this finite value without rounding?"""
    if not value:
        return True
    _, digits, power = value.as_tuple()
    end = len(digits)
    # Extra fractional zeros change the spelling, not the required scale.
    while power < 0 and digits[end - 1] == 0:
        power += 1
        end -= 1
    if power < -28 or end + max(power, 0) > 29:
        return False
    return Decimal((0, digits[:end], max(power, 0))) < 2**96


def differences(expected, actual, price):
    changed = [key for key in ("day", "signalDay", "signal", "action")
               if type(actual[key]) is not type(expected[key]) or actual[key] != expected[key]]
    precision_loss = actual.get("smaPrecisionLoss", False)
    if type(precision_loss) is not bool:
        raise DataError("LEAN_NUMERIC")
    if precision_loss:
        changed.append("smaPrecisionLoss")
    with localcontext() as ctx:
        ctx.prec = 96
        close = amount(Decimal(str(price)))
        if close <= 0:
            raise DataError("LEAN_NUMERIC")
        for key in ("cost", "cash", "quantity", "equity"):
            reference, observed = amount(expected[key]), amount(actual[key])
            # Rounding cannot create or erase a fee or a position. A small
            # negative cash residual is possible after a full allocation.
            if not fits_decimal(observed):
                changed.append(key)
                continue
            if key == "cash":
                invalid = observed < CASH_FLOOR or (reference > 0 and observed <= 0)
            else:
                invalid = observed < 0 or (reference == 0) != (observed == 0)
            delta = abs(reference - observed)
            if key == "quantity":
                delta *= close
            if invalid or delta > TOLERANCE:
                changed.append(key)
    return changed


def lean_product(x, y):
    """Round one System.Decimal multiplication from the original product."""
    value = x * y
    # Keep the largest scale fitting a 96-bit coefficient, at most 28 places.
    # Rounding an already reduced coefficient could introduce a second tie.
    for scale in range(max(0, min(28, -value.as_tuple().exponent)), -1, -1):
        coefficient = value.scaleb(scale).to_integral_value(rounding=ROUND_HALF_EVEN)
        if abs(coefficient) < 2**96:
            return coefficient.scaleb(-scale)
    raise DataError("LEAN_NUMERIC")


def ledger_fee(row, previous, close, bps):
    # The adapter is all-in/all-out. The sale uses the asset balance
    # immediately before execution, never the closing zero position.
    with localcontext(Context(prec=96)):
        quantity = amount(row["quantity"] if row["action"] == "BUY" else previous)
        notional = lean_product(abs(quantity), Decimal(str(close)))
        return lean_product(notional, Decimal(bps) / 10_000)


def reconcile(symbol, bars, validation, scenarios):
    first = ((STOP if validation else SCORE) - START).days
    rules = rules_for(symbol, validation)
    supplied = [case["rule"] for case in scenarios]
    if (supplied != rules or any(type(r["period"]) is not int or type(r["bps"]) is not int
                                 for r in supplied)):
        raise DataError("LEAN_RULES")
    closes = [b["close"] for b in bars]
    prices = [float(p) for p in closes]
    tradable = [b["tradable"] == "true" for b in bars]
    cases = []
    for case in scenarios:
        rule = case["rule"]
        targets = decisions(closes, rule["family"], rule["period"], validation)
        _, ledger = simulate(prices, targets, tradable, first, rule["bps"])
        actual = case["rows"]
        if len(ledger) != len(actual):
            raise DataError("LEAN_LENGTH")
        issues = []
        held = Decimal(0)
        for i, (row, observed) in enumerate(zip(ledger, actual, strict=True), first):
            expected = dict(day=bars[i]["day_utc"], signalDay=bars[i - 1]["day_utc"],
                            **{k: row[k] for k in ("signal", "action", "cost", "cash",
                                                  "quantity", "equity")})
            if "smaPrecisionLoss" not in observed:
                raise DataError("LEAN_PRECISION")
            close = bars[i]["close"]
            changed = differences(expected, observed, close)
            # A blocked order or a mark cannot move units. Only a fill
            # establishes the quantity used to check the next sale.
            units = amount(observed["quantity"])
            if observed["action"] in ("BUY", "SELL"):
                bought = observed["action"] == "BUY"
                if ("cost" not in changed and fits_decimal(units if bought else held)
                        and amount(observed["cost"]) != ledger_fee(observed, held, close, rule["bps"])):
                    changed.append("cost")
                held = units if bought else Decimal(0)
            elif units != held and "quantity" not in changed:
                changed.append("quantity")
            if changed:
                detail = {k: str(v) if isinstance(v, Decimal) else v for k, v in observed.items()}
                issues.append(dict(index=i, fields=changed, python=expected, lean=detail,
                                   close=bars[i]["close"], tradable=tradable[i]))
        cases.append(dict(symbol=symbol, rule=rule, bars=len(ledger), issues=issues))
    return cases


def compare(root, replay):
    folder = root / "reports" / "lean" / require_id(replay)
    manifest = json.loads(verified(folder / "manifest.json", replay), object_pairs_hook=unique_fields)
    mode, version = manifest["mode"], require_id(manifest["dataset"])
    if mode not in ("development", "validation") or manifest["engine"] != "LEAN portfolio":
        raise DataError("LEAN_PROFILE")
    validation = mode == "validation"
    data = read_dataset(root / "validation" if validation else root, version,
                        validation=validation)
    cases = []
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = json.loads(verified(folder / name, manifest["files"][name]), parse_float=Decimal,
                         object_pairs_hook=unique_fields)
        if (doc["engine"], doc["dataset"], doc["symbol"], doc["mode"]) != (
                "QuantConnect", version, symbol, mode):
            raise DataError("LEAN_IDENTITY")
        cases.extend(reconcile(symbol, data[symbol], validation, doc["scenarios"]))
    errors = [issue["python"]["day"] for c in cases for issue in c["issues"]]
    result = dict(status="BLOCKED" if errors else "MATCH", mode=mode, dataset=version,
                  replay=replay, scenarios=len(cases), bars=sum(c["bars"] for c in cases),
                  differences=len(errors), first_error=min(errors, default=None),
                  tolerance_usdt=float(TOLERANCE))
    modules = ["compare_lean", "lean_replay", "search", "portfolio", "lab", "lean_sma",
               "qt_reference", "dataset", "vision"]
    code = {m: sha((ROOT / "src" / (m + ".py")).read_bytes()) for m in modules}
    body = encode(dict(**result, python=sys.version.split()[0], code=code, cases=cases))
    digest = sha(body)
    publish(root / "reports" / "comparison" / digest, {"comparison.json": body})
    return dict(result, digest=digest)


def diagnose(root, digest, case, day):
    """Recreate a mismatch on the original release, never substitute latest."""
    path = root / "reports" / "comparison" / require_id(digest) / "comparison.json"
    saved = json.loads(verified(path, digest), object_pairs_hook=unique_fields)
    if saved["status"] != "BLOCKED" or not 1 <= case <= len(saved["cases"]):
        raise DataError("LEAN_CASE")
    scenario = saved["cases"][case - 1]
    original = next((r for r in scenario["issues"] if r["python"]["day"] == day), None)
    if original is None:
        raise DataError("LEAN_DAY")
    from lean_replay import replay

    fresh = replay(root, saved["dataset"], validation=saved["mode"] == "validation")
    current = compare(root, fresh)
    other = root / "reports" / "comparison" / current["digest"] / "comparison.json"
    now = json.loads(verified(other, current["digest"]), object_pairs_hook=unique_fields)
    match = next((c for c in now["cases"] if c["symbol"] == scenario["symbol"]
                  and encode(c["rule"]) == encode(scenario["rule"])), None)
    if match is None:
        raise DataError("LEAN_CASE_CHANGED")
    issue = next((r for r in match["issues"] if r["python"]["day"] == day), None)
    # The LEAN manifest alone says nothing about the Python calculation.
    before, after = saved["code"], now["code"]
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise DataError("LEAN_COMPARISON_INVALID")
    changed = sorted(k for k in before.keys() | after.keys()
                     if k not in before or k not in after or before[k] != after[k])
    return dict(status="BLOCKED", original=digest, current=current["digest"],
                reproduced=encode(issue) == encode(original), same_build=fresh == saved["replay"],
                same_python=saved["python"] == now["python"], changed_modules=changed,
                symbol=scenario["symbol"], rule=scenario["rule"], day=day,
                original_fields=original["fields"], current_fields=issue["fields"] if issue else [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--replay", help="LEAN manifest digest")
    choice.add_argument("--diagnose", help="Blocked comparison digest")
    parser.add_argument("--case", type=int, help="One-based index in cases")
    parser.add_argument("--day", help="Execution day in UTC")
    args = parser.parse_args()
    if (args.diagnose is not None and (args.case is None or not args.day)
            or args.replay is not None and (args.case is not None or args.day is not None)):
        parser.error("--diagnose requires --case and --day")
    try:
        root = args.root or default_root()
        result = (compare(root, args.replay) if args.replay is not None else
                  diagnose(root, args.diagnose, args.case, args.day))
        print(json.dumps(result))
        return 0 if result["status"] == "MATCH" else 4
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError, IndexError):
        print('{"error":"LEAN_COMPARISON_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
