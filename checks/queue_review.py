"""Reconcile one interrupted DEMO job and one idle STOP refusal without a live service."""

import argparse
from datetime import timedelta
import json
from pathlib import Path
import re
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_backup as registry  # noqa: E402
from bundle_files import Members, regular  # noqa: E402
from dataset import verified  # noqa: E402
from idea_evidence import report_demo  # noqa: E402
from morning import timestamp  # noqa: E402
from vision import DataError, encode  # noqa: E402

PHASES = ("before", "interrupted", "restarted", "expired", "recovered", "blocked", "resumed", "after")
LEASE = timedelta(seconds=30)


def require(ok, code):
    if not ok:
        raise DataError(code)


def clock(value):
    return timestamp(value, "QUEUE_CLOCK")


def invalid_number(_):
    raise DataError("QUEUE_RECORD")


def load_evidence(directory, pins, digest):
    # Record the output of each capture separately. Never discover a set by glob.
    raw = verified(regular(pins), digest)
    lines = raw.decode("ascii").splitlines()
    require(len(lines) == len(PHASES), "QUEUE_PINS")
    regular(directory, folder=True)
    records = {}
    for phase, line in zip(PHASES, lines):
        name = phase + ".json"
        require(re.fullmatch("[a-f0-9]{64}  " + re.escape(name), line), "QUEUE_PINS")
        data = verified(regular(directory / name), line[:64])
        records[phase] = json.loads(data, object_pairs_hook=registry.unique_fields, parse_constant=invalid_number)
    return records


def reconcile(root, before, after):
    for export in (before, after):
        require(set(export) == {"database", "role", "oid", "serverStarted", "observed", "registry"}
                and export["database"] == "strategylab_test" and export["role"] == "strategylab_test_app"
                and type(export["oid"]) is int and export["oid"] > 0
                and clock(export["serverStarted"]) <= clock(export["observed"]), "QUEUE_DATABASE")
    require(before["oid"] == after["oid"] and before["serverStarted"] == after["serverStarted"],
            "QUEUE_DATABASE")
    earlier = before["registry"]
    # Only the baseline may be a truly empty test database.
    empty = encode(earlier) == encode(dict(schema=1, jobs=[], results=[]))
    archive, _ = registry.verify_registry(root, encode(after["registry"]),
                                          previous=None if empty else encode(earlier), allow_unpublished=True)
    start = clock(before["observed"])
    require(all(clock(j["updated_at"]) <= start for j in earlier["jobs"]), "QUEUE_CLOCK")
    old_ids = {j["id"] for j in earlier["jobs"]}
    new = [j for j in archive["jobs"] if j["id"] not in old_ids]
    require(len(new) == 1, "QUEUE_JOBS")
    job = new[0]
    require(job["state"] == "completed" and job["attempts"] == 2 and job["error"] is None
            and job["spec"]["mode"] == "explore" and clock(job["created_at"]) > start, "QUEUE_RECOVERY")
    old_keys = {r["fingerprint"] for r in earlier["results"]}
    new_results = [r for r in archive["results"] if r["fingerprint"] not in old_keys]
    # A legal cache hit cannot demonstrate a new publication under a second lease.
    require(len(new_results) == 1 and new_results[0]["fingerprint"] == job["fingerprint"], "QUEUE_PUBLICATION")
    result = new_results[0]
    digest = result["digest"]
    summary = json.loads(verified(Members(root, None, {}) / "search" / digest / "summary.json", digest))
    require(report_demo(summary, "QUEUE_DEMO"), "QUEUE_DEMO")
    return archive, job, result


def check_window(state, archive, job, results, stopped):
    require(state["test"] is True and state["queueStopped"] is stopped, "QUEUE_GATE")
    profile = [p for p in state["datasets"] if p["mode"] == "explore"]
    require(len(profile) == 1 and profile[0]["ready"] is True and profile[0]["demo"] is True
            and profile[0]["id"] == job["dataset"], "QUEUE_DEMO")
    # The panel only exposes 100 jobs. Compare their IDs, order and every RunInfo
    # field, allowing a tie at the SQL LIMIT boundary. Use full exports for absences.
    jobs = {row["id"]: row for row in archive["jobs"]}
    rows = state["jobs"]
    expected = sorted((clock(j["created_at"]) for j in jobs.values()), reverse=True)[:100]
    require(isinstance(rows, list) and len(rows) == len(expected)
            and len({r["id"] for r in rows}) == len(rows) and rows[0]["id"] == job["id"], "QUEUE_WINDOW")
    for row, created in zip(rows, expected):
        source = jobs.get(row["id"])
        require(source and created == clock(row["created"]) == clock(source["created_at"]), "QUEUE_WINDOW")
        result = results.get(source["fingerprint"], {})
        if row is rows[0] and row["state"] == "running":
            continue
        fields = dict(state=source["state"], attempts=source["attempts"], progress=source["progress"],
                      error=source["error"], digest=result.get("digest"), variants=result.get("variants", 0))
        check_job(row, source, fields)
        require(clock(row["updated"]) == clock(source["updated_at"]), "QUEUE_WINDOW")
    return rows[0]


