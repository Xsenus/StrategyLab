"""Read-only review of the first thirty daily L27 morning reports."""

import argparse
from datetime import UTC, date, datetime, time, timedelta
import json
from pathlib import Path
import sys

import morning
from dataset import require_id, verified
from morning import NSK, require
from vision import DAY, DataError

DAYS = 30
MINIMUM = 29
# Registry.Claim uses a strict 30 s cutoff. PostgreSQL advances in microseconds.
MIN_REISSUE = timedelta(seconds=30, microseconds=1)
FIELDS = {"day", "state", "stateSha256", "observation"}
TERMINAL = {"COMPLETE", "CONTROL_ONLY", "cancelled", "failed"}


def check_attempt(job, previous, code):
    """Check progress and retries in registry order, independent of receipt read order."""
    attempts = job["attempts"]
    if job["state"] == "queued":
        # Claim recovers and reissues the single active job in one transaction.
        require(attempts == 0 and job["updated"] == job["created"], code)
    elif job["state"] != "cancelled":
        require(attempts > 0, code)
    # The first lease may begin at creation. A later heartbeat in that
    # attempt (or a subsequent one) moves the earliest possible reissue.
    since, attempt = job["created"], 1
    if previous is not None:
        require(previous["updated"] <= job["updated"] and previous["attempts"] <= attempts, code)
        # WorkerOutput forbids regressions. Only Claim resets progress on a new lease.
        if previous["attempts"] == attempts:
            require(previous["progress"] <= job["progress"], code)
        if previous["attempts"]:
            since, attempt = previous["updated"], previous["attempts"]
    expiries = max(0, attempts - attempt)
    if job["error"] == "INTERRUPTED":
        # The third expiry ends the job without incrementing attempts.
        require(job["state"] == "failed" and attempts == 3, code)
        expiries += 1
    require(job["updated"] - since >= expiries * MIN_REISSUE, code)


def state_file(folder, name):
    # The index can refer only to local state files next to it or below it.
    require(isinstance(name, str) and name.endswith(".json") and ":" not in name
            and "\\" not in name and not Path(name).anchor
            and all(part not in ("", ".", "..") for part in name.split("/")), "CALENDAR_PATH")
    path = folder / name
    require(path.resolve() == path and path.is_file(), "CALENDAR_PATH")
    return path


def read_entry(root, folder, item, day, demo, now):
    state = state_file(folder, item["state"])
    night = require_id(item["nightEvidence"]) if "nightEvidence" in item else None
    check = morning.verify_observation(
        root, state, item["stateSha256"], day, demo, item["observation"], night,
    )
    obs = check["observation"]
    require(obs["demo"] is demo, "CALENDAR_SCOPE")
    stamp = morning.timestamp(obs["observedUtc"])
    require(datetime.combine(day, time.min, NSK) <= stamp <= now, "CALENDAR_CLOCK")
    data = dict(status=obs["status"], observedUtc=obs["observedUtc"],
                byDeadline=obs["observedByDeadline"], observation=obs["sha256"],
                receipt=obs["receipt"], stateSha256=item["stateSha256"])
    if night:
        data["nightEvidence"] = night
    note = morning.artifact(root / "morning" / obs["receipt"], "receipt.json", obs["receipt"])
    return stamp, data, note["job"]


def replay_days(root, calendar, pins):
    # daily() already checked every observation and established one terminal
    # job per date. Re-read its pinned artifact once, including late reports
    # and completed control-only runs, regardless of the timing verdict.
    jobs = {str(day): job for day, entries in calendar.items() for _, _, job in entries
            if job is not None and job["state"] == "completed"}
    require(isinstance(pins, dict) and pins.keys() == jobs.keys(), "CALENDAR_SNAPSHOTS")
    releases = {}
    for day, job in jobs.items():
        require(pins[day] == job["dataset"], f"MORNING_SNAPSHOT_ID@{day}")
        releases.setdefault(job["dataset"], []).append(day)
    # Check all pins before reading any prices. Keep only one development
    # release in memory and never follow the latest pointer.
    variants = 0
    for version, dates in releases.items():
        day = dates[0]
        try:
            series = morning.load_snapshot(root, version)
            for day in dates:
                # Receipts omit the fixed spec checked by morning.select.
                job = dict(jobs[day], spec=dict(morning.NIGHT, day=day))
                _, ideas, _ = morning.read_results(root, job, series)
                variants += len(ideas)
        except DataError as error:
            raise DataError(f"{str(error).split()[0]}@{day}") from error
    return dict(days=len(jobs), versions=len(releases), variants=variants)


