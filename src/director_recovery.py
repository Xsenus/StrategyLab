"""Recover a pinned series of Director reports and replay every issue offline."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from atomic_directory import publish_new
from dataset import _release_entry, _release_parents, bounded_bytes, require_id
import director
from search_storage import disk_errors, limit as disk_limit
from vision import DataError, sha

BASE = Path("director")
REPORTS = BASE / "reports"
HISTORY = BASE / "history"
MAX_BYTES = 256 * 1024**2
PUBLIC_ERRORS = {
    "DIRECTOR_VERSION",
    "DIRECTOR_REPLAY",
    "DIRECTOR_CHAIN",
    "DIRECTOR_HASH",
    "DIRECTOR_DIGEST",
    "DIRECTOR_PAYLOAD",
    "DIRECTOR_DATE",
    "INVALID_ID",
    "RELEASE_CONFLICT",
    "DISK_LIMIT",
    "DISK_CONFIG",
    "TARGET_EXISTS",
    "HEAD_MISMATCH",
    "COPY_SIZE",
    "COPY_MISMATCH",
    "INVENTORY_MISMATCH",
    "TARGET_PATH",
    "TARGET_INSIDE_SOURCE",
    "MODE",
}


def inventory(root, day, head, *, stage=None):
    """Follow only hash-linked reports. A newer report or latest pointer is irrelevant."""
    entries = {}
    days = {}
    snapshots = set()
    total = 0
    reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256) if stage else 0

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
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(raw)
        return raw

    cursor, expected = director.valid_day(day), require_id(head)
    while True:
        folder = REPORTS / cursor
        raw = add(folder / "report.json", director.LIMIT)
        if entries[folder / "report.json"] != expected:
            raise DataError("HEAD_MISMATCH" if cursor == day else "DIRECTOR_CHAIN")
        if add(folder / "sha256", 64) != expected.encode("ascii"):
            raise DataError("DIRECTOR_HASH")
        item = json.loads(raw)
        if item["schema"] != director.VERSION or item["day"] != cursor:
            raise DataError("DIRECTOR_HASH")
        if item["code"] != director.code():
            raise DataError("DIRECTOR_VERSION")
        days[cursor] = expected
        add(folder / "brief.md", 128 * 1024)
        plan = BASE / "plans" / cursor
        add(plan / "plan.json", 128 * 1024)
        add(plan / "sha256", 64)
        digest = require_id(item["snapshot"])
        if cursor == day:
            # The source may already point at tomorrow's snapshot.
            add(HISTORY / "latest", 64, generated=digest.encode("ascii"))
        if digest not in snapshots:
            snapshot = HISTORY / "snapshots" / digest
            add(snapshot / "manifest.json", 64 * 1024)
            add(snapshot / "daily.json", director.history.MAX_DAYS)
            snapshots.add(digest)
        prior = item["previousDay"]
        if prior is None:
            if item["previous"] is not None:
                raise DataError("DIRECTOR_CHAIN")
            break
        if director.valid_day(prior) >= cursor:
            raise DataError("DIRECTOR_CHAIN")
        cursor, expected = prior, require_id(item["previous"])
    return entries, days, len(snapshots), total


def exact_contents(root, entries):
    expected = {}
    for path in entries:
        while path.parts:
            expected.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for name, children in expected.items():
        folder = root / name
        _release_entry(folder, folder=True)
        if {p.name for p in folder.iterdir()} != children:
            raise DataError("INVENTORY_MISMATCH")
    if (
        sha(bounded_bytes(root / HISTORY / "latest", 64, "COPY_SIZE"))
        != entries[HISTORY / "latest"]
    ):
        raise DataError("COPY_MISMATCH")


def replay(root, day, head, *, exact=False, written=None):
    entries, days, snapshots, total = inventory(root, day, head)
    if written is not None and written != entries:
        raise DataError("COPY_MISMATCH")
    if exact:
        exact_contents(root, entries)
    # verify() recomputes only the requested day. Earlier plans and briefs are
    # not covered by the links between reports, so check each day explicitly.
    for name in sorted(days):
        if director.verify(root, name) != days[name]:
            raise DataError("DIRECTOR_CHAIN")
    # A long replay can outlive a workspace change. Do not return or publish
    # an earlier success if any file changed while subsequent days ran.
    if inventory(root, day, head)[0] != entries:
        raise DataError("COPY_MISMATCH")
    if exact:
        exact_contents(root, entries)
    return dict(
        day=day,
        head=head,
        first=min(days),
        reports=len(days),
        snapshots=snapshots,
        files=len(entries),
        bytes=total,
        accepted=False,
    )


def run(root, day, head, *, copy_to=None, check_copy=False):
    if copy_to is None:
        result = replay(root, day, head, exact=check_copy)
        status = "DIRECTOR_COPY_VERIFIED" if check_copy else "DIRECTOR_SERIES_VERIFIED"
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
    with TemporaryDirectory(dir=dest.parent, prefix=".director-copy-") as tmp:
        stage = Path(tmp)
        written, *_ = inventory(root, day, head, stage=stage)
        result = replay(stage, day, head, exact=True, written=written)
        publish_new(stage, dest, "TARGET_EXISTS")
    return dict(result, status="DIRECTOR_SERIES_COPIED")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", required=True, type=Path)
    cli.add_argument("day", help="UTC issue date, YYYY-MM-DD")
    cli.add_argument("head", help="Separately saved SHA-256 of report.json")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--copy-to", type=Path, help="New directory outside the source")
    mode.add_argument(
        "--check-copy", action="store_true", help="Verify exact contents and pointer"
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
        print(json.dumps(result, sort_keys=True))
        return 0
    except FileNotFoundError:
        reason = "MISSING"
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        AttributeError,
    ) as exc:
        reason = (
            str(exc)
            if isinstance(exc, ValueError) and str(exc) in PUBLIC_ERRORS
            else "INVALID_INPUT"
        )
    print("DIRECTOR_RECOVERY_FAILED", reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
