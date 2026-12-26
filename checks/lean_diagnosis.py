"""Reconcile one blocked bar with its pinned LEAN journals before running LEAN again."""

import argparse
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import compare_lean  # noqa: E402
import dataset  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from vision import DAY, SCORE, START, STOP, SYMBOLS, VALIDATION_END, DataError, encode  # noqa: E402


def require(ok, code):
    if not ok:
        raise DataError(code)


def load(path, digest, *, journal=False):
    def invalid(_):
        raise DataError("LEAN_NUMERIC")

    return json.loads(verified(path, digest), object_pairs_hook=compare_lean.unique_fields,
                      parse_float=Decimal if journal else float, parse_constant=invalid)


def selected(saved, case, day):
    require(saved["status"] == "BLOCKED" and type(case) is int and 1 <= case <= len(saved["cases"]),
            "LEAN_CASE")
    require(saved["mode"] in ("development", "validation"), "LEAN_PROFILE")
    validation = saved["mode"] == "validation"
    first, stop = (STOP, VALIDATION_END) if validation else (SCORE, STOP)
    try:
        execution = date.fromisoformat(day)
    except (ValueError, TypeError):
        raise DataError("LEAN_DAY") from None
    require(str(execution) == day and first <= execution < stop, "LEAN_DAY")
    scenario = saved["cases"][case - 1]
    issues = [r for r in scenario["issues"] if r["python"]["day"] == day]
    require(len(issues) == 1, "LEAN_DAY")
    original = issues[0]
    index = (execution - START).days
    require(type(original["index"]) is int and original["index"] == index
            and original["python"]["signalDay"] == str(execution - DAY)
            and isinstance(original["fields"], list) and original["fields"], "LEAN_BAR")
    days = [r["python"]["day"] for row in saved["cases"] for r in row["issues"]]
    counts = dict(scenarios=len(saved["cases"]), bars=sum(row["bars"] for row in saved["cases"]),
                  differences=len(days), first_error=min(days), tolerance_usdt=float(compare_lean.TOLERANCE))
    require(encode({k: saved[k] for k in counts}) == encode(counts)
            and isinstance(saved["code"], dict) and saved["code"] and isinstance(saved["python"], str),
            "LEAN_COMPARISON_INVALID")
    for digest in saved["code"].values():
        require_id(digest)
    return validation, original


def pinned_series(root, version, validation):
    source = root / "validation" if validation else root
    folder = source / "versions" / version
    dataset._check_release(folder, {"manifest.json", "quality.json"})
    release = load(folder / "manifest.json", version)
    for symbol in SYMBOLS:
        entry = release["series"][symbol]
        snapshot = source / "snapshots" / require_id(entry["id"])
        dataset._check_release(snapshot, {"manifest.json", "bars.csv", "source.csv"})
        load(snapshot / "manifest.json", entry["manifest_sha256"])
    series = dataset.read_dataset(source, version, validation=validation)
    require(series.demo or not (dataset._marked(root) or dataset._marked(source)), "DEMO_SCOPE")
    return series


def check_bar(original, candle, row):
    # Today's Python may no longer flag this bar. Still require the exact
    # recorded LEAN values, including the original CLR decimal precision.
    detail = {k: str(v) if isinstance(v, Decimal) else v for k, v in row.items()}
    require(encode(original["lean"]) == encode(detail) and original["close"] == candle["close"]
            and original["tradable"] is (candle["tradable"] == "true"), "LEAN_BAR")


def archive(root, comparison, case, day):
    """Read only. A new engine run must never repair a missing archive before this check."""
    folder = root / "reports" / "comparison" / require_id(comparison)
    dataset._check_release(folder, {"comparison.json"})
    saved = load(folder / "comparison.json", comparison)
    validation, original = selected(saved, case, day)
    replay, version = require_id(saved["replay"]), require_id(saved["dataset"])
    folder = root / "reports" / "lean" / replay
    names = {symbol[:3] + ".json" for symbol in SYMBOLS}
    dataset._check_release(folder, names | {"manifest.json"})
    manifest = load(folder / "manifest.json", replay)
    require(manifest["dataset"] == version and manifest["mode"] == saved["mode"]
            and manifest["engine"] == "LEAN portfolio" and set(manifest["files"]) == names
            and set(manifest["binaries"]) == {"StrategyLab.Lean.dll", "QuantConnect.Common.dll",
                                              "QuantConnect.Indicators.dll"}, "LEAN_IDENTITY")
    for digest in manifest["binaries"].values():
        require_id(digest)

    series = pinned_series(root, version, validation)
    cases = []
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = load(folder / name, manifest["files"][name], journal=True)
        require((doc["engine"], doc["dataset"], doc["mode"], doc["symbol"]) ==
                ("QuantConnect", version, saved["mode"], symbol), "LEAN_IDENTITY")
        offset = case - 1 - len(cases)
        if 0 <= offset < len(doc["scenarios"]):
            index = original["index"]
            position = index - ((STOP if validation else SCORE) - START).days
            check_bar(original, series[symbol][index], doc["scenarios"][offset]["rows"][position])
        cases.extend(compare_lean.reconcile(symbol, series[symbol], validation, doc["scenarios"]))

    def identity(rows):
        return encode([(r["symbol"], r["rule"], r["bars"]) for r in rows])

    require(identity(cases) == identity(saved["cases"]), "LEAN_CASE_CHANGED")
    match = next((r for r in cases[case - 1]["issues"] if r["index"] == original["index"]), None)
    return dict(archived_replay=replay, archived_reproduced=encode(original) == encode(match),
                archived_fields=match["fields"] if match else [], dataset=version, mode=saved["mode"],
                demo=series.demo, case=case, index=original["index"])


def diagnose(root, comparison, case, day):
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith("\\\\"), "LEAN_PATH")
    evidence = archive(root, comparison, case, day)
    fresh = compare_lean.diagnose(root, comparison, case, day)
    require(fresh["status"] == "BLOCKED", "LEAN_COMPARISON_INVALID")
    return dict(**fresh, **evidence, disclosure_authorized=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path, help="Local history and reports directory")
    parser.add_argument("--comparison", required=True, help="Independently saved blocked comparison SHA-256")
    parser.add_argument("--case", required=True, type=int, help="One-based scenario number")
    parser.add_argument("--day", required=True, help="Python execution day in UTC (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    try:
        result = diagnose(args.root, args.comparison, args.case, args.day)
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError, ArithmeticError,
            RuntimeError, subprocess.SubprocessError):
        print('{"error":"LEAN_DIAGNOSIS_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result, sort_keys=True))
        return 4
    return 3


if __name__ == "__main__":
    sys.exit(main())
