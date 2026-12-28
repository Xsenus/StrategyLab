"""Reconcile one interrupted DEMO job and one idle STOP refusal without a live service."""

import argparse
from contextlib import contextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_backup as registry  # noqa: E402
import registry_evidence  # noqa: E402
import dataset  # noqa: E402
from bundle_files import Members, regular  # noqa: E402
from dataset import verified  # noqa: E402
from idea_evidence import report_demo  # noqa: E402
from morning import timestamp  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

PHASES = ("before", "interrupted", "restarted", "expired", "recovered", "blocked", "resumed", "after")
LEASE = timedelta(seconds=30)
INPUT_ERRORS = registry.INPUT_ERRORS + (IndexError, ArithmeticError)


@contextmanager
def checking(stage, phase=None):
    """Attach only the check name and the expected phase, never file or record contents."""
    try:
        yield
    except INPUT_ERRORS as error:
        error.queue_location = {"stage": stage}
        if phase is not None:
            error.queue_location["phase"] = phase
        raise


def require(ok, code):
    if not ok:
        raise DataError(code)


def clock(value):
    return timestamp(value, "QUEUE_CLOCK")


def invalid_number(_):
    raise DataError("QUEUE_RECORD")


def load_evidence(directory, pins, digest, *, include_archive=False):
    # Record the output of each capture separately. Never discover a set by glob.
    with checking("pins"):
        raw = verified(regular(pins), digest)
        lines = raw.decode("ascii").splitlines()
        require(len(lines) == len(PHASES), "QUEUE_PINS")
        regular(directory, folder=True)
    records = {}
    for phase, line in zip(PHASES, lines):
        name = phase + ".json"
        with checking("pins", phase):
            require(re.fullmatch("[a-f0-9]{64}  " + re.escape(name), line), "QUEUE_PINS")
        with checking("observation", phase):
            data = verified(regular(directory / name), line[:64])
            records[phase] = json.loads(data, object_pairs_hook=registry.unique_fields, parse_constant=invalid_number)
    # Keep the UTF-8 bytes of doc::text. Re-encoding the parsed JSON with
    # Python would give a different digest from the one computed by PostgreSQL.
    for phase in ("before", "after"):
        with checking("snapshot", phase):
            text = records[phase]["registry"]
            require(isinstance(text, str), "QUEUE_SNAPSHOT_TEXT")
            if phase == "after":
                archive = text.encode("utf-8")
            records[phase]["registry"] = json.loads(text, object_pairs_hook=registry.unique_fields,
                                                     parse_constant=invalid_number)
    return (records, archive) if include_archive else records


