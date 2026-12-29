"""Cross-check the first 30 L27 and L48 report dates, without starting either job."""

import argparse
from datetime import date, datetime, time
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import morning
import morning_calendar
import observation
from dataset import ROOT, require_id, verified
from vision import DAY, DataError, encode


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


def replay_controls(root, controls, days, first):
    """Bind saved L48 inputs to the exact local releases from each successful day."""
    morning.require(controls["spec"]["source"] == "local", "PILOT_CONTROL_SOURCE")
    morning.require(not root.drive.startswith("\\\\") and not str(root).startswith("//"), "PILOT_CONTROL_ROOT")
    try:
        observation.calendar_folder(root)
    except (DataError, OSError) as exc:
        raise DataError("PILOT_CONTROL_ROOT") from exc
    records = controls.pop("recorded_batches")
    ready = {row["day"]: row for row in days if row["controlStatus"] == "READY"}
    morning.require(records.keys() == ready.keys(), "PILOT_CONTROL_DAYS")
    history = []
    for day, row in ready.items():
        # A later check must not legitimize a release unavailable at the time
        # of the recorded attempt. No inbox entry is needed for a failed day.
        when = observation.saved_utc(row["controlRecordedUtc"])
        expected = records[day]
        pins = {name: values["snapshot"] for name, values in expected.items()}
        try:
            batch = observation.inputs(root, "local", first, when, history=history, expected_snapshots=pins)
        except DataError as exc:
            code = str(exc).partition(" ")[0]
            raise DataError(f"{code}@{day}") from exc
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ArithmeticError) as exc:
            raise DataError(f"PILOT_CONTROL_INPUT@{day}") from exc
        # The importer normalizes publication times to UTC. Compare all
        # closes, including warm-up, and the last candle's execution flag.
        morning.require(encode(batch) == encode(expected), f"PILOT_CONTROL_MISMATCH@{day}")
        history.append(dict(status="READY", candle=str(when.date() - DAY), batch=batch))
        row["verifiedControlSnapshots"] = {
            symbol: dict(snapshot=item["snapshot"], availableUtc=item["available_utc"])
            for symbol, item in batch.items()
        }
    count = len(ready) * len(observation.PAIRS)
    return dict(days=len(ready), snapshots=count, rows=count * observation.WINDOW)


def ledger_tools():
    # The standalone L21 tools live beside src. Keep the calendar-only CLI
    # independent of checks until the operator explicitly supplies an export.
    checks = str(ROOT / "checks")
    if checks not in sys.path:
        sys.path.insert(0, checks)
    try:
        import attempt_ledger
    except ImportError as error:
        raise DataError("PILOT_REGISTRY_DEPENDENCIES") from error

    return attempt_ledger


