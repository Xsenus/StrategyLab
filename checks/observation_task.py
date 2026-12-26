"""Check or update an existing, pinned DEMO calendar from a scheduled task."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import dataset  # noqa: E402
import observation as obs  # noqa: E402
from vision import DataError  # noqa: E402


def task(action, root, source, anchor):
    dataset.require_id(anchor)
    obs.ensure(source in ("synthetic", "local"), "OBS_SOURCE")
    obs.ensure(root.is_absolute() and not root.drive.startswith("\\\\") and
               not str(root).startswith("//") and ".." not in root.parts, "OBS_PATH")
    try:
        dataset._release_parents(root)
        dataset._release_entry(root, folder=True)
        dataset._release_entry(root / "calendar.sqlite3")
    except FileNotFoundError as exc:
        raise DataError("OBS_NOT_STARTED") from exc
    except DataError as exc:
        raise DataError("OBS_PATH") from exc

    result = dict(mode="DEMO", accepted=False, source=source, anchor=anchor)
    if action == "check":
        with obs.connection(root, read_only=True) as db:
            obs.check_journal_writes(db, ("pilot", "event"), "OBS_SCHEMA")
            spec, _, _, head = obs.restore(db, obs.clock(), anchor)
            obs.ensure(spec["source"] == source, "OBS_SOURCE_LOCKED")
            if source == "local":
                obs.ensure(dataset.DLL.is_file() and shutil.which("dotnet"), "OBS_IMPORTER")
            return dict(result, status="CHECKED", head=head, firstReport=spec["first_report"])

    obs.ensure(action == "run", "OBS_ACTION")
    event, head, appended = obs.observe_checked(root, anchor=anchor, expected_source=source)
    return dict(result, status=event["status"], head=head, appended=appended,
                attempt=event["attempt"], recordedUtc=event["recorded"],
                candle=event["candle"], timely=event["timely"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("check", "run"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--source", required=True, choices=("synthetic", "local"))
    parser.add_argument("--anchor", required=True)
    args = parser.parse_args()
    try:
        result = task(args.action, args.root, args.source, args.anchor)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in ("CHECKED", "READY") else 4
    except DataError as exc:
        print(json.dumps({"error": str(exc).split()[0]}), file=sys.stderr)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        print('{"error":"OBS_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
