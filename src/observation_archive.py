"""Copy a DEMO calendar at an exact retained head, or rebuild its SQLite journal offline."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from atomic_directory import publish_new
from dataset import _check_release, require_id
import observation as obs
from observation import ensure
from vision import DataError, encode, sha

FILE = "calendar.local.json"
FORMAT = "calendar-v1"


def snapshot(db, head):
    spec, events, accounts, current = obs.restore(db, obs.clock())
    # An anchor anywhere in the chain is enough for report, but using it here
    # would silently select a different point in time for disaster recovery.
    ensure(current == head, "OBS_ARCHIVE_HEAD")
    body = encode(dict(schema=FORMAT, spec=spec, events=events))
    ready = sum(item["status"] == "READY" for item in events)
    receipt = dict(head=current, archive_sha256=sha(body), source=spec["source"],
                   first_report=spec["first_report"], events=len(events), ready_days=ready,
                   errors=len(events) - ready, controls=len(accounts), accepted=False)
    return body, receipt


def read_journal(root, head):
    with obs.connection(root, read_only=True) as db:
        ensure(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "OBS_ARCHIVE_DB")
        return snapshot(db, head)


def read_archive(root):
    path = root / FILE
    try:
        _check_release(root, {FILE})
    except (OSError, DataError) as exc:
        raise DataError("OBS_ARCHIVE_FILES") from exc
    return path.read_bytes()


def rebuild(db, body, head):
    data = obs.parse_object(body, "OBS_ARCHIVE_FORMAT")
    ensure(set(data) == {"schema", "spec", "events"} and data["schema"] == FORMAT
           and isinstance(data["spec"], dict) and isinstance(data["events"], list)
           and encode(data) == body, "OBS_ARCHIVE_FORMAT")
    spec = encode(data["spec"])
    digest = sha(spec)
    obs.create_tables(db)
    for seq, event in enumerate(data["events"], 1):
        payload = encode(event)
        digest = sha(digest.encode() + payload)
        db.execute("INSERT INTO event VALUES(?,?,?)", (seq, payload, digest))
    ensure(digest == head, "OBS_ARCHIVE_HEAD")
    db.execute("INSERT INTO pilot VALUES(1,?,?)", (spec, digest))
    # Recompute the accounts and validate dates, retries and the whole chain.
    rebuilt, receipt = snapshot(db, head)
    ensure(rebuilt == body, "OBS_ARCHIVE_MISMATCH")
    return receipt


def verify(body, head):
    with closing(sqlite3.connect(":memory:")) as db, db:
        return rebuild(db, body, head)


def execute(action, root, head, target=None):
    head = require_id(head)
    ensure(action in ("backup", "verify-backup", "restore"), "OBS_ARCHIVE_ACTION")
    obs.calendar_folder(root)
    root = root.resolve(strict=True)
    if action == "verify-backup":
        ensure(target is None, "OBS_ARCHIVE_DESTINATION")
        body = read_archive(root)
        receipt = verify(body, head)
        ensure(read_archive(root) == body, "OBS_ARCHIVE_CHANGED")
        return dict(receipt, status="BACKUP_VERIFIED")

    ensure(target is not None and not os.path.lexists(target), "OBS_ARCHIVE_DESTINATION")
    obs.calendar_folder(target.parent)
    target = target.parent.resolve(strict=True) / target.name
    ensure(not target.is_relative_to(root), "OBS_ARCHIVE_DESTINATION")
    with TemporaryDirectory(dir=target.parent, prefix=".pending-") as tmp:
        stage = Path(tmp).resolve()
        if action == "backup":
            body, receipt = read_journal(root, head)
            (stage / FILE).write_bytes(body)
            ensure(verify(read_archive(stage), head) == receipt, "OBS_ARCHIVE_MISMATCH")
            ensure(read_journal(root, head) == (body, receipt), "OBS_ARCHIVE_CHANGED")
            ensure(read_archive(stage) == body, "OBS_ARCHIVE_CHANGED")
            status = "BACKED_UP"
        else:
            body = read_archive(root)
            with obs.connection(stage, create=True) as db:
                receipt = rebuild(db, body, head)
            ensure(read_archive(root) == body, "OBS_ARCHIVE_CHANGED")
            # Check the committed file through a new read-only connection.
            ensure(read_journal(stage, head) == (body, receipt), "OBS_ARCHIVE_MISMATCH")
            status = "RESTORED"

        publish_new(stage, target, "OBS_ARCHIVE_DESTINATION")
    return dict(receipt, status=status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("backup", "verify-backup", "restore"):
        command = actions.add_parser(name)
        command.add_argument("--head", required=True, help="Exact head retained separately at backup time")
        if name != "verify-backup":
            command.add_argument("--to", required=True, type=Path, help="New directory outside the source")
    args = parser.parse_args()
    try:
        result = execute(args.action, args.root, args.head, getattr(args, "to", None))
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        print('{"error":"OBS_ARCHIVE_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result, allow_nan=False))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