def registry_days(root, path, digest, previous, prior_digest, reports, *, declarations=None):
    """Run L21 on the full export, then project just the pilot's research jobs."""
    raw = verified(path, require_id(digest))
    earlier = verified(previous, require_id(prior_digest)) if previous is not None else None
    tools = ledger_tools()
    from registry_backup import RegistryClockError, RegistryJobError

    by_id = {morning.night_id(date.fromisoformat(d["day"])): d["day"] for d in reports["calendar"]}
    days = {d["day"]: d["checks"] for d in reports["calendar"]}
    try:
        ledger = tools.build(root, raw, declarations, previous=earlier)
    except RegistryJobError as exc:
        day = by_id.get(exc.job_id, exc.day)
        if exc.registry_location.get("archive") == "current" and day in days:
            raise DataError(f"PILOT_REGISTRY_MISMATCH {day}") from exc
        if isinstance(exc, RegistryClockError) and exc.registry_location.get("archive") == "current":
            raise DataError("PILOT_REGISTRY_CUTOFF") from exc
        raise
    # L21 omits progress (including failed and cancelled jobs). Read it from
    # the same verified bytes, never by reopening the mutable export path.
    archive = json.loads(raw, object_pairs_hook=morning.unique)
    published = {r["fingerprint"]: r["created_at"] for r in archive["results"]}
    selected = {}
    now = morning.timestamp(reports["checkedUtc"])
    for row in archive["jobs"]:
        spec = row["spec"]
        claimed = spec.get("day") if spec["mode"] == "research" else None
        day = by_id.get(row["id"])
        in_window = day is not None or claimed in days
        error = f"PILOT_REGISTRY_MISMATCH {day or claimed}" if in_window else "PILOT_REGISTRY_CUTOFF"
        created = morning.timestamp(row["created_at"], error)
        updated = morning.timestamp(row["updated_at"], error)
        morning.require(created <= updated <= now, error)
        if not in_window:
            continue
        morning.require(day == claimed and day not in selected, error)
        result = ledger["results"].get(row["fingerprint"])
        job = {key: row[key] for key in ("id", "dataset", "state", "attempts", "progress", "error")}
        job.update(created=created, updated=updated,
                   digest=result["digest"] if result else None,
                   variants=len(result["rows"]) if result else 0)
        morning.require(job["created"].astimezone(morning.NSK).date().isoformat() == day
                        and (job["state"] != "completed" or job["error"] is None), error)
        morning_calendar.check_attempt(job, None, error)
        if result is not None:
            # A unique night inserts a fresh row with now() at transaction
            # start. The fenced update samples clock_timestamp() later.
            stamp = morning.timestamp(published[row["fingerprint"]], error)
            morning.require(stamp <= updated, error)
            # Runner awaits its last Pulse before Complete starts. Every
            # reissue since a previous pulse must also fit *before* now(),
            # even when a stale running receipt was read after completion.
            publication = dict(job, updated=stamp)
            morning_calendar.check_attempt(publication, None, error)
            for check in days[day]:
                saved = check["job"]
                if saved is not None and saved["state"] == "running":
                    pulse = dict(saved, updated=morning.timestamp(saved["updated"], error))
                    morning_calendar.check_attempt(publication, pulse, error)
        selected[day] = job
    # Non-night jobs can reuse an existing result. Check its publication time
    # independently, without imposing the night-only lower bound.
    for stamp in published.values():
        morning.require(morning.timestamp(stamp, "PILOT_REGISTRY_CUTOFF") <= now,
                        "PILOT_REGISTRY_CUTOFF")
    info = dict(sha256=ledger["registry"], jobs=len(archive["jobs"]), inWindow=len(selected))
    if previous is not None:
        info["previousSha256"] = prior_digest
    return selected, info


def match_registry(row, final):
    # A missing entry in /api/state (last 100 jobs) is not evidence that
    # the registry is empty. Nor does an export prove a report was observed.
    day = row["day"]
    error = f"PILOT_REGISTRY_MISMATCH {day}"
    link = "NO_REGISTRY_JOB" if final is None else "NO_JOB_OBSERVED"
    for check in row["checks"]:
        saved = check["job"]
        if saved is None:
            continue
        seen = dict(saved, created=morning.timestamp(saved["created"]),
                    updated=morning.timestamp(saved["updated"]))
        morning.require(final is not None, error)
        if check["status"] in morning_calendar.TERMINAL:
            morning.require(seen == final, error)
            link = "TERMINAL_MATCH"
        else:
            morning.require(all(seen[k] == final[k] for k in ("id", "dataset", "created")), error)
            morning_calendar.check_attempt(final, seen, error)
            if link == "NO_JOB_OBSERVED":
                link = "INTERMEDIATE_ONLY"
    return dict(registryLink=link, registryState=final["state"] if final else None,
                registryAttempts=final["attempts"] if final else None)


