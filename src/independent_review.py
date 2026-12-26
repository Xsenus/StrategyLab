"""Record a person's opinion on the single L36 candidate, without granting access."""

import argparse
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import sys

from contracts import unique_object
from dataset import publish, require_id
from decision_journal import check_comparison, check_scope, local_file, metadata
from review_packet import describe
from search import FIXED, PLAN_SHA, compact, folds, protocol
from vision import DAY, STOP, VALIDATION_END, DataError, encode, sha, utc_now


CHECKS = {"delay", "neighbours", "concentration", "price_realism", "lean"}
OPINION = {"reviewer", "independent_human", "decision", "reason", "checks"}
BINDING = {"candidate", "packet", "scope"}
METRICS = ("id", "symbol", "family", "period", "hash", "edge", "late", "stress",
           "dd", "holdDD", "cycles", "fills", "wins", "windows", "p", "turnover")


def require(ok, code):
    if not ok:
        raise DataError(code)


def check_statistics(rows, samples, plan):
    """Recount every adjusted tail, including both sensitivity runs and neighbours."""
    config = plan["bootstrap"]
    count = config["resamples"]
    require(samples.keys() == {str(k) for k in config["block_days"]}, "REVIEW_BOOTSTRAP")
    for key, values in samples.items():
        require(type(values) is list and len(values) == count
                and all(type(x) in (float, int) and math.isfinite(x * 10000) for x in values),
                "REVIEW_BOOTSTRAP")
        # As in ReviewEvidence.cs, compare in published bp/day. Dividing edge
        # back into returns can move the threshold by one floating-point step.
        for row in rows:
            hits = sum(x * 10000 >= row["edge"] for x in values)
            require(row["p"][key] == (1 + hits) / (1 + count), "REVIEW_BOOTSTRAP")

    lengths = [(end - start).days for _, start, end in folds()]
    for row in rows:
        require_id(row["hash"])
        require(type(row["late"]) in (int, float) and math.isfinite(row["late"]), "REVIEW_METRICS")
        aggregate = math.fsum(n * x for n, x in zip(lengths, row["windows"], strict=True)) / sum(lengths)
        require(math.isclose(aggregate, row["edge"], rel_tol=1e-10, abs_tol=1e-10), "REVIEW_WINDOWS")


def inspect(root, packet_id, scope):
    """Read only pinned metadata. No prices, jobs, automatic opinions or latest pointers."""
    root = root.resolve()
    check_scope(root, scope)
    plan = protocol()
    packet = metadata(root / "reports" / "review" / PLAN_SHA / "packet.json", require_id(packet_id))
    require(plan["holdout_enabled"] is False and packet["status"] == "PENDING_REVIEW", "REVIEW_BLOCKED")
    version, search, comparison, lean = (require_id(packet[k]) for k in ("dataset", "search", "comparison", "lean"))
    folder = root / "search" / search
    summary = metadata(folder / "summary.json", search)
    source = summary.get("source", "")
    require(isinstance(source, str) and (scope == "demo" or not source.startswith("DEMO")), "DECISION_SCOPE")
    windows = [[str(a), str(b), str(c - DAY)] for a, b, c in folds()]
    require(summary["protocol"] == PLAN_SHA and compact(summary["spec"]) == compact(FIXED)
            and summary["dataset"] == version and summary["first"] == plan["first_test"]
            and summary["last"] == str(VALIDATION_END - DAY)
            and type(summary["days"]) is int and summary["days"] == (VALIDATION_END - STOP).days
            and summary["windows"] == windows and summary["capital"] == plan["capital"]
            and "research" not in summary, "REVIEW_PROTOCOL")
    # Recreate the rank order and the entire selected row, preserving JSON types.
    expected = describe(plan, summary, search, comparison, lean)
    require(compact(expected) == compact(packet), "REVIEW_SELECTION")
    check = check_comparison(root, comparison, version, lean)
    require(check["first_error"] is None and check["tolerance_usdt"] == 0.01, "DECISION_COMPARISON")
    bootstrap = require_id(summary["bootstrap"])
    check_statistics(summary["rows"], metadata(folder / "bootstrap.json", bootstrap), plan)

    selected = expected["selected"]
    by_id = {row["id"]: {k: row[k] for k in METRICS} for row in summary["rows"]}
    key = selected["id"]
    neighbours = [
        by_id[f"{selected['symbol'][:3]}-{selected['family']}-{(selected['period'] * pct + 50) // 100}"]
        for pct in plan["multipliers_pct"] if pct != 100
    ]
    evidence = dict(metric=plan["primary"], windows=windows, bootstrap=bootstrap,
                    selected=by_id[key], neighbours=neighbours)
    return dict(schema=1, protocol=PLAN_SHA, scope=scope, packet=packet_id, dataset=version,
                search=search, comparison=comparison, lean=lean, candidate=key, evidence=evidence,
                holdout_read_by_this_decision=False, disclosure_authorized=False)


