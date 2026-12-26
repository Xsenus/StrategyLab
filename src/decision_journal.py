"""Record the empty-selection outcome. No command grants or consumes disclosure."""

import argparse
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from atomic_directory import publish_new
from contracts import unique_object
from dataset import require_id, verified
from lean_replay import rules_for
from review_packet import candidates
from search import FIXED, PLAN_SHA, grid, protocol
from vision import DAY, STOP, SYMBOLS, VALIDATION_END, DataError, encode, sha, utc_now


PINS = {"packet", "dataset", "search", "comparison", "lean"}
DEMO_MARKER = "SYNTHETIC-DEMO.txt"


def check_scope(root, scope):
    """Only an absent marker permits research. Never follow or read an operator's note."""
    if scope not in ("demo", "research"):
        raise DataError("DECISION_SCOPE")
    try:
        info = (root / DEMO_MARKER).lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise DataError("DECISION_SCOPE") from exc
    if (scope != "demo" or not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise DataError("DECISION_SCOPE")
    return True


def fixed_fields(plan):
    return dict(schema=1, protocol=PLAN_SHA, authority="automatic:" + plan["id"],
                independent_review=None, decision="NO_CANDIDATE",
                validation=[plan["first_test"], str(VALIDATION_END - DAY)],
                holdout=["2024-01-01", "2025-12-31"], holdout_read_by_this_decision=False,
                disclosure_authorized=False,
                next_steps=["NEW_PREREGISTRATION", "INDEPENDENT_REVIEW", "OWNER_BEFORE_DISCLOSURE"])


def local_file(path):
    """Require a regular file below the resolved input root, without redirection."""
    try:
        if path.resolve() == path and path.is_file():
            return path
    except RuntimeError as error:  # cyclic link on Python 3.11
        raise DataError("DECISION_COPY_FILE") from error
    raise DataError("DECISION_COPY_FILE")


def metadata(path, digest):
    raw = verified(local_file(path), digest)
    try:
        return json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as error:
        raise DataError("DECISION_INVALID") from error


def check_comparison(root, comparison, version, replay):
    """Bind a pinned LEAN comparison to the full validation grid."""
    path = root / "reports" / "comparison" / require_id(comparison) / "comparison.json"
    check = metadata(path, comparison)
    days = (VALIDATION_END - STOP).days
    expected = [dict(symbol=symbol, rule=rule, bars=days, issues=[])
                for symbol in SYMBOLS for rule in rules_for(symbol, True)]
    if (check["status"] != "MATCH" or check["mode"] != "validation"
            or check["dataset"] != version or check["replay"] != replay
            or any(type(check[k]) is not int for k in ("differences", "scenarios", "bars"))
            or check["differences"] != 0 or check["scenarios"] != len(expected)
            or check["bars"] != days * len(expected) or encode(check["cases"]) != encode(expected)):
        raise DataError("DECISION_COMPARISON")
    return check


def refusal(root, packet_id, scope):
    """Use only the three pinned metadata files. No price loader or latest pointer."""
    root = root.resolve()
    check_scope(root, scope)
    plan = protocol()
    path = root / "reports" / "review" / PLAN_SHA / "packet.json"
    packet = metadata(path, require_id(packet_id))
    if (plan["holdout_enabled"] is not False or packet["protocol"] != PLAN_SHA
            or type(packet.get("schema")) is not int or packet["schema"] != 1
            or packet["status"] != "NO_CANDIDATE"
            or packet["selected"] is not None or packet["eligible"] != []
            or packet["independent_review"] is not None
            or packet["disclosure_authorized"] is not False
            or encode(packet["criteria"]) != encode(plan["criteria"]) or packet["metric"] != plan["primary"]
            or packet["order"] != plan["sort"]):
        raise DataError("DECISION_BLOCKED")
    version = require_id(packet["dataset"])
    search_id = require_id(packet["search"])
    comparison = require_id(packet["comparison"])
    replay = require_id(packet["lean"])
    summary = metadata(root / "search" / search_id / "summary.json", search_id)
    source = summary.get("source", "")
    if not isinstance(source, str) or (scope != "demo" and source.startswith("DEMO")):
        raise DataError("DECISION_SCOPE")
    # Numeric equality alone would allow 20.0 in place of a fixed integer.
    if (summary["protocol"] != PLAN_SHA or encode(summary["spec"]) != encode(FIXED)
            or summary["dataset"] != version or summary["first"] != plan["first_test"]
            or summary["last"] != str(VALIDATION_END - DAY) or candidates(summary)):
        raise DataError("DECISION_SELECTION")
    check_comparison(root, comparison, version, replay)
    rejected = [dict(id=r["id"], status=r["status"], reasons=r["reasons"])
                for r in summary["rows"] if r["core"]]
    if len(rejected) != plan["eligible"] or any(
            r["status"] not in ("INSUFFICIENT", "REJECTED") or not r["reasons"]
            for r in rejected):
        raise DataError("DECISION_REASONS")
    return dict(**fixed_fields(plan), scope=scope, packet=packet_id, dataset=version,
                search=search_id, comparison=comparison, lean=replay, rejected=rejected)


def path_for(root):
    return root / "reports" / "decisions.sqlite3"


def unpack(row):
    protocol_id, body, digest = row
    try:
        if protocol_id != PLAN_SHA or not isinstance(body, bytes) or sha(body) != digest:
            raise ValueError()
        entry = json.loads(body, object_pairs_hook=unique_object)
        const = fixed_fields(protocol())
        fields = const.keys() | PINS | {"scope", "rejected", "recorded_utc"}
        # Compare canonical bytes so true, 1 and 1.0 cannot substitute for each other.
        if (entry.keys() != fields or encode(entry) != body
                or encode({k: entry[k] for k in const}) != encode(const)
                or entry["scope"] not in ("demo", "research")):
            raise ValueError()
        for key in PINS:
            require_id(entry[key])
        timestamp = datetime.fromisoformat(entry["recorded_utc"])
        if (timestamp.tzinfo is None or
                timestamp.astimezone(UTC).isoformat(timespec="seconds") != entry["recorded_utc"]):
            raise ValueError()
        remaining = {f"{s[:3]}-{f}-{n}" for s, f, n, core in grid(FIXED) if core}
        for item in entry["rejected"]:
            if (item.keys() != {"id", "status", "reasons"}
                    or item["status"] not in ("INSUFFICIENT", "REJECTED")
                    or not isinstance(item["reasons"], list) or not item["reasons"]
                    or not all(isinstance(v, str) and v.strip() for v in item["reasons"])):
                raise ValueError()
            remaining.remove(item["id"])
        if remaining:
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as error:
        raise DataError("DECISION_CORRUPT") from error
    return dict(entry, receipt=digest)


def _insert(root, body):
    proposed = unpack((PLAN_SHA, body, sha(body)))
    check_scope(root, proposed["scope"])
    with closing(sqlite3.connect(path_for(root), timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS refusal (
            protocol TEXT PRIMARY KEY NOT NULL, body BLOB NOT NULL, digest TEXT NOT NULL)""")
        db.execute("""INSERT INTO refusal VALUES (?, ?, ?)
                      ON CONFLICT(protocol) DO NOTHING""", (PLAN_SHA, body, proposed["receipt"]))
        row = db.execute("SELECT protocol,body,digest FROM refusal WHERE protocol=?",
                         (PLAN_SHA,)).fetchone()
        saved = unpack(row)
        if saved != dict(proposed, recorded_utc=saved["recorded_utc"], receipt=saved["receipt"]):
            raise DataError("DECISION_CONFLICT")
        check_scope(root, saved["scope"])
        return saved


def record(root, packet_id, scope):
    entry = refusal(root, packet_id, scope)
    return _insert(root, encode(dict(entry, recorded_utc=utc_now())))


def history(root):
    path = path_for(root)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        entries = [unpack(r) for r in db.execute("SELECT protocol,body,digest FROM refusal ORDER BY rowid")]
    for entry in entries:
        check_scope(root, entry["scope"])
    return entries


def verify(root, packet_id, scope, receipt):
    """Reconstruct the refusal without opening the journal for writing."""
    require_id(receipt)
    require_id(packet_id)
    entries = history(root)
    if not entries:
        raise DataError("DECISION_MISSING")
    if len(entries) != 1:
        raise DataError("DECISION_CORRUPT")
    return replay(root, entries[0], packet_id, scope, receipt)


def replay(root, saved, packet_id, scope, receipt):
    if saved["receipt"] != receipt:
        raise DataError("DECISION_RECEIPT")
    if saved["packet"] != packet_id or saved["scope"] != scope:
        raise DataError("DECISION_CONFLICT")
    # Only the original timestamp is not derivable from the three reports.
    # It is covered by the independently retained receipt.
    expected = refusal(root, packet_id, scope)
    body = encode(dict(expected, recorded_utc=saved["recorded_utc"]))
    if sha(body) != receipt:
        raise DataError("DECISION_REPLAY")
    return dict(status="VERIFIED", checked_rules=len(expected["rejected"]), **saved)


def report_paths(saved):
    """Only these three digest-pinned documents accompany a decision."""
    return {
        Path("reports/review") / PLAN_SHA / "packet.json": saved["packet"],
        Path("search") / saved["search"] / "summary.json": saved["search"],
        Path("reports/comparison") / saved["comparison"] / "comparison.json": saved["comparison"],
    }


def verify_backup(root, packet_id, scope, receipt):
    """Check portable metadata without opening a database."""
    root = root.resolve()
    require_id(packet_id)
    require_id(receipt)
    body = local_file(root / "decision.json").read_bytes()
    if sha(body) != receipt:
        raise DataError("DECISION_RECEIPT")
    saved = unpack((PLAN_SHA, body, receipt))
    checked = replay(root, saved, packet_id, scope, receipt)
    return dict(checked, status="BACKUP_VERIFIED")


def transfer(root, target, packet_id, scope, receipt, *, restore):
    """Stage a complete copy on the target volume. Never edit a live journal."""
    root = root.resolve()
    if os.path.lexists(target):
        raise DataError("DECISION_DESTINATION")
    # Never resolve a last-component link that arrived after the first check.
    target = target.parent.resolve() / target.name
    if (not target.parent.is_dir() or target.is_relative_to(root)
            or root.is_relative_to(target)):
        raise DataError("DECISION_DESTINATION")
    marked = check_scope(root, scope)
    if restore:
        checked = verify_backup(root, packet_id, scope, receipt)
    else:
        if os.path.lexists(path_for(root)):
            local_file(path_for(root))
        checked = verify(root, packet_id, scope, receipt)
    # Strip only the verification response envelope. Keep the original time.
    entry = {k: v for k, v in checked.items() if k not in ("status", "checked_rules", "receipt")}
    body = encode(entry)
    if sha(body) != receipt:
        raise DataError("DECISION_RECEIPT")

    with TemporaryDirectory(dir=target.parent, prefix=".pending-") as tmp:
        stage = Path(tmp)
        if marked:
            (stage / DEMO_MARKER).write_bytes(b"StrategyLab synthetic data (DEMO)\n")
        for name, digest in report_paths(checked).items():
            data = verified(local_file(root / name), digest)
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_bytes(data)
        if restore:
            _insert(stage, body)
            result = verify(stage, packet_id, scope, receipt)
        else:
            (stage / "decision.json").write_bytes(body)
            result = verify_backup(stage, packet_id, scope, receipt)
        if check_scope(root, scope) != marked or check_scope(stage, scope) != marked:
            raise DataError("DECISION_SCOPE")
        publish_new(stage, target, "DECISION_DESTINATION")
    return dict(result, status="RESTORED" if restore else "BACKED_UP")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("record", "verify", "backup", "verify-backup", "restore"):
        command = actions.add_parser(action)
        command.add_argument("--packet", required=True)
        command.add_argument("--scope", choices=("demo", "research"), required=True)
        if action != "record":
            command.add_argument("--receipt", required=True, help="Independently retained receipt SHA-256")
        if action in ("backup", "restore"):
            command.add_argument("--to", type=Path, required=True, help="New directory outside the source")
    actions.add_parser("history")
    args = parser.parse_args(argv)
    try:
        if args.action in ("backup", "restore"):
            result = transfer(args.root, args.to, args.packet, args.scope, args.receipt,
                              restore=args.action == "restore")
        elif args.action == "verify-backup":
            result = verify_backup(args.root, args.packet, args.scope, args.receipt)
        elif args.action == "verify":
            result = verify(args.root, args.packet, args.scope, args.receipt)
        elif args.action == "record":
            result = record(args.root, args.packet, args.scope)
        else:
            result = history(args.root)
    except DataError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, ArithmeticError, AttributeError,
            RecursionError):
        print('{"error":"DECISION_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