def summarize_events(days, data, started, checked, digest, previous_digest):
    """Count declarations in the observed part of the 30 Novosibirsk dates."""
    first = date.fromisoformat(days[0]["day"])
    begin = max(started, datetime.combine(first, time.min, morning.NSK))
    finish = datetime.combine(first + len(days) * DAY, time.min, morning.NSK)
    counters = dict(rejected=0, withdrawn=0, pauses=0, resumes=0)
    totals = dict(counters, sha256=digest, sources=dict(manual=0, scheduled=0, unknown=0))
    if previous_digest is not None:
        totals["previousSha256"] = previous_digest
    daily = {day["day"]: counters.copy() for day in days}
    sources = {}
    carried = paused = False
    instant = ledger_tools().event_instant
    # L21 already checked the complete log and its job references. Read the
    # same bytes again for exact times, including those of origin declarations.
    for event in json.loads(data, object_pairs_hook=morning.unique):
        when, tick = instant(event["at"])
        morning.require((when, tick) <= (checked, 0), "PILOT_EVENTS_FUTURE")
        kind = event["kind"]
        if kind == "origin":
            # A later declaration can describe a job in the original window.
            sources[event["job"]] = event["source"]
            continue
        if when >= finish:
            continue
        if kind in ("pause", "resume"):
            paused = kind == "pause"
            if when < begin:
                carried = paused
        if when < begin:
            continue
        key = {"pause": "pauses", "resume": "resumes"}.get(kind, kind)
        daily[when.astimezone(morning.NSK).date().isoformat()][key] += 1
        totals[key] += 1
    totals.update(pausedAtStart=carried if checked >= begin else None,
                  pausedAtCutoff=paused if checked >= begin else None)
    for day in days:
        source = None
        if day["registryState"] is not None:
            source = sources.get(morning.night_id(date.fromisoformat(day["day"])), "unknown")
            totals["sources"][source] += 1
        day["events"] = dict(daily[day["day"]], source=source)
    return totals


def checklist(result, reports):
    """Identify evidence gaps for a human reviewer at the original read cutoff."""
    checked = morning.timestamp(result["checkedUtc"])
    calendar = result["calendar"]
    due = [day for day, report in zip(calendar, reports["calendar"], strict=True)
           if checked > morning.timestamp(report["deadlineUtc"])]
    registry = result.get("registry")
    declarations = registry is not None and "events" in registry
    missing = []
    if not result["morning"].get("replay", {}).get("days"):
        missing.append("MORNING_SNAPSHOTS")
    if not result["controls"].get("replay", {}).get("days"):
        missing.append("CONTROL_SNAPSHOTS")
    if registry is None:
        missing.append("REGISTRY")
    if not declarations:
        missing.append("EVENTS")

    # One entry per date, even for repeated receipts of the same job.
    # An unobserved retry is not evidence of a duplicate transaction.
    return dict(
        scope="DEMO_ONLY" if (result["morning"]["scope"] == "demo"
                              or result["controls"]["source"] == "synthetic") else "OBSERVATION",
        deadlinesPassed=len(due), remainingToThreshold=max(0, result["required"] - result["timelyTogether"]),
        missingEvidence=missing,
        missedDates=[d["day"] for d in due if not d["bothTimely"]],
        controlErrors=[d["day"] for d in calendar if d["controlErrors"]],
        controlRetries=[d["day"] for d in calendar if d["controlAttempts"] > 1],
        queueRetries=([d["day"] for d in calendar if (d["registryAttempts"] or 0) > 1]
                      if registry is not None else None),
        missingTerminal=([d["day"] for d in due if d["registryLink"] != "TERMINAL_MATCH"]
                         if registry is not None else None),
        unknownOrigins=([d["day"] for d in calendar if d["events"]["source"] == "unknown"]
                        if declarations else None),
        unexplainedDuplicates="MANUAL_REVIEW", unregisteredDecisions="MANUAL_REVIEW",
    )