def check_job(row, job, fields):
    # Canonical JSON comparison also distinguishes booleans and floating point counts.
    expected = dict(id=job["id"], dataset=job["dataset"], spec=job["spec"],
                    created=row["created"], updated=row["updated"], **fields)
    require(encode(row) == encode(expected), "QUEUE_JOB")


def check_probe(probe, archive, job):
    key = probe["request"]["id"]
    ident = uuid.UUID(key)
    require(ident.int and str(ident) == key and all(j["id"] != key for j in archive["jobs"]), "QUEUE_BLOCKED_ID")
    expected = dict(request=dict(id=key, spec=job["spec"]), status=409, response=dict(error="BUSY"), lookup=404)
    require(encode(probe) == encode(expected), "QUEUE_PROBE")


def review(root, records):
    archive, job, result = reconcile(root, records["before"], records["after"])
    results = {r["fingerprint"]: r for r in archive["results"]}
    # Explore progress is emitted after each variant and on final verification.
    count = result["variants"]
    progress_marks = {1, 95} | {3 + 85 * i // count for i in range(1, count + 1)}
    latest = clock(records["before"]["observed"])
    observed = {}
    for phase in PHASES[1:-1]:
        event = records[phase]
        fields = {"owner", "begin", "end", "state"}
        if phase == "blocked":
            fields.update(("probe", "followup"))
        require(set(event) == fields, "QUEUE_RECORD")
        begin, end = clock(event["begin"]), clock(event["end"])
        owner = event["owner"]
        require(set(owner) == {"pid", "started"} and type(owner["pid"]) is int and owner["pid"] > 0
                and clock(owner["started"]) <= begin and latest < begin <= end, "QUEUE_CLOCK")
        if phase == "interrupted":
            require(clock(owner["started"]) <= clock(job["created_at"]), "QUEUE_RESTART")
        elif phase == "restarted":
            # Windows may reuse a PID. Require a fresh listener creation time.
            require(clock(owner["started"]) > latest, "QUEUE_RESTART")
        else:
            require(owner == records["restarted"]["owner"], "QUEUE_RESTART")
        stopped = phase not in ("recovered", "resumed")
        row = check_window(event["state"], archive, job, results, stopped)
        updated = clock(row["updated"])
        require(clock(job["created_at"]) <= updated <= end, "QUEUE_CLOCK")
        if phase in ("blocked", "resumed"):
            require(row["state"] == "completed" and updated <= begin, "QUEUE_IDLE")
            if phase == "blocked":
                check_probe(event["probe"], archive, job)
                followup = check_window(event["followup"], archive, job, results, True)
                require(followup == row, "QUEUE_IDLE")
        else:
            progress = row["progress"]
            require(type(progress) is int and progress in progress_marks, "QUEUE_PROGRESS")
            check_job(row, job, dict(state="running", attempts=2 if phase == "recovered" else 1,
                                     progress=progress, error=None, digest=None, variants=0))
            if phase == "interrupted":
                require(1 < progress < 88 and updated + LEASE >= begin, "QUEUE_INTERRUPT")
            elif phase == "restarted":
                previous = observed["interrupted"]
                require(clock(previous["updated"]) <= updated <= clock(owner["started"])
                        and progress >= previous["progress"], "QUEUE_RESTART")
            elif phase == "expired":
                require(row == observed["restarted"] and updated + LEASE < begin, "QUEUE_EXPIRY")
            else:
                require(latest < updated <= clock(result["created_at"]) and updated + LEASE >= begin,
                        "QUEUE_REISSUE")
        observed[phase] = row
        latest = end
    require(latest < clock(records["after"]["observed"]), "QUEUE_CLOCK")
    return dict(status="DEMO_CONSISTENT", accepted=False, conditions="operator_recorded", demo=True,
                job=job["id"], attempts=job["attempts"], dataset=job["dataset"], digest=result["digest"],
                fingerprint=result["fingerprint"], variants=result["variants"], newResults=1,
                blockedId=records["blocked"]["probe"]["request"]["id"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("root", "evidence", "pins"):
        cli.add_argument("--" + name, required=True, type=Path)
    cli.add_argument("--sha256", required=True)
    args = cli.parse_args(argv)
    try:
        result = review(args.root, load_evidence(args.evidence, args.pins, args.sha256))
        result["pins"] = args.sha256
    except DataError as exc:
        result = dict(status=str(exc).split()[0])
    except OSError:
        result = dict(status="SOURCE_UNAVAILABLE")
    except registry.INPUT_ERRORS + (IndexError, ArithmeticError):
        result = dict(status="INVALID_DATA")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "DEMO_CONSISTENT" else 1


if __name__ == "__main__":
    sys.exit(main())
