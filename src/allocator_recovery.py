"""Replay a pinned allocator series offline and recover its self-contained files."""

import argparse
from contextlib import contextmanager
from datetime import date
from typing import NamedTuple
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import allocator as app
from atomic_directory import publish_new
from dataset import _release_entry, _release_parents, bounded_bytes, require_id
import pm_market as market
from search_checkpoint import compact
from search_storage import disk_errors, limit as disk_limit
from vision import DataError, sha

BASE = Path("allocator")
MARKET = BASE / "market"
MAX_BYTES = 512 * 1024**2
PUBLIC_ERRORS = {
    "PM_DIGEST",
    "PM_VERSION",
    "PM_HEADER",
    "PM_CHAIN",
    "PM_PLAN",
    "PM_REPLAY",
    "PM_MARKET_INDEX",
    "PM_MARKET_MANIFEST",
    "PM_MARKET_DIGEST",
    "PM_HISTORY_CHANGED",
    "DISK_LIMIT",
    "DISK_CONFIG",
    "INVALID_ID",
    "RELEASE_CONFLICT",
    "TARGET_EXISTS",
    "TARGET_PATH",
    "TARGET_INSIDE_SOURCE",
    "HEAD_MISMATCH",
    "COPY_MISMATCH",
    "INVENTORY_MISMATCH",
    "COPY_SIZE",
    "MODE",
}


FAILURES = (
    OSError,
    ValueError,
    LookupError,
    TypeError,
    ArithmeticError,
    RuntimeError,
    AttributeError,
)


class Inventory(NamedTuple):
    entries: dict[Path, str]
    pins: dict[str, str]
    blocks: int
    total: int
    repaired: list[str]


class IssueError(DataError):
    def __init__(self, reason, day, section):
        super().__init__(reason)
        self.day = day
        self.section = section


def reason_for(exc):
    if isinstance(exc, FileNotFoundError):
        return "MISSING"
    if isinstance(exc, ValueError) and str(exc) in PUBLIC_ERRORS:
        return str(exc)
    return "INVALID_INPUT"


@contextmanager
def checking(day, section):
    # Report a validated date and fixed section, never paths or model responses.
    try:
        with disk_errors():
            yield
    except FAILURES as exc:
        raise IssueError(reason_for(exc), day, section) from exc


def inventory(root, day, head, *, stage=None):
    """Walk backwards from a trusted report. Store shared 31-day blocks once."""
    entries, pins, repaired = {}, {}, []
    total = blocks = 0
    reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256) if stage else 0
    version = app.code()

    def add(name, limit, *, generated=None):
        nonlocal total
        raw = (
            generated
            if generated is not None
            else bounded_bytes(root / name, limit, "COPY_SIZE")
        )
        total += len(raw)
        if total > MAX_BYTES:
            raise DataError("COPY_SIZE")
        entries[name] = sha(raw)
        if stage:
            if shutil.disk_usage(stage).free < reserve + len(raw):
                raise DataError("DISK_LIMIT")
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(raw)
        return raw

    cursor, expected = app.valid_day(day), require_id(head)
    while True:
        with checking(cursor, "report"):
            folder = BASE / "reports" / cursor
            raw = add(folder / "report.json", app.LIMIT)
            if entries[folder / "report.json"] != expected:
                raise DataError("HEAD_MISMATCH" if cursor == day else "PM_CHAIN")
            if add(folder / "sha256", 64) != expected.encode():
                raise DataError("PM_DIGEST")
            item = json.loads(raw)
            if item["schema"] != app.SCHEMA or item["day"] != cursor:
                raise DataError("PM_HEADER")
            if item["code"] != version:
                raise DataError("PM_VERSION")
            pins[cursor] = expected
        with checking(cursor, "plan"):
            plan = BASE / "plans" / cursor
            add(plan / "report.json", app.LIMIT)
            if add(plan / "sha256", 64) != entries[plan / "report.json"].encode():
                raise DataError("PM_PLAN")

        with checking(cursor, "market"):
            digest = require_id(item["snapshot"])
            snapshot = MARKET / "snapshots" / digest / "data.json"
            raw = add(snapshot, 64 << 10)
            if entries[snapshot] != digest:
                raise DataError("PM_MARKET_DIGEST")
            manifest = json.loads(raw)
            count = market._count(cursor)
            keys = manifest["blocks"]
            if (
                manifest["day"] != cursor
                or not isinstance(keys, list)
                or len(keys) != (count + market.BLOCK - 1) // market.BLOCK
            ):
                raise DataError("PM_MARKET_MANIFEST")
            for key in keys:
                block = MARKET / "blocks" / require_id(key) / "data.json"
                if block not in entries:
                    add(block, 4 << 20)
                    if entries[block] != key:
                        raise DataError("PM_MARKET_DIGEST")
                    blocks += 1

        # The report selects the snapshot, never the mutable market index.
        with checking(cursor, "index"):
            index = MARKET / "days" / cursor / "sha256"
            try:
                indexed = bounded_bytes(root / index, 64, "PM_MARKET_INDEX")
            except FileNotFoundError:
                indexed = None
            if indexed != digest.encode():
                if not stage:
                    raise DataError("PM_MARKET_INDEX")
                repaired.append(cursor)
            add(index, 64, generated=digest.encode())
        with checking(cursor, "chain"):
            prior = item["previousDay"]
            if prior is None:
                if item["previous"] is not None:
                    raise DataError("PM_CHAIN")
                break
            if app.valid_day(prior) >= cursor:
                raise DataError("PM_CHAIN")
            cursor, expected = prior, require_id(item["previous"])
    return Inventory(entries, pins, blocks, total, sorted(repaired))


