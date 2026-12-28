"""Reproduce one pinned manual catalog batch without publishing or calling a model."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from catalog_search import batch
from dataset import bounded_bytes, read_dataset, require_id
from language_lab import evaluate, size_limit
from search_checkpoint import compact
from vision import DataError, SYMBOLS, sha


# Match the files recorded by manual-catalog-v1. Never use a plan as a list of paths.
MODULES = (
    "catalog_search", "language_lab", "strategy_catalog", "indicators",
    "language_model", "overfit", "portfolio", "search", "search_checkpoint",
    "verify_research",
)


def pinned(folder, name, digest):
    limit = size_limit(name, manual=True)
    body = bounded_bytes(folder / name, limit, "CATALOG_SIZE")
    if sha(body) != digest or bounded_bytes(folder / "sha256", 64, "CATALOG_SIZE") != digest.encode():
        raise DataError("CATALOG_DIGEST")
    return body


def validate_plan(raw):
    plan = json.loads(raw)
    if not isinstance(plan, dict):
        raise DataError("CATALOG_PLAN")
    picks = plan["picks"]
    if not isinstance(picks, list) or not 1 <= len(picks) <= 160:
        raise DataError("CATALOG_PLAN")

    # Preserve the command's argument order. The grid must be the whole product.
    def axis(name):
        return list(dict.fromkeys(row[name] for row in picks))

    symbols = axis("symbol")
    if symbols != [s for s in SYMBOLS if s in symbols]:
        raise DataError("CATALOG_SYMBOLS")
    expected = dict(
        schema="manual-catalog-v1",
        day=date.fromisoformat(plan["day"]).isoformat(),
        dataset=require_id(plan["dataset"]),
        picks=batch(axis("family"), axis("period"), symbols),
        model=None,
        runtime=None,
        seed=7321,
        code={n: sha(Path(__file__).with_name(n + ".py").read_bytes()) for n in MODULES},
    )
    if raw != compact(expected):
        raise DataError("CATALOG_PLAN_OR_CODE")
    return expected


def verify(root, plan_sha256, report_sha256):
    require_id(plan_sha256)
    require_id(report_sha256)
    folder = root / "catalog" / plan_sha256
    plan = validate_plan(pinned(folder / "input", "plan.json", plan_sha256))
    raw = pinned(folder / "output", "summary.json", report_sha256)
    report = json.loads(raw)
    if (not isinstance(report, dict) or report.get("schema") != "manual-results-v1"
            or report.get("planHash") != plan_sha256
            or report.get("dataset") != plan["dataset"] or report.get("day") != plan["day"]):
        raise DataError("CATALOG_REPORT")

    # Neither the current day's date nor a newer 'latest' can change this replay.
    series = read_dataset(root, plan["dataset"], validation=False)
    result = evaluate(plan, series)
    result["schema"] = "manual-results-v1"
    if compact(result) != raw:
        raise DataError("CATALOG_REPLAY_MISMATCH")
    return dict(status="CATALOG_REPRODUCED", accepted=False, day=plan["day"],
                variants=len(plan["picks"]), planSha256=plan_sha256, reportSha256=report_sha256)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Local development history")
    cli.add_argument("plan_sha256", help="Previously recorded manual plan SHA-256")
    cli.add_argument("report_sha256", help="Previously recorded summary SHA-256")
    args = cli.parse_args(argv)
    try:
        summary = verify(args.root, args.plan_sha256, args.report_sha256)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError, AttributeError):
        print("CATALOG_REPLAY_FAILED", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
