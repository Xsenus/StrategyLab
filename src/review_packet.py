"""Create an immutable review packet. Nothing in this module grants disclosure."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from compare_lean import compare
from dataset import publish, require_id, verified
from history import default_root
from lean_replay import replay
from search import FIXED, PLAN_SHA, classify, grid, protocol, search
from vision import DataError, encode, sha


def check_metrics(row, plan):
    # Check the numeric contract even for neighbours, which do not participate
    # in ranking. In particular Python considers True == 1 and False == 0.
    def number(x):
        return type(x) in (float, int) and abs(x) <= sys.float_info.max

    if (type(row.get("cycles")) is not int or row["cycles"] < 0
            or type(row.get("wins")) is not int or not 0 <= row["wins"] <= plan["folds"]
            or not all(number(row.get(k)) for k in ("edge", "stress", "dd", "holdDD", "turnover"))
            or row["turnover"] < 0 or not 0 <= row["dd"] <= 100 or not 0 <= row["holdDD"] <= 100):
        raise DataError("REVIEW_METRICS")
    bootstrap = plan["bootstrap"]
    probabilities = row.get("p")
    if (not isinstance(probabilities, dict) or "14" not in probabilities
            or not probabilities.keys() <= {str(k) for k in bootstrap["block_days"]}
            or not all(number(p) and 1 / (1 + bootstrap["resamples"]) <= p <= 1
                       for p in probabilities.values())):
        raise DataError("REVIEW_METRICS")
    if "windows" in row:
        windows = row["windows"]
        if (not isinstance(windows, list) or len(windows) > plan["folds"]
                or not all(number(w) for w in windows) or row["wins"] != sum(w > 0 for w in windows)):
            raise DataError("REVIEW_METRICS")


def candidates(summary):
    plan = protocol()
    expected = {(symbol, family, period, core) for symbol, family, period, core in grid(FIXED)}
    rows = summary["rows"]
    if len(rows) != len(expected):
        raise DataError("REVIEW_GRID")
    passing = []
    for row in rows:
        key = (row["symbol"], row["family"], row["period"], row["core"])
        if (type(row["period"]) is not int or type(row["core"]) is not bool
                or key not in expected or row["id"] != f"{key[0][:3]}-{key[1]}-{key[2]}"):
            raise DataError("REVIEW_GRID")
        expected.remove(key)
        check_metrics(row, plan)
        status, reasons = classify(row)
        if status == "INVALID" or status != row["status"] or reasons != row["reasons"]:
            raise DataError("REVIEW_CLASSIFICATION")
        if status == "REVIEW":
            passing.append(row)
    return sorted(passing, key=lambda r: (-r["edge"], r["turnover"], r["id"]))


def describe(plan, summary, search_id, comparison_id, rerun):
    """Derive the packet from verified inputs, without running a job or publishing files."""
    passing = candidates(summary)
    selected = passing[0] if passing else None
    status = "PENDING_REVIEW" if selected else "NO_CANDIDATE"
    return dict(schema=1, status=status, protocol=PLAN_SHA, metric=plan["primary"],
                order=plan["sort"], criteria=plan["criteria"], dataset=summary["dataset"],
                search=search_id, comparison=comparison_id, lean=rerun,
                eligible=[r["id"] for r in passing], selected=selected,
                independent_review=None, disclosure_authorized=False)


def prepare(root, search_id, comparison_id):
    plan = protocol()
    folder = root / "search" / require_id(search_id)
    summary = json.loads(verified(folder / "summary.json", search_id))
    compared = root / "reports" / "comparison" / require_id(comparison_id)
    engines = json.loads(verified(compared / "comparison.json", comparison_id))
    if (encode(summary["spec"]) != encode(FIXED) or summary["protocol"] != PLAN_SHA
            or plan["holdout_enabled"] is not False):
        raise DataError("REVIEW_PROTOCOL")
    version = require_id(summary["dataset"])
    if engines["mode"] != "validation" or engines["dataset"] != version:
        raise DataError("REVIEW_DATASET")
    if (engines["status"] != "MATCH" or type(engines["differences"]) is not int
            or engines["differences"] != 0):
        raise DataError("REVIEW_BLOCKED")

    # Bind both calculations to this exact series, build and set of on-disk files.
    # Neither a renamed digest nor editing a summary can create a passing candidate.
    if search(root, FIXED, version) != search_id:
        raise DataError("REVIEW_SEARCH_CHANGED")
    rerun = replay(root, version, validation=True)
    if rerun != engines["replay"] or compare(root, rerun)["digest"] != comparison_id:
        raise DataError("REVIEW_ENGINES_CHANGED")
    packet = describe(plan, summary, search_id, comparison_id, rerun)
    selected = packet["selected"]
    raw = encode(packet)
    # One immutable packet per protocol in this local registry, even for an empty list.
    publish(root / "reports" / "review" / PLAN_SHA, {"packet.json": raw})
    return dict(status=packet["status"], packet=sha(raw), protocol=PLAN_SHA,
                candidate=selected["id"] if selected else None, disclosure_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--search", required=True)
    parser.add_argument("--comparison", required=True)
    args = parser.parse_args()
    try:
        result = prepare(args.root or default_root(), args.search, args.comparison)
        print(json.dumps(result))
        return 0
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError, subprocess.SubprocessError):
        print('{"error":"REVIEW_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