def review(pilot, head, root, index, digest, *, registry=None, registry_digest=None, registry_root=None,
           previous_registry=None, previous_digest=None, events=None, event_digest=None,
           previous_events=None, previous_event_digest=None, html=None, control_root=None,
           include_checklist=False):
    morning.require((registry is None) == (registry_digest is None)
                    and (previous_registry is None) == (previous_digest is None)
                    and (registry is not None or all(arg is None for arg in (
                        registry_root, previous_registry, events, event_digest, previous_events, previous_event_digest
                    ))), "PILOT_REGISTRY_ARGUMENTS")
    require_id(head)
    require_id(digest)
    controls = observation.report(pilot, first_30=True, include_checked=True, daily_shadow=True,
                                  include_batches=control_root is not None)
    # An anchor anywhere in the chain would allow a stale revision.
    morning.require(head == controls["head"], "PILOT_HEAD")
    spec = controls["spec"]
    started = datetime.fromisoformat(spec["started"])
    first = date.fromisoformat(spec["first_report"])
    checked = datetime.fromisoformat(controls["checked_utc"])
    reports = morning_calendar.review(root, index, digest, first, include_jobs=registry is not None,
                                      checked=checked)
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
    result = dict(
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
    # Project only the evidence already verified by L27. Never read a second
    # copy of the index or repeat a calculation for each observed receipt.
    if "replay" in reports:
        result["morning"]["replay"] = reports["replay"]
        for day, report in zip(days, reports["calendar"], strict=True):
            if "verifiedSnapshot" in report:
                day["verifiedSnapshot"] = report["verifiedSnapshot"]
    if control_root is not None:
        result["controls"]["replay"] = replay_controls(control_root, controls, days, first)
    if registry is not None:
        # A restored L27 copy may omit snapshots or results belonging only
        # to other jobs. Resolve every registry dependency from one root.
        storage = (root if registry_root is None else registry_root).resolve()
        morning.require(storage.is_dir(), "PILOT_REGISTRY_ROOT")
        morning.require(reports["scope"] == "demo" or not (storage / "SYNTHETIC-DEMO.txt").exists(),
                        "PILOT_REGISTRY_SCOPE")
        data = ledger_tools().read_events(events, event_digest, previous_events, previous_event_digest)
        jobs, info = registry_days(storage, registry, registry_digest, previous_registry,
                                   previous_digest, reports, declarations=data)
        for day, report in zip(days, reports["calendar"], strict=True):
            day.update(match_registry(report, jobs.get(day["day"])))
        info["terminalMatches"] = sum(d["registryLink"] == "TERMINAL_MATCH" for d in days)
        if data is not None:
            info["events"] = summarize_events(days, data, started, checked,
                                               event_digest, previous_event_digest)
        result["registry"] = info
    if include_checklist:
        result["checklist"] = checklist(result, reports)
    if html is not None:
        # Use the verified read snapshots, including the balances at the end
        # of the first window. A second read could include newer events.
        from pilot_view import save
        save(html, result, reports, controls, protected=(pilot, root, registry_root, control_root))
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--pilot", type=Path, required=True, help="L48 journal directory")
    cli.add_argument("--control-root", type=Path, help="Reimport local L48 inbox and snapshots for days 1–30")
    cli.add_argument("--head", required=True, help="Pinned current L48 journal head")
    cli.add_argument("--root", type=Path, required=True, help="L27 report directory")
    cli.add_argument("--index", type=Path, required=True, help="L27 calendar index")
    cli.add_argument("--sha256", required=True, help="Pinned SHA-256 of the L27 index")
    cli.add_argument("--checklist", action="store_true",
                     help="List overdue dates, retries and missing evidence for manual review")
    cli.add_argument("--html", type=Path, metavar="PATH",
                     help="Write a new standalone .html outside the input directories")
    cli.add_argument("--registry", type=Path, help="Full registry export from the drained queue")
    cli.add_argument("--registry-sha256", help="Independently retained SHA-256 of the full export")
    cli.add_argument("--registry-root", type=Path, help="Registry snapshots and results (default: --root)")
    cli.add_argument("--previous-registry", type=Path, help="Older trusted export of the same queue")
    cli.add_argument("--previous-sha256", help="Independently retained SHA-256 of the older export")
    cli.add_argument("--events", type=Path, help="L21 operator declarations for this registry")
    cli.add_argument("--events-sha256", help="Pinned SHA-256 of the current event log")
    cli.add_argument("--previous-events", type=Path, help="Earlier version of the same event log")
    cli.add_argument("--previous-events-sha256", help="Pinned SHA-256 of the earlier event log")
    args = cli.parse_args(argv)
    try:
        result = review(args.pilot, args.head, args.root, args.index, args.sha256,
                        registry=args.registry, registry_digest=args.registry_sha256, registry_root=args.registry_root,
                        previous_registry=args.previous_registry, previous_digest=args.previous_sha256,
                        events=args.events, event_digest=args.events_sha256,
                        previous_events=args.previous_events, previous_event_digest=args.previous_events_sha256,
                        html=args.html, control_root=args.control_root, include_checklist=args.checklist)
    except DataError as error:
        code = str(error).partition(" ")[0]
        print(error if code == "PILOT_REGISTRY_MISMATCH" else code, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, ArithmeticError,
            AttributeError, RuntimeError):
        print("PILOT_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("DEMO_ONLY", "REVIEW_REQUIRED") else 1


if __name__ == "__main__":
    sys.exit(main())