def exact_contents(root, entries):
    children = {}
    for path in entries:
        while path.parts:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for name, names in children.items():
        folder = root / name
        _release_entry(folder, folder=True)
        if {p.name for p in folder.iterdir()} != names:
            raise DataError("INVENTORY_MISMATCH")


def rebuild(root, pins):
    """Replay once in chronological order, without the plan writer or model."""
    previous = pin = None
    for day in sorted(pins):
        with checking(day, "report"):
            report, digest = app.fetch(root / BASE, "reports", day)
            if digest != pins[day]:
                raise DataError("PM_CHAIN")
            context = app.header(day, report["snapshot"], previous, pin)
        with checking(day, "plan"):
            frozen, plan_id = app.fetch(root / BASE, "plans", day)
            plan = app.research.plan(
                previous,
                date.fromisoformat(day).toordinal(),
                app.replay(frozen["plan"]),
            )
            if sha(compact(dict(**context, plan=plan))) != plan_id:
                raise DataError("PM_PLAN")
        with checking(day, "market"):
            data = market.load(root, report["snapshot"])
        with checking(day, "replay"):
            rebuilt = app.build(
                context, data, previous, plan, app.replay(report["manager"])
            )
            if sha(compact(rebuilt)) != digest:
                raise DataError("PM_REPLAY")
        previous, pin = report, digest
    return previous


def replay(root, day, head, *, exact=False, written=None):
    entries, pins, blocks, total, repaired = inventory(root, day, head)
    if written is not None:
        if written.entries != entries:
            raise DataError("COPY_MISMATCH")
        repaired = written.repaired
    if exact:
        exact_contents(root, entries)
    last = rebuild(root, pins)
    if inventory(root, day, head).entries != entries:
        raise DataError("COPY_MISMATCH")
    if exact:
        exact_contents(root, entries)
    return dict(
        first=min(pins),
        day=day,
        head=head,
        reports=len(pins),
        blocks=blocks,
        bytes=total,
        files=len(entries),
        repairedIndexes=repaired,
        accepted=False,
        attempts=last["memory"]["attempts"],
        accounts={
            k: {
                field: last[k][field]
                for field in ("steps", "fills", "blocked", "stopped", "equity")
            }
            for k in ("paper", "shadow")
        },
    )


def run(root, day, head, *, copy_to=None, check_copy=False):
    if copy_to is None:
        result = replay(root, day, head, exact=check_copy)
        status = (
            "ALLOCATOR_COPY_VERIFIED" if check_copy else "ALLOCATOR_SERIES_VERIFIED"
        )
        return dict(result, status=status)
    if check_copy:
        raise DataError("MODE")
    if not copy_to.name or ".." in copy_to.parts or ".." in root.parts:
        raise DataError("TARGET_PATH")
    _release_parents(copy_to)
    if os.path.lexists(copy_to):
        raise DataError("TARGET_EXISTS")
    dest = copy_to.parent.resolve(strict=True) / copy_to.name
    if dest.is_relative_to(root.resolve(strict=True)):
        raise DataError("TARGET_INSIDE_SOURCE")
    with TemporaryDirectory(dir=dest.parent, prefix=".allocator-copy-") as tmp:
        stage = Path(tmp)
        written = inventory(root, day, head, stage=stage)
        result = replay(stage, day, head, exact=True, written=written)
        publish_new(stage, dest, "TARGET_EXISTS")
    return dict(result, status="ALLOCATOR_SERIES_COPIED")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", required=True, type=Path)
    cli.add_argument("day", help="UTC issue date, YYYY-MM-DD")
    cli.add_argument("head", help="Separately saved SHA-256 of report.json")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--copy-to", type=Path, help="New directory outside the source")
    mode.add_argument(
        "--check-copy", action="store_true", help="Require exact contents"
    )
    args = cli.parse_args(argv)
    try:
        with disk_errors():
            result = run(
                args.root,
                args.day,
                args.head,
                copy_to=args.copy_to,
                check_copy=args.check_copy,
            )
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    except IssueError as exc:
        print(
            "ALLOCATOR_RECOVERY_FAILED", str(exc), exc.day, exc.section, file=sys.stderr
        )
    except FAILURES as exc:
        print("ALLOCATOR_RECOVERY_FAILED", reason_for(exc), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
