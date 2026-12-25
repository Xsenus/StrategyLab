"""Cross-check the first 30 L27 and L48 report dates, without starting either job."""

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import sys

import morning
import morning_calendar
import observation
from dataset import require_id
from vision import DataError


def compare_day(row, control, started):
    # L27 can begin at local midnight, during the previous UTC date.
    morning.require(all(morning.timestamp(c["observedUtc"]) >= started for c in row["checks"]),
                    "PILOT_BEFORE_START")
    complete = row["status"] == "TIMELY"
    ready = control["timely"]
    return dict(day=row["day"], morningStatus=row["status"], controlStatus=control["status"],
                firstCompleteUtc=row["firstCompleteUtc"], controlRecordedUtc=control.get("recorded"),
                controlAttempts=control["attempts"], controlErrors=control["errors"],
                morningTimely=complete, controlTimely=ready, bothTimely=complete and ready)


def verdict(reports, controls, together):
    statuses = {reports["status"], controls["status"]}
    if "IN_PROGRESS" in statuses:
        return "IN_PROGRESS"
    if "TIMING_FAILED" in statuses:
        return "TIMING_FAILED"
    if together < reports["required"]:
        return "SPLIT_GAPS"
    return "DEMO_ONLY" if "DEMO_ONLY" in statuses else "REVIEW_REQUIRED"


def review(pilot, head, root, index, digest):
    require_id(head)
    require_id(digest)
    controls = observation.report(pilot, first_30=True)
    # An anchor anywhere in the chain would allow a stale revision.
    morning.require(head == controls["head"], "PILOT_HEAD")
    spec = controls["spec"]
    started = datetime.fromisoformat(spec["started"])
    first = date.fromisoformat(spec["first_report"])
    reports = morning_calendar.review(root, index, digest, first)
    morning.require(controls["last_report_date"] == reports["lastDay"], "PILOT_WINDOW")
    by_day = {row["day"]: row for row in controls["calendar"]}
    upcoming = dict(status="UPCOMING", attempts=0, timely=False, errors=[])
    days = [compare_day(row, by_day.get(row["day"], upcoming), started)
            for row in reports["calendar"]]
    together = sum(row["bothTimely"] for row in days)
    metrics = ("fills", "blocked", "changes", "long_signals", "costs",
               "costs_days_1_15", "costs_days_16_30", "max_drawdown_pct")
    totals = {key: {k: item[k] for k in metrics}
              for key, item in controls["controls_first_30"].items()}
    return dict(
        schema="pilot-review-v1", checkedUtc=reports["checkedUtc"], mode=spec["mode"],
        firstDay=reports["firstDay"], lastDay=reports["lastDay"], required=reports["required"],
        morning=dict(scope=reports["scope"], indexSha256=reports["indexSha256"],
                     status=reports["status"], timelyCompleteDays=reports["timelyCompleteDays"]),
        controls=dict(source=spec["source"], head=head, windowSha256=controls["window_sha256"],
                      status=controls["status"], timelyDays=controls["timely_first_30"],
                      recovered=controls["recovered_first_30"], totals=totals),
        timelyTogether=together, calendar=days, accepted=False,
        status=verdict(reports, controls, together),
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--pilot", type=Path, required=True, help="L48 journal directory")
    cli.add_argument("--head", required=True, help="Pinned current L48 journal head")
    cli.add_argument("--root", type=Path, required=True, help="L27 report directory")
    cli.add_argument("--index", type=Path, required=True, help="L27 calendar index")
    cli.add_argument("--sha256", required=True, help="Pinned SHA-256 of the L27 index")
    args = cli.parse_args(argv)
    try:
        result = review(args.pilot, args.head, args.root, args.index, args.sha256)
    except DataError as error:
        print(str(error).partition(" ")[0], file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, ArithmeticError,
            AttributeError, RuntimeError):
        print("PILOT_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("DEMO_ONLY", "REVIEW_REQUIRED") else 1


if __name__ == "__main__":
    sys.exit(main())