def daily(day, entries, now):
    deadline = datetime.combine(day, time(3), UTC)
    # A new observation of identical work is not a new successful day.
    entries.sort(key=lambda e: (e[0], e[1]["observation"]))
    identity = terminal = None
    checks = []
    updates = []
    for _, data, job in entries:
        if job is not None:
            job = dict(job, created=morning.timestamp(job["created"]),
                       updated=morning.timestamp(job["updated"]))
            key = job["id"], job["dataset"], job["created"]
            require(identity is None or identity == key, "CALENDAR_CONFLICT")
            identity = key
            if data["status"] in TERMINAL:
                require(terminal is None or terminal == job, "CALENDAR_CONFLICT")
                terminal = job
            else:
                updates.append(job)
        checks.append(data)
    # Repeated terminal observations represent the same transition.
    # Pulses can share a microsecond. Order ties by progress within the attempt,
    # but keep the terminal transition last even when it has the same timestamp.
    updates.sort(key=lambda j: (j["updated"], j["attempts"], j["progress"]))
    if terminal is not None:
        updates.append(terminal)
    previous = None
    for job in updates:
        check_attempt(job, previous, "CALENDAR_CONFLICT")
        previous = job
    complete = next((c for c in checks if c["status"] == "COMPLETE"), None)
    if complete:
        status = "TIMELY" if complete["byDeadline"] else "LATE"
    elif now < datetime.combine(day, time.min, NSK):
        status = "UPCOMING"
    elif now <= deadline:
        status = "PENDING"
    else:
        status = "INCOMPLETE" if checks else "MISSING_EVIDENCE"
    return dict(day=str(day), status=status, deadlineUtc=deadline.isoformat(),
                firstCompleteUtc=complete["observedUtc"] if complete else None, checks=checks)


def review(root, index, digest, first, *, include_jobs=False, checked=None):
    # With a control journal, use its read time even if a deadline passes
    # while restoring the first month. The standalone command samples UTC here.
    now = morning.utc_clock() if checked is None else checked
    root = root.resolve()
    folder = index.resolve().parent
    book = json.loads(verified(index, digest), object_pairs_hook=morning.unique)
    fields = {"schema", "firstDay", "scope", "observations"}
    require(isinstance(book, dict) and book.get("scope") in ("demo", "observation")
            and isinstance(book.get("observations"), list), "CALENDAR_INDEX")
    replay = book.get("schema") == "morning-calendar-v2"
    require((replay and set(book) == fields | {"snapshots"})
            or (book.get("schema") == "morning-calendar-v1" and set(book) == fields), "CALENDAR_INDEX")
    require(book["firstDay"] == str(first), "CALENDAR_START")
    demo = book["scope"] == "demo"
    require(demo or not (root / "SYNTHETIC-DEMO.txt").exists(), "CALENDAR_SCOPE")
    calendar = {first + i * DAY: [] for i in range(DAYS)}
    seen = set()
    for item in book["observations"]:
        require(isinstance(item, dict) and set(item) in (FIELDS, FIELDS | {"nightEvidence"}),
                "CALENDAR_ENTRY")
        day = date.fromisoformat(item["day"])
        require(str(day) == item["day"] and day in calendar, "CALENDAR_DAY")
        key = require_id(item["observation"])
        require(key not in seen, "CALENDAR_DUPLICATE")
        seen.add(key)
        stamp, check, job = read_entry(root, folder, item, day, demo, now)
        if include_jobs:
            # Expose only the already verified receipt job to the pilot cross-check.
            check["job"] = job
        calendar[day].append((stamp, check, job))
    days = [daily(day, entries, now) for day, entries in calendar.items()]
    timely = sum(row["status"] == "TIMELY" for row in days)
    any_timely = sum(any(c["byDeadline"] for c in row["checks"]) for row in days)
    if now <= datetime.fromisoformat(days[-1]["deadlineUtc"]):
        status = "IN_PROGRESS"
    elif timely < MINIMUM:
        status = "TIMING_FAILED"
    else:
        status = "DEMO_ONLY" if demo else "REVIEW_REQUIRED"
    result = dict(schema="morning-review-v2" if replay else "morning-review-v1",
                  indexSha256=digest, scope=book["scope"], checkedUtc=now.isoformat(),
                  firstDay=str(first), lastDay=days[-1]["day"], required=MINIMUM,
                  daysWithTimelyReport=any_timely, timelyCompleteDays=timely,
                  observations=len(seen), status=status, accepted=False, calendar=days)
    if replay:
        result["replay"] = replay_days(root, calendar, book["snapshots"])
        for row in days:
            if row["day"] in book["snapshots"]:
                row["verifiedSnapshot"] = book["snapshots"][row["day"]]
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--index", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Pinned SHA-256 of the index")
    cli.add_argument("--first-day", type=date.fromisoformat, required=True,
                     help="Original first report day from the pilot registration")
    args = cli.parse_args(argv)
    try:
        result = review(args.root, args.index, args.sha256, args.first_day)
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError, AttributeError, RuntimeError):
        print("CALENDAR_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("DEMO_ONLY", "REVIEW_REQUIRED") else 1


if __name__ == "__main__":
    sys.exit(main())
