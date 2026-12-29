"""Save or verify a detached inventory of language plans and published reports."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import sys

from dataset import bounded_bytes, publish, require_id
import language_lab as lab
from search_checkpoint import compact
from vision import sha


SCHEMA = "language-history-receipt-v1"
LIMIT = 1024 * 1024


class ReceiptError(ValueError):
    """Only fixed reason codes and validated dates may reach the console."""


def digest(directory):
    value = bounded_bytes(directory / "sha256", 64, "DIGEST_SIZE")
    return require_id(value.decode("ascii"))


def inventory(base):
    plans = lab.study_days(base / "plans")
    reports = lab.study_days(base / "reports")
    if not reports.issubset(plans):
        raise ReceiptError("ORPHAN_REPORT", min(reports - plans))
    return [
        dict(
            day=day,
            planSha256=digest(base / "plans" / day),
            reportSha256=digest(base / "reports" / day) if day in reports else None,
        )
        for day in sorted(plans)
    ]


def checked_inventory(root):
    base = root / "language"
    before = inventory(base)
    if not before:
        raise ReceiptError("NO_HISTORY")
    # Check the actual files and their links to previous selections, not just
    # their sidecars. Do not mix inventories across a concurrent publication.
    lab.reserved_picks(base)
    if before != inventory(base):
        raise ReceiptError("HISTORY_CHANGED")
    return before


def save(root, directory):
    # Normalize before publish() creates any parents. A relative path may
    # leave the history directory, but must not traverse a redirected parent.
    target = Path(os.path.abspath(directory))
    resolved = target.resolve()
    if resolved != directory.resolve() or resolved.is_relative_to(root.resolve()):
        raise ReceiptError("RECEIPT_LOCATION")
    entries = checked_inventory(root)
    body = compact(dict(schema=SCHEMA, entries=entries))
    if len(body) > LIMIT:
        raise ReceiptError("RECEIPT_SIZE")
    pin = sha(body)
    try:
        publish(target, {"receipt.json": body, "sha256": pin.encode("ascii")})
    except ValueError as err:
        raise ReceiptError("RECEIPT_CONFLICT") from err
    return dict(status="RECEIPT_SAVED", receiptSha256=pin, through=entries[-1]["day"],
                plans=len(entries), reports=sum(e["reportSha256"] is not None for e in entries))


def load_receipt(directory, pin):
    require_id(pin)
    body = bounded_bytes(directory / "receipt.json", LIMIT, "RECEIPT_SIZE")
    if sha(body) != pin or digest(directory) != pin:
        raise ReceiptError("RECEIPT_DIGEST")
    receipt = json.loads(body)
    entries = receipt["entries"]
    if not isinstance(entries, list) or not entries or compact(dict(schema=SCHEMA, entries=entries)) != body:
        raise ReceiptError("RECEIPT_FORMAT")
    previous = ""
    for entry in entries:
        day = entry["day"]
        if (set(entry) != {"day", "planSha256", "reportSha256"}
                or date.fromisoformat(day).isoformat() != day or day <= previous):
            raise ReceiptError("RECEIPT_FORMAT")
        require_id(entry["planSha256"])
        if entry["reportSha256"] is not None:
            require_id(entry["reportSha256"])
        previous = day
    return entries


def verify(root, directory, pin):
    saved = load_receipt(directory, pin)
    current = checked_inventory(root)
    completed = 0
    for i, old in enumerate(saved):
        day = old["day"]
        if i >= len(current) or current[i]["day"] != day:
            raise ReceiptError("PLAN_MISSING_OR_REORDERED", day)
        if current[i]["planSha256"] != old["planSha256"]:
            raise ReceiptError("PLAN_CHANGED", day)
        report = current[i]["reportSha256"]
        if old["reportSha256"] is None:
            completed += int(report is not None)
        elif old["reportSha256"] != report:
            raise ReceiptError("REPORT_MISSING_OR_CHANGED", day)
    return dict(status="RECEIPT_VERIFIED", receiptSha256=pin, through=saved[-1]["day"],
                verifiedPlans=len(saved), addedPlans=len(current) - len(saved),
                completedPending=completed)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Local development history")
    commands = cli.add_subparsers(dest="action", required=True)
    for name in ("save", "verify"):
        command = commands.add_parser(name)
        command.add_argument("directory", type=Path, help="Detached receipt directory")
        if name == "verify":
            command.add_argument("sha256", help="Digest recorded independently when saving")
    args = cli.parse_args(argv)
    try:
        if args.action == "save":
            result = save(args.root, args.directory)
        else:
            result = verify(args.root, args.directory, args.sha256)
    except ReceiptError as err:
        print("RECEIPT_FAILED", *err.args, file=sys.stderr)
        return 2
    except lab.PlanHistoryError as err:
        print("RECEIPT_FAILED PLAN_HISTORY", err.day, file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, LookupError, RecursionError, RuntimeError):
        print("RECEIPT_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
