"""Create an immutable review packet. Nothing in this module grants disclosure."""

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

from compare_lean import TOLERANCE, compare
from dataset import publish, require_id, verified
from history import default_root
from lean_replay import replay
from search import FIXED, PLAN_SHA, classify, folds, grid, protocol, search, valid_decision
from vision import DAY, STOP, VALIDATION_END, DataError, encode, sha


def check_summary(plan, summary, version, code="REVIEW_PROTOCOL"):
    """Validate a saved validation report without requiring the original build."""
    windows = [[str(a), str(b), str(c - DAY)] for a, b, c in folds()]
    if (plan["holdout_enabled"] is not False or summary.get("protocol") != PLAN_SHA
            or encode(summary.get("spec")) != encode(FIXED) or summary.get("dataset") != version
            or summary.get("first") != plan["first_test"] or summary.get("last") != str(VALIDATION_END - DAY)
            or type(summary.get("days")) is not int or summary["days"] != (VALIDATION_END - STOP).days
            or summary.get("windows") != windows or summary.get("capital") != plan["capital"]
            or "research" in summary or not isinstance(summary.get("rows"), list)
            or any(not isinstance(row, dict) or "proposal" in row or "critic" in row for row in summary["rows"])):
        raise DataError(code)
    require_id(summary.get("fingerprint"))
    require_id(summary.get("bootstrap"))


def check_match(result, version, replay, cases, code):
    """The build metadata may vary. The comparison verdict must match all cases."""
    expected = dict(status="MATCH", mode="validation", dataset=version, replay=replay,
                    scenarios=len(cases), bars=sum(c["bars"] for c in cases), differences=0,
                    first_error=None, tolerance_usdt=float(TOLERANCE), cases=cases)
    if (any(c["issues"] for c in cases) or not expected.keys() <= result.keys()
            or encode({k: result[k] for k in expected}) != encode(expected)):
        raise DataError(code)


def check_statistics(rows, samples, plan):
    """Recount every adjusted tail, including both sensitivity runs and neighbours."""
    config = plan["bootstrap"]
    count = config["resamples"]
    if not isinstance(samples, dict) or samples.keys() != {str(k) for k in config["block_days"]}:
        raise DataError("REVIEW_BOOTSTRAP")
    for key, values in samples.items():
        if (not isinstance(values, list) or len(values) != count
                or not all(type(x) in (float, int) and math.isfinite(x * 10000) for x in values)):
            raise DataError("REVIEW_BOOTSTRAP")
        # Compare in published bp/day as in ReviewEvidence.cs. Dividing edge
        # back into returns can move the threshold by one floating-point step.
        for row in rows:
            hits = sum(x * 10000 >= row["edge"] for x in values)
            if row["p"][key] != (1 + hits) / (1 + count):
                raise DataError("REVIEW_BOOTSTRAP")

    lengths = [(end - start).days for _, start, end in folds()]
    for row in rows:
        require_id(row["hash"])
        if type(row["late"]) not in (int, float) or not math.isfinite(row["late"]):
            raise DataError("REVIEW_METRICS")
        aggregate = math.fsum(n * x for n, x in zip(lengths, row["windows"], strict=True)) / sum(lengths)
        if not math.isclose(aggregate, row["edge"], rel_tol=1e-10, abs_tol=1e-10):
            raise DataError("REVIEW_WINDOWS")


def check_metrics(row, plan):
    # A frozen packet needs the complete evidence, even for neighbours.
    turnover = row.get("turnover")
    if (not valid_decision(row, plan)
            or "fills" not in row or len(row.get("windows", [])) != plan["folds"]
            or set(row["p"]) != {str(k) for k in plan["bootstrap"]["block_days"]}
            or type(turnover) not in (float, int) or not 0 <= turnover <= sys.float_info.max):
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

    # Reject inconsistent evidence before a costly search and LEAN rerun.
    packet = describe(plan, summary, search_id, comparison_id, require_id(engines["replay"]))
    # Bind both calculations to this exact series, build and set of on-disk files.
    # Neither a renamed digest nor editing a summary can create a passing candidate.
    if search(root, FIXED, version) != search_id:
        raise DataError("REVIEW_SEARCH_CHANGED")
    rerun = replay(root, version, validation=True)
    if rerun != engines["replay"] or compare(root, rerun)["digest"] != comparison_id:
        raise DataError("REVIEW_ENGINES_CHANGED")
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
