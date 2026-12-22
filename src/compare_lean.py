"""Compare every day in a pinned LEAN report against StrategyLab's Python ledger."""

import argparse
import json
import math
import sys
from pathlib import Path

from dataset import ROOT, publish, read_dataset, require_id, verified
from history import default_root
from lean_replay import rules_for
from portfolio import simulate
from search import decisions
from vision import SCORE, START, STOP, SYMBOLS, DataError, encode, sha

TOLERANCE = 0.01  # USDT, including the marked value of a quantity discrepancy


def differences(expected, actual, price):
    changed = [key for key in ("day", "signalDay", "signal", "action")
               if actual[key] != expected[key]]
    for key in ("cost", "cash", "quantity", "equity"):
        value = actual[key]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise DataError("LEAN_NUMERIC")
        delta = abs(expected[key] - value)
        if key == "quantity":
            delta *= price
        if delta > TOLERANCE:
            changed.append(key)
    return changed


def reconcile(symbol, bars, validation, scenarios):
    first = ((STOP if validation else SCORE) - START).days
    rules = rules_for(symbol, validation)
    if [case["rule"] for case in scenarios] != rules:
        raise DataError("LEAN_RULES")
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]
    cases = []
    for case in scenarios:
        rule = case["rule"]
        targets = decisions(prices, rule["family"], rule["period"], validation)
        _, ledger = simulate(prices, targets, tradable, first, rule["bps"])
        actual = case["rows"]
        if len(ledger) != len(actual):
            raise DataError("LEAN_LENGTH")
        issues = []
        for i, (row, observed) in enumerate(zip(ledger, actual, strict=True), first):
            expected = dict(day=bars[i]["day_utc"], signalDay=bars[i - 1]["day_utc"],
                            **{k: row[k] for k in ("signal", "action", "cost", "cash",
                                                  "quantity", "equity")})
            changed = differences(expected, observed, prices[i])
            if changed:
                issues.append(dict(index=i, fields=changed, python=expected, lean=observed))
        cases.append(dict(symbol=symbol, rule=rule, bars=len(ledger), issues=issues))
    return cases


def compare(root, replay):
    folder = root / "reports" / "lean" / require_id(replay)
    manifest = json.loads(verified(folder / "manifest.json", replay))
    mode, version = manifest["mode"], require_id(manifest["dataset"])
    if mode not in ("development", "validation") or manifest["engine"] != "LEAN portfolio":
        raise DataError("LEAN_PROFILE")
    validation = mode == "validation"
    data = read_dataset(root / "validation" if validation else root, version,
                        validation=validation)
    cases = []
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = json.loads(verified(folder / name, manifest["files"][name]))
        if (doc["engine"], doc["dataset"], doc["symbol"], doc["mode"]) != (
                "QuantConnect", version, symbol, mode):
            raise DataError("LEAN_IDENTITY")
        cases.extend(reconcile(symbol, data[symbol], validation, doc["scenarios"]))
    errors = [issue["python"]["day"] for c in cases for issue in c["issues"]]
    result = dict(status="BLOCKED" if errors else "MATCH", mode=mode, dataset=version,
                  replay=replay, scenarios=len(cases), bars=sum(c["bars"] for c in cases),
                  differences=len(errors), first_error=min(errors, default=None),
                  tolerance_usdt=TOLERANCE)
    modules = ["compare_lean", "lean_replay", "search", "portfolio", "lab", "lean_sma",
               "qt_reference", "dataset", "vision"]
    code = {m: sha((ROOT / "src" / (m + ".py")).read_bytes()) for m in modules}
    body = encode(dict(**result, python=sys.version.split()[0], code=code, cases=cases))
    digest = sha(body)
    publish(root / "reports" / "comparison" / digest, {"comparison.json": body})
    return dict(result, digest=digest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--replay", required=True, help="LEAN manifest digest")
    args = parser.parse_args()
    try:
        result = compare(args.root or default_root(), args.replay)
        print(json.dumps(result))
        return 0 if result["status"] == "MATCH" else 4
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError, IndexError):
        print('{"error":"LEAN_COMPARISON_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
