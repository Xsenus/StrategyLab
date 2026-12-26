"""Inspect the six registered UTC windows or export their dates without loading prices."""

import argparse
import csv
from datetime import date, timedelta
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import search  # noqa: E402
from vision import DataError, SCORE, STOP, VALIDATION_END  # noqa: E402

DAY = timedelta(days=1)


def shift_months(first, months):
    year, month = divmod(first.year * 12 + first.month - 1 + months, 12)
    return date(year, month + 1, 1)


def checked_folds():
    """Check every boundary against the pinned plan before filtering for display."""
    plan = search.protocol()  # verifies the digest of the actual protocol file
    if (not isinstance(plan, dict) or plan.get("id") != "walk-forward-v1"
            or plan.get("holdout_enabled") is not False
            or plan.get("first_test") != STOP.isoformat()
            or plan.get("exclusive_end") != VALIDATION_END.isoformat()
            or any(type(plan.get(k)) is not int or plan[k] != expected
                   for k, expected in (("folds", 6), ("train_months", 24), ("test_months", 6)))):
        raise DataError("FOLD_PROTOCOL")

    windows = search.folds()
    if not isinstance(windows, (list, tuple)) or len(windows) != plan["folds"]:
        raise DataError("FOLD_COUNT")
    # Reconstruct the expected edges by calendar month, independently of
    # search.folds() and of the number of days in any given half-year.
    first = STOP
    for window in windows:
        start = shift_months(first, -plan["train_months"])
        end = shift_months(first, plan["test_months"])
        if (not isinstance(window, (list, tuple)) or len(window) != 3
                or any(type(value) is not date for value in window)
                or tuple(window) != (start, first, end)
                or start < SCORE or end > VALIDATION_END):
            raise DataError("FOLD_BOUNDARY")
        first = end
    if first != VALIDATION_END:
        raise DataError("FOLD_BOUNDARY")
    return windows


def span(start, end):
    return dict(first=str(start), last=str(end - DAY), days=(end - start).days)


def export(path, selected):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("fold", "role", "day_utc"))
        for number, (start, first, end) in selected:
            for role, begin, stop in (("train", start, first), ("evaluation", first, end)):
                for offset in range((stop - begin).days):
                    writer.writerow((number, role, begin + offset * DAY))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--fold", type=int, choices=range(1, 7), help="Show only this window")
    parser.add_argument("--csv", type=Path, metavar="FILE", help="Write daily rows to a new CSV file")
    args = parser.parse_args(argv)
    try:
        selected = [(n, window) for n, window in enumerate(checked_folds(), 1)
                    if args.fold is None or n == args.fold]
    except DataError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 3
    except OSError:
        print('{"error":"FOLD_PROTOCOL"}', file=sys.stderr)
        return 3
    folds = [dict(fold=n, train=span(start, first), evaluation=span(first, end))
             for n, (start, first, end) in selected]
    if args.csv is not None:
        try:
            export(args.csv, selected)
        except FileExistsError:
            print('{"error":"FOLD_EXISTS"}', file=sys.stderr)
            return 3
        except OSError:
            print('{"error":"FOLD_WRITE"}', file=sys.stderr)
            return 3
    print(json.dumps(dict(protocolSha256=search.PLAN_SHA, timezone="UTC", folds=folds,
                          trainDays=sum(row["train"]["days"] for row in folds),
                          evaluationDays=sum(row["evaluation"]["days"] for row in folds)),
                     indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
