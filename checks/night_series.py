"""Preserve local L28 observations and recheck three nights without a running panel."""

import argparse
from datetime import date, timedelta
from http.client import HTTPException
import json
from pathlib import Path
import subprocess
import sys
import uuid

import night_audit as night
from night_audit import AuditError, parse, require, timestamp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dataset import DEMO_MARKER, PROFILE, publish, require_id, verified  # noqa: E402
from idea_evidence import check_report_scope, release_demo  # noqa: E402
from vision import DataError, SYMBOLS, encode, sha  # noqa: E402

CASES = {"normal", "offline", "restart"}
SCOPES = ("demo", "observation")


def check_scope(root, scope):
    require(scope in SCOPES, "INVALID_SCOPE")
    if scope == "observation":
        try:
            (root / DEMO_MARKER).lstat()
        except FileNotFoundError:
            return
        raise AuditError("SCOPE_MISMATCH")


def directory(root, digest):
    return root / "reports" / "night-evidence" / require_id(digest)


def local_file(root, path, *, optional=False):
    # A relocated snapshot may have a different root. Do not follow links out.
    require(path.resolve().is_relative_to(root.resolve()), "OUTSIDE_ROOT")
    if optional:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
    require(path.is_file(), "FILE_MISSING")
    return path


def manifest_source(root, version):
    """Old replay bundles may have only reports. Never substitute the current release."""
    path = root / "versions" / require_id(version) / "manifest.json"
    if local_file(root, path, optional=True) is None:
        return "UNCONFIRMED"
    release = parse(verified(path, version))
    require(isinstance(release, dict) and release.get("profile") == PROFILE
            and isinstance(release.get("series"), dict) and set(release["series"]) == set(SYMBOLS),
            "INVALID_MANIFEST")
    parts = [release]
    for entry in release["series"].values():
        require(isinstance(entry, dict) and isinstance(entry.get("pages"), list), "INVALID_MANIFEST")
        parts.append(entry)
        parts.extend(entry["pages"])
    usage = release.get("usage", "")
    require(isinstance(usage, str) and all(isinstance(p, dict) and type(p.get("demo", False)) is bool
                                          for p in parts), "INVALID_MANIFEST")
    try:
        demo = release_demo(release, "SCOPE_MISMATCH")
    except DataError:
        # Structure was checked above. Conflicting DEMO labels still block
        # observation and must also be visible in the readiness diagnostic.
        return "DEMO"
    return "DEMO" if demo else "MANIFEST_CHECKED"


def observation_source(root, summary):
    # These labels travel with the report even if its version tree was omitted.
    try:
        check_report_scope(summary, False, "SCOPE_MISMATCH")
    except DataError as exc:
        raise AuditError("SCOPE_MISMATCH") from exc
    source = manifest_source(root, summary["dataset"])
    require(source != "DEMO", "SCOPE_MISMATCH")
    return source


def review_one(root, record):
    require(set(record) == {"schema", "scope", "task", "test", "job", "origin"}
            and type(record["schema"]) is int and record["schema"] == 1, "INVALID_RECORD")
    check_scope(root, record["scope"])
    job = record["job"]
    folder = root / "search" / require_id(job["digest"])
    summary = None

    def read(path):
        nonlocal summary
        if path == "state":
            return encode({"test": record["test"], "jobs": [job]})
        # audit() builds the URL from a verified daily UUID and a validated variant ID.
        name = "summary" if "/variants/" not in path else path.rsplit("/", 1)[1]
        file = local_file(root, folder / (name + ".json"))
        raw = file.read_bytes()
        if name == "summary":
            summary = raw
        return raw  # audit() compares these exact bytes with the pinned hashes

    report = night.audit(record["task"], read, lambda _: record["origin"])
    require(report["status"] == "MATCH", report["status"])
    data = parse(summary)
    previous = data["research"]["previous"]
    require(isinstance(previous, list) and all(isinstance(k, str) and k in night.RULES for k in previous)
            and len(previous) == len(set(previous)), "INVALID_HISTORY")
    selected = {row["id"] for row in data["rows"]}
    require(selected.isdisjoint(previous), "REPEATED_IDEA")
    source = observation_source(root, data) if record["scope"] == "observation" else "DEMO_SCOPE"
    return report, set(previous), selected, source


