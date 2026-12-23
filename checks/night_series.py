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
from dataset import publish, require_id, verified  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

CASES = {"normal", "offline", "restart"}
SCOPES = ("demo", "observation")


def check_scope(root, scope):
    require(scope in SCOPES, "INVALID_SCOPE")
    require(scope == "demo" or not (root / "SYNTHETIC-DEMO.txt").exists(), "SCOPE_MISMATCH")


def directory(root, digest):
    return root / "reports" / "night-evidence" / require_id(digest)


def local_file(root, path):
    # A relocated snapshot may have a different root. Do not follow links out.
    require(path.resolve().is_relative_to(root.resolve()), "OUTSIDE_ROOT")
    require(path.is_file(), "FILE_MISSING")
    return path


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
    return report, set(previous), selected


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
    # Bind the archive to the same files as the GET result before publishing.
    require(review_one(root, record)[0] == report, "LOCAL_MISMATCH")
    raw = encode(record)
    digest = sha(raw)
    target = directory(root, digest)
    require(target.resolve().is_relative_to(root.resolve()), "OUTSIDE_ROOT")
    publish(target, {"night.json": raw})
    return dict(status="CAPTURED", scope=scope, day=job["spec"]["day"],
                instance=report["instance"], job=report["job"], evidence=digest)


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


def review(root, journal, digest):
    book = parse(verified(journal, digest))
    require(set(book) == {"schema", "scope", "nights"} and type(book["schema"]) is int
            and book["schema"] == 1 and book["scope"] in SCOPES, "INVALID_JOURNAL")
    items = book["nights"]
    require(isinstance(items, list) and len(items) == 3, "NIGHT_COUNT")
    require({item["case"] for item in items} == CASES, "CASE_COUNT")
    first = date.fromisoformat(items[0]["day"])
    seen = set()
    known = None
    summaries = []
    for offset, item in enumerate(items):
        require(item["day"] == (first + timedelta(days=offset)).isoformat(), "DAY_SEQUENCE")
        key = item["evidence"]
        file = local_file(root, directory(root, key) / "night.json")
        record = parse(verified(file, key))
        require(record["scope"] == book["scope"], "SCOPE_MISMATCH")
        report, previous, selected = review_one(root, record)
        verify_case(item, report)
        require(report["instance"] not in seen, "REUSED_INSTANCE")
        seen.add(report["instance"])
        require(known is None or previous == known, "HISTORY_GAP")
        known = previous | selected
        summaries.append(dict(day=item["day"], case=item["case"], job=report["job"],
                              attempts=report["attempts"], variants=report["variants"],
                              digest=report["digest"]))
    # Operator statements about connectivity / interruption are not telemetry.
    return dict(status="DEMO_CONSISTENT" if book["scope"] == "demo" else "REVIEW_REQUIRED",
                journal=digest, nights=summaries, conditions="operator_declared", accepted=False)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    save = commands.add_parser("capture")
    save.add_argument("--scope", choices=SCOPES, default="demo")
    check = commands.add_parser("review")
    check.add_argument("--journal", type=Path, required=True)
    check.add_argument("--sha256", required=True)
    for parser in (save, check):
        parser.add_argument("--root", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        if args.action == "capture":
            result = capture(args.root, args.scope, night.task_info())
        else:
            result = review(args.root, args.journal, args.sha256)
    except AuditError as exc:
        result = dict(status=str(exc))
    except DataError as exc:
        result = dict(status=str(exc).split()[0])
    except (OSError, HTTPException, subprocess.SubprocessError):
        result = dict(status="SOURCE_UNAVAILABLE")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        result = dict(status="INVALID_DATA")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("CAPTURED", "DEMO_CONSISTENT", "REVIEW_REQUIRED") else 1


if __name__ == "__main__":
    sys.exit(main())
