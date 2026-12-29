"""Recover one pinned virtual session offline, without touching the live pointers."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from atomic_directory import publish_new
from dataset import _release_entry, _release_parents, bounded_bytes, require_id
import fleet
import fleet_paper as paper
from search_checkpoint import compact
from search_storage import disk_errors, limit as disk_limit
from vision import sha


MAX_BYTES = 256 * 1024**2
PUBLIC_ERRORS = {
    "DISK_CONFIG", "DISK_LIMIT", "FLEET_VERSION", "FLEET_DIGEST", "INVALID_ID",
    "PAPER_DIGEST", "PAPER_REPLAY", "PAPER_VERSION", "PAPER_LIMIT", "PAPER_SIZE",
    "PAPER_GAP", "PAPER_GRID", "PAPER_CUTOFF", "PAPER_REPEAT", "RELEASE_CONFLICT",
    "TARGET_EXISTS",
}


class RecoveryError(ValueError):
    """Fixed diagnostics independent of file contents."""


def files(root, study, head):
    # The report and the predecessor links are pinned. In particular neither
    # the current head nor the last study for the basket selects the session.
    base = Path("fleet")
    name = base / "studies" / study / "report.json"
    raw = bounded_bytes(root / name, fleet.LIMIT, "FLEET_SIZE")
    if sha(raw) != study:
        raise RecoveryError("FLEET_DIGEST")
    plan = compact(json.loads(raw)["plan"])
    yield name, raw
    name = base / "plans" / sha(plan) / "plan.json"
    if bounded_bytes(root / name, 8192, "FLEET_PLAN") != plan:
        raise RecoveryError("FLEET_PLAN")
    yield name, plan
    folder = base / "paper" / study
    cursor = head
    seen = set()
    while cursor is not None:
        if cursor in seen or len(seen) >= paper.MAX_STEPS + 1:
            raise RecoveryError("CHAIN_LIMIT")
        seen.add(cursor)
        name = folder / "events" / require_id(cursor) / "event.json"
        raw = bounded_bytes(root / name, paper.MAX_EVENT, "PAPER_SIZE")
        if sha(raw) != cursor:
            raise RecoveryError("PAPER_DIGEST")
        event = json.loads(raw)
        if event["study"] != study or event["schema"] != paper.SCHEMA:
            raise RecoveryError("WRONG_SESSION")
        yield name, raw
        cursor = event["previous"]
    # Reconstruct the pointer for the chosen historical prefix, even if a
    # newer session has since replaced the active pointer in the source.
    yield folder / "head", head.encode("ascii")


def inventory(root, study, head, *, stage=None):
    sizes = {}
    total = 0
    reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256) if stage else 0
    for name, raw in files(root, study, head):
        total += len(raw)
        if total > MAX_BYTES:
            raise RecoveryError("COPY_SIZE")
        sizes[name] = len(raw)
        if stage:
            if shutil.disk_usage(stage).free < reserve + len(raw):
                raise RecoveryError("DISK_LIMIT")
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(raw)
    return sizes


def check_contents(root, study, head, sizes):
    if paper.pointer(root / "fleet" / "paper" / study) != head:
        raise RecoveryError("HEAD_MISMATCH")
    expected = {}
    for name in sizes:
        while name.parts:
            expected.setdefault(name.parent, set()).add(name.name)
            name = name.parent
    for folder, children in expected.items():
        path = root / folder
        _release_entry(path, folder=True)
        if {item.name for item in path.iterdir()} != children:
            raise RecoveryError("INVENTORY_MISMATCH")


def replay(root, study, head, *, exact, source=None, expect_view=None):
    sizes = inventory(root, study, head)
    if exact:
        check_contents(root, study, head, sizes)
    # Check the plan against this revision and regenerate all events with
    # the existing replay algorithm. No load of live or historical quotes.
    report = fleet.read(root, study)
    engine = paper.Paper(root / "fleet" / "paper" / study, study, report)
    engine.restore(head)
    view = engine.view()
    view_digest = sha(compact(view))
    if expect_view is not None and view_digest != expect_view:
        raise RecoveryError("VIEW_MISMATCH")
    # Re-read only the selected source prefix. The active pointer is allowed
    # to advance while a historical session is being copied.
    if source is not None and inventory(source, study, head) != sizes:
        raise RecoveryError("COPY_MISMATCH")
    # The replay reads the chain before calculating signals. Re-read all
    # pinned digests and the exact plan after the last account is rebuilt.
    if inventory(root, study, head) != sizes:
        raise RecoveryError("COPY_MISMATCH")
    if exact:
        check_contents(root, study, head, sizes)
    return dict(
        study=study, head=head, planSha256=sha(compact(report["plan"])),
        viewSha256=view_digest, frame=engine.frame, steps=engine.count,
        startedMs=view["startedMs"], closeMs=view["closeMs"], events=len(sizes) - 3,
        files=len(sizes), bytes=sum(sizes.values()), accepted=False,
        accounts={name: {k: account[k] for k in ("fills", "cash", "equity")}
                  for name, account in engine.accounts.items()},
    )


def destination(root, target):
    if not target.name or ".." in target.parts or ".." in root.parts:
        raise RecoveryError("TARGET_PATH")
    _release_parents(target)
    if os.path.lexists(target):
        raise RecoveryError("TARGET_EXISTS")
    dest = target.parent.resolve(strict=True) / target.name
    if dest.is_relative_to(root.resolve(strict=True)):
        raise RecoveryError("TARGET_INSIDE_SOURCE")
    return dest


def run(root, study, head, *, copy_to=None, check_copy=False, expect_view=None):
    require_id(study)
    require_id(head)
    if expect_view is not None:
        require_id(expect_view)
    if copy_to is None:
        result = replay(root, study, head, exact=check_copy, expect_view=expect_view)
        status = "FLEET_COPY_VERIFIED" if check_copy else "FLEET_SESSION_VERIFIED"
        return dict(result, status=status)
    if check_copy:
        raise RecoveryError("MODE")
    dest = destination(root, copy_to)
    with TemporaryDirectory(dir=dest.parent, prefix=".fleet-copy-") as path:
        stage = Path(path)
        written = inventory(root, study, head, stage=stage)
        result = replay(stage, study, head, exact=True, source=root, expect_view=expect_view)
        if result["files"] != len(written) or result["bytes"] != sum(written.values()):
            raise RecoveryError("COPY_MISMATCH")
        publish_new(stage, dest, "TARGET_EXISTS")
    return dict(result, status="FLEET_SESSION_COPIED")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("study", help="Saved study SHA-256")
    parser.add_argument("head", help="Separately recorded event SHA-256")
    parser.add_argument("--expect-view", help="Require a separately recorded viewSha256 before publication or success")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--copy-to", type=Path, help="New directory outside the source")
    mode.add_argument("--check-copy", action="store_true", help="Also check the pointer and exact file set")
    args = parser.parse_args(argv)
    try:
        with disk_errors():
            result = run(args.root, args.study, args.head, copy_to=args.copy_to,
                         check_copy=args.check_copy, expect_view=args.expect_view)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    except RecoveryError as exc:
        reason = str(exc)
    except FileNotFoundError:
        reason = "MISSING"
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in PUBLIC_ERRORS else "INVALID_INPUT"
    print("FLEET_RECOVERY_FAILED", reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