def reconcile(root, before, after):
    for export in (before, after):
        require(set(export) == {"database", "role", "oid", "serverStarted", "observed", "registry"}
                and export["database"] == "strategylab_test" and export["role"] == "strategylab_test_app"
                and type(export["oid"]) is int and 0 < export["oid"] < 2**32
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
    with checking("registry"):
        archive, job, result = reconcile(root, records["before"], records["after"])
    results = {r["fingerprint"]: r for r in archive["results"]}
    # Explore progress is emitted after each variant and on final verification.
    count = result["variants"]
    progress_marks = {1, 95} | {3 + 85 * i // count for i in range(1, count + 1)}
    latest = clock(records["before"]["observed"])
    observed = {}
    for phase in PHASES[1:-1]:
        with checking("sequence", phase):
            event = records[phase]
            fields = {"owner", "begin", "end", "state"}
            if phase == "blocked":
                fields.update(("probe", "followup"))
            require(set(event) == fields, "QUEUE_RECORD")
            begin, end = clock(event["begin"]), clock(event["end"])
            owner = event["owner"]
            require(set(owner) == {"pid", "started"} and type(owner["pid"]) is int and 0 < owner["pid"] < 2**31
                    and clock(owner["started"]) <= begin and latest < begin <= end, "QUEUE_CLOCK")
            if phase == "interrupted":
                # The operator checks this listener before recording the baseline.
                require(clock(owner["started"]) <= latest, "QUEUE_RESTART")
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
                    # The worker commits its 95% pulse before Complete starts. A running
                    # row can still show 95% while that publication is uncommitted.
                    published = clock(result["created_at"])
                    require(latest < updated <= published and updated + LEASE >= begin
                            and (progress == 95 or begin <= published), "QUEUE_REISSUE")
            observed[phase] = row
            latest = end
    with checking("sequence", "after"):
        require(latest < clock(records["after"]["observed"]), "QUEUE_CLOCK")
    return dict(status="DEMO_CONSISTENT", accepted=False, conditions="operator_recorded", demo=True,
                job=job["id"], attempts=job["attempts"], dataset=job["dataset"], digest=result["digest"],
                fingerprint=result["fingerprint"], variants=result["variants"], newResults=1,
                blockedId=records["blocked"]["probe"]["request"]["id"])


def check_drill(after, digest, dev, drill):
    proof = registry_evidence.review(Path(dev[0]), dev[1], Path(drill[0]), drill[1], archive_digest=digest)
    require(proof["drill"] == "ROLLED_BACK" and proof["testOid"] == after["oid"], "QUEUE_DRILL_DATABASE")
    require(clock(after["observed"]) <= clock(proof["testStartedUtc"]), "QUEUE_DRILL_CLOCK")
    expected = dict(sha256=digest, jobs=len(after["registry"]["jobs"]), results=len(after["registry"]["results"]))
    require(proof["permanent"] == proof["restored"] == expected, "QUEUE_DRILL_ROWS")
    return dict(status="ROLLBACK_MATCH", serverVersionNum=proof["serverVersionNum"],
                devSha256=dev[1], testSha256=drill[1], assemblySha256=proof["build"]["assemblySha256"],
                permanent=expected, accepted=False)


def export_archive(directory, root, data):
    directory = directory.absolute()
    require(".." not in directory.parts and not directory.drive.startswith("\\")
            and not directory.is_relative_to(dataset.ROOT)
            and not directory.is_relative_to(root.absolute())
            and not os.path.lexists(directory), "QUEUE_EXPORT")
    dataset._release_parents(directory)
    dataset.publish(directory, {"queue.registry.local.json": data})


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("root", "evidence", "pins"):
        cli.add_argument("--" + name, required=True, type=Path)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--export-after", type=Path, help="New private directory for a test-only SQL restore")
    cli.add_argument("--dev", nargs=2, metavar=("DIRECTORY", "SHA256"))
    cli.add_argument("--drill", nargs=2, metavar=("DIRECTORY", "SHA256"))
    cli.add_argument("--diagnose", action="store_true", help="Identify the failing check and observation on error")
    args = cli.parse_args(argv)
    try:
        with checking("options"):
            require((args.dev is None) == (args.drill is None)
                    and not (args.dev and args.export_after), "QUEUE_OPTIONS")
        records, raw = load_evidence(args.evidence, args.pins, args.sha256, include_archive=True)
        result = review(args.root, records)
        digest = sha(raw)
        result.update(pins=args.sha256, archiveSha256=digest, drill=None)
        if args.export_after:
            with checking("export"):
                registry.verify(args.root, raw)
                export_archive(args.export_after, args.root, raw)
        elif args.dev:
            with checking("drill"):
                result["drill"] = check_drill(records["after"], digest, args.dev, args.drill)
    except INPUT_ERRORS as exc:
        if isinstance(exc, DataError):
            status = str(exc).split()[0]
        elif isinstance(exc, OSError):
            status = "SOURCE_UNAVAILABLE"
        else:
            status = "INVALID_DATA"
        result = dict(status=status)
        if args.diagnose:
            result.update(getattr(exc, "queue_location", {}))
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "DEMO_CONSISTENT" else 1


if __name__ == "__main__":
    sys.exit(main())