def capture(root, scope, task, read=night.get, load=night.receipt):
    """Use one snapshot of state and one receipt for both live and offline checks."""
    check_scope(root, scope)
    record = dict(schema=1, scope=scope, task=task)

    def console(path):
        raw = read(path)
        if path == "state":
            # Keep only the matching job after audit has checked all visible IDs.
            state = parse(raw)
            record.update(test=state["test"], jobs=state["jobs"])
        return raw

    def origin(key):
        proof = load(key)
        record["origin"] = {k: proof[k] for k in ("id", "dataset", "created", "pid", "started")}
        return proof

    report = night.audit(task, console, origin)
    require(report["status"] == "MATCH", report["status"])
    job = next(item for item in record.pop("jobs") if item["id"] == report["job"])
    record["job"] = {k: job[k] for k in ("id", "spec", "dataset", "state", "attempts", "variants",
                                         "created", "updated", "digest")}
    for field in ("progress", "error"):
        if field in job:
            record["job"][field] = job[field]
    # Bind the archive to the same files as the GET result before publishing.
    local, _, _, source = review_one(root, record)
    require(local == report, "LOCAL_MISMATCH")
    require(source != "UNCONFIRMED", "MANIFEST_MISSING")
    raw = encode(record)
    digest = sha(raw)
    target = directory(root, digest)
    require(target.resolve().is_relative_to(root.resolve()), "OUTSIDE_ROOT")
    publish(target, {"night.json": raw})
    return dict(status="CAPTURED", scope=scope, sourceCheck=source, day=job["spec"]["day"],
                scheduleCheck=report["scheduleCheck"], instance=report["instance"], job=report["job"],
                evidence=digest)


def verify_case(item, report):
    case = item["case"]
    fields = {"day", "case", "instance", "evidence"}
    require(case in CASES and set(item) == (fields if case == "normal" else fields | {"from", "until"}),
            "INVALID_CASE")
    instance = uuid.UUID(item["instance"])
    require(str(instance) == item["instance"] == report["instance"]
            and instance.int != 0, "INSTANCE_MISMATCH")
    require(timestamp(report["planned"]).date().isoformat() == item["day"], "DAY_MISMATCH")
    if case == "normal":
        require(report["attempts"] == 1, "UNEXPLAINED_RETRY")
        return
    start, end = timestamp(item["from"]), timestamp(item["until"])
    created, updated = timestamp(report["jobCreated"]), timestamp(report["jobUpdated"])
    if case == "offline":
        require(start <= created < updated <= end, "OUTAGE_WINDOW")
        require(report["attempts"] == 1, "UNEXPLAINED_RETRY")
    else:
        require(created < start < end < updated, "RESTART_WINDOW")
        require(report["attempts"] == 2, "RESTART_ATTEMPTS")


def check_registry(root, observed, registry, digest, previous, previous_digest, *, restart):
    """Match the captured rows to the same pinned bytes checked by L21, without publishing a ledger."""
    # A basic three-night replay should not need the numerical engine.
    try:
        from attempt_ledger import build
        from morning import timestamp as job_time
        from registry_backup import NightIdentityError, RegistryClockError
    except ImportError as exc:
        raise AuditError("REGISTRY_DEPENDENCIES") from exc

    raw = verified(registry, require_id(digest))
    earlier = verified(previous, require_id(previous_digest)) if previous is not None else None
    try:
        ledger = build(root, raw, previous=earlier)
    except (NightIdentityError, RegistryClockError) as exc:
        if exc.registry_location.get("archive") == "current" and any(
                r["job"]["spec"]["day"] == exc.day or r["job"]["id"] == exc.job_id for r in observed):
            raise AuditError("NIGHT_REGISTRY_MISMATCH") from exc
        raise
    # build() verifies all result links, uniqueness per research day (even
    # failed jobs), and the exclusions up to and including the first night.
    requests = {request["id"]: request for request in ledger["requests"]}
    # Each research day has a fresh result. Its now() is the start of
    # Complete's transaction, before the guarded clock_timestamp() update.
    # A grid job may instead reuse a result from an earlier transaction.
    published = {row["fingerprint"]: row["created_at"] for row in parse(raw)["results"]}

    # PostgreSQL and the corresponding launcher receipt use microseconds.
    # Reject sub-microsecond changes before fromisoformat can truncate them.
    def instant(value):
        return job_time(value, "NIGHT_REGISTRY_MISMATCH")

    for record in observed:
        job = record["job"]
        entry = requests.get(job["id"])
        created, updated = instant(job["created"]), instant(job["updated"])
        earliest = created + night.MIN_REISSUE * (job["attempts"] - 1)
        require(entry is not None and entry["state"] == "completed" and entry["reason"] is None
                and night.same_spec(entry["spec"], job["spec"]) and entry["dataset"] == job["dataset"]
                and entry["executions"] == job["attempts"] and entry["published"] == job["variants"]
                and instant(entry["created"]) == created == instant(record["origin"]["created"])
                and instant(entry["updated"]) == updated
                and earliest <= instant(published[entry["result"]]) <= updated
                and ledger["results"][entry["result"]]["digest"] == job["digest"],
                "NIGHT_REGISTRY_MISMATCH")
        if job["spec"]["day"] == restart["day"]:
            # The successful attempt was already publishing. A later stop
            # cannot explain why it had to take over the first attempt.
            # Another worker may take over before the original one returns.
            require(timestamp(restart["from"]) <= night.job_timestamp(published[entry["result"]]),
                    "RESTART_AFTER_RESULT")
    receipt = dict(checkedRegistry=ledger["registry"], registryJobs=len(requests))
    if previous is not None:
        receipt["checkedPreviousRegistry"] = previous_digest
    return receipt


