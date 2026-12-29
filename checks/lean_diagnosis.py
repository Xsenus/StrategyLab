"""Reconcile one or all blocked bars with its pinned LEAN journals before running LEAN again."""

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


def indexed(cases):
    return {(number, r["index"]): r for number, scenario in enumerate(cases, 1)
            for r in scenario["issues"]}


def identity(cases):
    return encode([(r["symbol"], r["rule"], r["bars"]) for r in cases])


def blocked(saved, case, day):
    cases = saved["cases"]
    require(saved["status"] == "BLOCKED" and (case is None or
            (type(case) is int and 1 <= case <= len(cases))), "LEAN_CASE")
    require(saved["mode"] in ("development", "validation"), "LEAN_PROFILE")
    validation = saved["mode"] == "validation"
    first, stop = (STOP, VALIDATION_END) if validation else (SCORE, STOP)
    days = []
    for scenario in cases:
        for item in scenario["issues"]:
            stamp = item["python"]["day"]
            execution = date.fromisoformat(stamp)
            require(str(execution) == stamp and first <= execution < stop, "LEAN_DAY")
            require(type(item["index"]) is int and item["index"] == (execution - START).days
                    and item["python"]["signalDay"] == str(execution - DAY)
                    and isinstance(item["fields"], list) and item["fields"], "LEAN_BAR")
            days.append(stamp)
    originals = indexed(cases)
    require(days and len(originals) == len(days), "LEAN_BAR")
    if case is not None:
        require(any(r["python"]["day"] == day for r in cases[case - 1]["issues"]), "LEAN_DAY")
    counts = dict(scenarios=len(saved["cases"]), bars=sum(row["bars"] for row in saved["cases"]),
                  differences=len(days), first_error=min(days), tolerance_usdt=float(compare_lean.TOLERANCE))
    require(encode({k: saved[k] for k in counts}) == encode(counts)
            and isinstance(saved["code"], dict) and saved["code"] and isinstance(saved["python"], str),
            "LEAN_COMPARISON_INVALID")
    for digest in saved["code"].values():
        require_id(digest)
    return validation, originals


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


def scan(root, comparison, case=None, day=None):
    """Read only. A new engine run must never repair a missing archive before this check."""
    folder = root / "reports" / "comparison" / require_id(comparison)
    dataset._check_release(folder, {"comparison.json"})
    saved = load(folder / "comparison.json", comparison)
    validation, originals = blocked(saved, case, day)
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
    start = ((STOP if validation else SCORE) - START).days
    pins = {folder / "manifest.json": replay}
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = load(folder / name, manifest["files"][name], journal=True)
        require((doc["engine"], doc["dataset"], doc["mode"], doc["symbol"]) ==
                ("QuantConnect", version, saved["mode"], symbol), "LEAN_IDENTITY")
        pins[folder / name] = manifest["files"][name]
        for (number, index), original in originals.items():
            offset = number - 1 - len(cases)
            if 0 <= offset < len(doc["scenarios"]):
                row = doc["scenarios"][offset]["rows"][index - start]
                check_bar(original, series[symbol][index], row)
        cases.extend(compare_lean.reconcile(symbol, series[symbol], validation, doc["scenarios"]))
    require(identity(cases) == identity(saved["cases"]), "LEAN_CASE_CHANGED")
    return saved, series.demo, originals, indexed(cases), pins


def archive(root, comparison, case, day):
    saved, demo, originals, archived, _ = scan(root, comparison, case, day)
    key = next(k for k, r in originals.items() if k[0] == case and r["python"]["day"] == day)
    original, match = originals[key], archived.get(key)
    return dict(archived_replay=saved["replay"], archived_reproduced=encode(original) == encode(match),
                archived_fields=match["fields"] if match else [], dataset=saved["dataset"], mode=saved["mode"],
                demo=demo, case=case, index=original["index"])


def outcome(original, other):
    if original is None:
        return "NEW" if other else "ABSENT"
    if other is None:
        return "DISAPPEARED"
    return "REPRODUCED" if encode(original) == encode(other) else "CHANGED"


def local_root(root):
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith(chr(92) * 2), "LEAN_PATH")
    return root


def diagnose_all(root, comparison):
    root = local_root(root)
    saved, demo, originals, archived, pins = scan(root, comparison)
    # One run covers both symbols and every scenario. Use the first issue
    # only to select the original dataset and collect engine provenance.
    first = min(originals)
    fresh = compare_lean.diagnose(root, comparison, first[0], originals[first]["python"]["day"])
    folder = root / "reports" / "comparison"
    latest = require_id(fresh["current"])
    now = load(folder / latest / "comparison.json", latest)
    require(fresh["status"] == "BLOCKED" and now["mode"] == saved["mode"]
            and now["dataset"] == saved["dataset"]
            and identity(now["cases"]) == identity(saved["cases"]), "LEAN_CASE_CHANGED")
    current = indexed(now["cases"])
    rows = []
    for key in sorted(originals.keys() | archived.keys() | current.keys()):
        number, index = key
        scenario = saved["cases"][number - 1]
        old, past, new = originals.get(key), archived.get(key), current.get(key)
        rows.append(dict(case=number, index=index, symbol=scenario["symbol"], rule=scenario["rule"],
                         day=str(START + index * DAY), original_fields=old["fields"] if old else [],
                         archived_fields=past["fields"] if past else [], current_fields=new["fields"] if new else [],
                         archived=outcome(old, past), current=outcome(old, new)))
    verified(folder / comparison / "comparison.json", comparison)
    for path, digest in pins.items():
        verified(path, digest)
    meta = {k: fresh[k] for k in ("status", "original", "current", "same_build", "same_python", "changed_modules")}
    return dict(**meta, dataset=saved["dataset"], mode=saved["mode"], demo=demo,
                archived_replay=saved["replay"], current_replay=now["replay"], disclosure_authorized=False,
                original_count=len(originals), archived_count=len(archived), current_count=len(current), rows=rows)


def diagnose(root, comparison, case, day):
    root = local_root(root)
    evidence = archive(root, comparison, case, day)
    fresh = compare_lean.diagnose(root, comparison, case, day)
    require(fresh["status"] == "BLOCKED", "LEAN_COMPARISON_INVALID")
    return dict(**fresh, **evidence, disclosure_authorized=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path, help="Local history and reports directory")
    parser.add_argument("--comparison", required=True, help="Independently saved blocked comparison SHA-256")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--all", action="store_true", help="Check every discrepancy in one replay")
    choice.add_argument("--case", type=int, help="One-based scenario number")
    parser.add_argument("--day", help="Python execution day in UTC (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    if args.all == (args.day is not None):
        parser.error("use either --all or both --case and --day")
    try:
        result = (diagnose_all(args.root, args.comparison) if args.all
                  else diagnose(args.root, args.comparison, args.case, args.day))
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
