"""Inspect the two dated files for a planned L28 restart. No job or database access."""

import argparse
from datetime import date
import json
from pathlib import Path
import stat

from night_audit import daily_id

ROOT = Path(__file__).resolve().parents[1]
INDIRECT = stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE


def inspect_file(root, relative, *, marker):
    path = root
    try:
        # lstat on the leaf alone would still follow redirected parent directories.
        for part in relative.parts[:-1]:
            path /= part
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & INDIRECT:
                return "INVALID"
        info = (path / relative.name).lstat()
    except FileNotFoundError:
        # NightOrigin can create missing directories, but never replaces a receipt.
        return "MISSING" if marker else "VACANT"
    except OSError:
        return "UNKNOWN"
    if not marker:
        return "OCCUPIED"
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size
            or getattr(info, "st_file_attributes", 0) & (INDIRECT | stat.FILE_ATTRIBUTE_READONLY)):
        return "INVALID"
    return "EMPTY"


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--day", action="append", required=True, help="One Novosibirsk date (YYYY-MM-DD)")
    days = cli.parse_args(argv).day
    try:
        day, = days
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except ValueError:
        cli.error("expected one calendar date in YYYY-MM-DD format")

    marker = inspect_file(ROOT, Path("runs/night-handoff") / f"{day}.ready", marker=True)
    receipt = inspect_file(ROOT, Path("runs/night-origin/strategylab_dev") / f"{daily_id(day)}.json",
                           marker=False)
    clear = marker == "EMPTY" and receipt == "VACANT"
    print(json.dumps(dict(day=day, status="FILES_CLEAR" if clear else "BLOCKED",
                          marker=marker, receipt=receipt, databaseChecked=False, accepted=False)))
    return 0 if clear else 1


if __name__ == "__main__":
    raise SystemExit(main())