def review(root, journal, digest, *, registry=None, registry_digest=None,
           previous_registry=None, previous_digest=None):
    require((registry is None) == (registry_digest is None)
            and (previous_registry is None) == (previous_digest is None)
            and (previous_registry is None or registry is not None), "REGISTRY_ARGUMENTS")
    book = parse(verified(journal, digest))
    require(set(book) == {"schema", "scope", "nights"} and type(book["schema"]) is int
            and book["schema"] == 1 and book["scope"] in SCOPES, "INVALID_JOURNAL")
    items = book["nights"]
    require(isinstance(items, list) and len(items) == 3, "NIGHT_COUNT")
    cases = {item["case"]: item for item in items}
    require(cases.keys() == CASES, "CASE_COUNT")
    first = date.fromisoformat(items[0]["day"])
    seen = set()
    known = None
    summaries, observed = [], []
    reports = {}
    for offset, item in enumerate(items):
        require(item["day"] == (first + timedelta(days=offset)).isoformat(), "DAY_SEQUENCE")
        key = item["evidence"]
        file = local_file(root, directory(root, key) / "night.json")
        record = parse(verified(file, key))
        require(record["scope"] == book["scope"], "SCOPE_MISMATCH")
        report, previous, selected, source = review_one(root, record)
        verify_case(item, report)
        require(report["instance"] not in seen, "REUSED_INSTANCE")
        seen.add(report["instance"])
        require(known is None or previous == known, "HISTORY_GAP")
        known = previous | selected
        observed.append(record)
        reports[item["case"]] = report
        summaries.append(dict(day=item["day"], case=item["case"], job=report["job"], sourceCheck=source,
                              scheduleCheck=report["scheduleCheck"], attempts=report["attempts"],
                              variants=report["variants"], digest=report["digest"]))
    outage, normal = cases["offline"], reports["normal"]
    require(timestamp(outage["until"]) <= timestamp(normal["jobCreated"])
            or timestamp(normal["jobUpdated"]) <= timestamp(outage["from"]), "OUTAGE_CONFLICT")
    # Operator statements about connectivity / interruption are not telemetry.
    unchecked = any(s["sourceCheck"] == "UNCONFIRMED" for s in summaries)
    result = dict(status="DEMO_CONSISTENT" if book["scope"] == "demo" else "REVIEW_REQUIRED",
                  sourceCheck="UNCONFIRMED" if unchecked else summaries[0]["sourceCheck"],
                  journal=digest, nights=summaries, conditions="operator_declared", accepted=False)
    if registry is not None:
        result.update(check_registry(root, observed, registry, registry_digest, previous_registry, previous_digest,
                                     restart=cases["restart"]))
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    save = commands.add_parser("capture")
    save.add_argument("--scope", choices=SCOPES, default="demo")
    check = commands.add_parser("review")
    check.add_argument("--journal", type=Path, required=True)
    check.add_argument("--sha256", required=True)
    check.add_argument("--registry", type=Path, help="Full registry export after the third night")
    check.add_argument("--registry-sha256", help="Independently retained SHA-256 of the full export")
    check.add_argument("--previous-registry", type=Path, help="Older trusted export of the same queue")
    check.add_argument("--previous-sha256", help="Independently retained SHA-256 of the older export")
    for parser in (save, check):
        parser.add_argument("--root", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        if args.action == "capture":
            result = capture(args.root, args.scope, night.task_info())
        else:
            result = review(args.root, args.journal, args.sha256, registry=args.registry,
                            registry_digest=args.registry_sha256, previous_registry=args.previous_registry,
                            previous_digest=args.previous_sha256)
    except AuditError as exc:
        result = dict(status=str(exc))
    except DataError as exc:
        result = dict(status=str(exc).split()[0])
    except (OSError, HTTPException, subprocess.SubprocessError):
        result = dict(status="SOURCE_UNAVAILABLE")
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
        result = dict(status="INVALID_DATA")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("CAPTURED", "DEMO_CONSISTENT", "REVIEW_REQUIRED") else 1


if __name__ == "__main__":
    sys.exit(main())