def human_input(form, evidence):
    def text(value, limit):
        return isinstance(value, str) and 0 < len(value) <= limit and value.strip() and value.isprintable()

    require(type(form) is dict and form.keys() == OPINION | BINDING
            and all(form[k] == evidence[k] for k in BINDING), "REVIEW_BINDING")
    require(form["independent_human"] is True and text(form["reviewer"], 120)
            and text(form["reason"], 2000) and form["decision"] in ("RECOMMEND", "REJECT", "INSUFFICIENT"),
            "REVIEW_DECLARATION")
    checks = form["checks"]
    require(type(checks) is dict and checks.keys() == CHECKS, "REVIEW_CHECKS")
    for item in checks.values():
        require(type(item) is dict and item.keys() == {"result", "comment"}
                and text(item["comment"], 1000) and item["result"] in ("PASS", "FAIL", "UNCERTAIN")
                and (form["decision"] != "RECOMMEND" or item["result"] == "PASS"), "REVIEW_CHECKS")
    return {k: form[k] for k in OPINION}


def path_for(root):
    return root.resolve() / "reports" / "independent-review" / PLAN_SHA / "review.json"


def read_back(root, evidence, receipt):
    path = path_for(root)
    saved = metadata(path, require_id(receipt))
    require(path.lstat().st_nlink == 1 and {p.name for p in path.parent.iterdir()} == {path.name},
            "REVIEW_RECEIPT")
    opinion = human_input({k: saved[k] for k in OPINION | BINDING}, evidence)
    when = datetime.fromisoformat(saved["recorded_utc"])
    require(when.tzinfo is not None and when.astimezone(UTC).isoformat(timespec="seconds") == saved["recorded_utc"],
            "REVIEW_TIME")
    expected = dict(evidence, **opinion, recorded_utc=saved["recorded_utc"])
    require(sha(encode(expected)) == receipt, "REVIEW_RECEIPT")
    check_scope(root, evidence["scope"])
    return dict(expected, receipt=receipt)


def record(root, packet_id, scope, form):
    root = root.resolve()
    evidence = inspect(root, packet_id, scope)
    opinion = human_input(form, evidence)
    path = path_for(root)
    receipt = None
    check_scope(root, scope)
    if not os.path.lexists(path.parent):
        raw = encode(dict(evidence, **opinion, recorded_utc=utc_now()))
        try:
            publish(path.parent, {path.name: raw})
            receipt = sha(raw)
        except DataError as error:
            if str(error) != "RELEASE_CONFLICT" or not os.path.lexists(path):
                raise
    # Another writer may have recorded the same declaration a second earlier.
    saved = read_back(root, evidence, receipt or sha(local_file(path).read_bytes()))
    require(all(saved[k] == opinion[k] for k in OPINION), "REVIEW_CONFLICT")
    return dict(saved, status="RECORDED")


def verify(root, packet_id, scope, receipt):
    evidence = inspect(root, packet_id, scope)
    return dict(read_back(root, evidence, receipt), status="VERIFIED")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("inspect", "record", "verify"):
        command = actions.add_parser(name, allow_abbrev=False)
        command.add_argument("--scope", choices=("demo", "research"), required=True)
        command.add_argument("--packet", required=True)
        if name == "record":
            command.add_argument("--review", type=Path, required=True)
        if name == "verify":
            command.add_argument("--receipt", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "record":
            with local_file(args.review.absolute()).open("rb") as stream:
                raw = stream.read(65537)
            require(len(raw) <= 65536, "REVIEW_SIZE")
            form = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
            result = record(args.root, args.packet, args.scope, form)
        elif args.action == "verify":
            result = verify(args.root, args.packet, args.scope, args.receipt)
        else:
            result = dict(inspect(args.root, args.packet, args.scope), status="PENDING_REVIEW")
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError, RuntimeError, AttributeError):
        print('{"error":"REVIEW_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
