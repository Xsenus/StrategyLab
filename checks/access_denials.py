"""Inspect one local L18 denial log and check continuity against a saved checkpoint."""

import argparse
from contextlib import closing
from datetime import UTC, date, datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vision import DENIAL_LOG, START, STOP, SYMBOLS, VALIDATION_END, DataError  # noqa: E402


SCHEMA = "access-denials-v1"
COLUMNS = [
    ("id", "INTEGER", 0, 1), ("at_utc", "TEXT", 1, 0), ("operation", "TEXT", 1, 0),
    ("profile", "TEXT", 1, 0), ("symbol", "TEXT", 0, 0), ("month", "TEXT", 0, 0),
]


def log_path(root):
    root = root.absolute()
    if root.drive.startswith("\\\\") or not root.is_dir() or root.resolve(strict=True) != root:
        raise DataError("DENIAL_PATH")
    path = root / DENIAL_LOG
    # The adapter uses SQLite's rollback journal. Never inspect a detached
    # database with live sidecars or allow SQLite to create a shared WAL index.
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise DataError("DENIAL_SIDECAR")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise DataError("DENIAL_PATH")
    with path.open("rb") as source:
        header = source.read(20)
        if header[:16] != b"SQLite format 3\x00":
            raise DataError("DENIAL_DATABASE")
        if header[18:20] != b"\x01\x01":
            raise DataError("DENIAL_JOURNAL_MODE")
    return path


def check_table(db):
    objects = db.execute("SELECT type,name,sql FROM sqlite_schema").fetchmany(2)
    if (len(objects) != 1 or objects[0][:2] != ("table", "denials") or not isinstance(objects[0][2], str)
            or not objects[0][2].upper().startswith("CREATE TABLE ")):
        raise DataError("DENIAL_SCHEMA")
    columns = db.execute("PRAGMA table_xinfo(denials)").fetchall()
    if ([(r[1], r[2], r[3], r[5]) for r in columns] != COLUMNS
            or any(r[4] is not None or r[6] for r in columns)):
        raise DataError("DENIAL_SCHEMA")
    if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
        raise DataError("DENIAL_DATABASE")


def check_row(row):
    _, stamp, operation, profile, symbol, month = row
    try:
        instant = datetime.fromisoformat(stamp)
        first = date.fromisoformat(month + "-01") if month is not None else None
    except (TypeError, ValueError):
        raise DataError("DENIAL_RECORD") from None
    if (instant.tzinfo != UTC or instant.isoformat(timespec="seconds") != stamp
            or (first and first.isoformat()[:7] != month)
            or profile not in ("development", "validation", "invalid")
            or (symbol is not None and symbol not in SYMBOLS)):
        raise DataError("DENIAL_RECORD")
    if operation in ("path", "download"):
        if symbol is not None or first is not None or (operation == "download" and profile != "invalid"):
            raise DataError("DENIAL_RECORD")
    elif operation in ("archive", "checksum"):
        end = STOP if profile == "development" else VALIDATION_END
        if (symbol is None or first is None
                or (profile != "invalid" and START.replace(day=1) <= first < end)):
            raise DataError("DENIAL_RECORD")
    elif operation != "month":
        raise DataError("DENIAL_RECORD")
    # A 'month' denial may refer to a valid month: load_month also rejects
    # a wrong day or symbol, and deliberately discards those details.


def summarize(rows, previous):
    size = int(previous.partition(":")[0]) if previous else 0
    digest = hashlib.sha256((SCHEMA + "\n").encode("ascii"))
    groups = {}
    count = backwards = 0
    last = ""
    for row in rows:
        seq, stamp, operation, profile, symbol, month = row
        if seq != count + 1:
            raise DataError("DENIAL_SEQUENCE")
        check_row(row)
        count = seq
        backwards += stamp < last
        last = stamp
        digest.update((json.dumps(row, separators=(",", ":")) + "\n").encode("ascii"))
        if seq == size and digest.hexdigest() != previous.partition(":")[2]:
            raise DataError("DENIAL_HISTORY")
        key = operation, profile, symbol, month
        group = groups.setdefault(key, dict(operation=operation, profile=profile, symbol=symbol,
                                            month=month, firstId=seq, firstUtc=stamp, attempts=0))
        group["attempts"] += 1
        group.update(lastId=seq, lastUtc=stamp, repeats=group["attempts"] - 1)
        if previous:
            group["added"] = group.get("added", 0) + (seq > size)
    if count < size:
        raise DataError("DENIAL_HISTORY")
    if not count:
        raise DataError("DENIAL_EMPTY")
    result = dict(schema=SCHEMA, status="RECORDED", attempts=count, repeats=count - len(groups),
                  clockRegressions=backwards, checkpoint=f"{count}:{digest.hexdigest()}",
                  groups=sorted(groups.values(), key=lambda group: -group["lastId"]))
    if previous:
        result.update(previousRows=size, added=count - size)
    return result


def review(root, previous=None):
    if previous is not None and not re.fullmatch(r"[1-9][0-9]{0,18}:[0-9a-f]{64}", previous):
        raise DataError("DENIAL_CHECKPOINT")
    path = log_path(root)
    if path is None:
        if previous:
            raise DataError("DENIAL_HISTORY")
        return dict(schema=SCHEMA, status="NO_LOG")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        check_table(db)
        return summarize(db.execute(
            "SELECT id,at_utc,operation,profile,symbol,month FROM denials ORDER BY id"
        ), previous)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Directory containing " + DENIAL_LOG)
    cli.add_argument("--previous", help="Earlier independently saved checkpoint (count:sha256)")
    args = cli.parse_args(argv)
    try:
        result = review(args.root, args.previous)
    except DataError as error:
        print(json.dumps(dict(error=str(error))), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print('{"error":"DENIAL_DATABASE"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] == "NO_LOG" else 0


if __name__ == "__main__":
    sys.exit(main())
