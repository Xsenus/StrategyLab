"""Build a new L27 index from pinned observations or compare two retained indexes."""

import argparse
from datetime import date
import errno
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import morning  # noqa: E402
import morning_calendar as calendar  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from morning import require  # noqa: E402
from vision import DataError, sha  # noqa: E402


def review(args, path, digest):
    result = calendar.review(args.root, path, require_id(digest), args.first_day)
    require(result["scope"] == args.scope, "CALENDAR_SCOPE")
    return result


def compare(previous, current):
    # Compare verified evidence, not array positions or local file names.
    # An operator may add a night proof but cannot remove or replace one.
    if "replay" in previous:
        require("replay" in current, "INDEX_DOWNGRADE")
    days = {row["day"]: row for row in current["calendar"]}
    for old in previous["calendar"]:
        new = days[old["day"]]
        checks = {item["observation"]: item for item in new["checks"]}
        for check in old["checks"]:
            kept = checks.get(check["observation"])
            require(kept is not None and check.items() <= kept.items(), "INDEX_CHANGED")
        if "verifiedSnapshot" in old:
            require(old["verifiedSnapshot"] == new.get("verifiedSnapshot"), "INDEX_CHANGED")


class IndexCleanup(Exception):
    """The target was linked. Only the temporary name failed to disappear."""

    def __init__(self, digest):
        super().__init__("INDEX_CLEANUP")
        self.digest = digest


def publish(args, book, previous):
    target = args.index
    require(target.name.endswith(".local.json") and not os.path.lexists(target), "INDEX_DESTINATION")
    raw = morning.compact(book)
    # The calendar resolves state files relative to the index. Stage beside
    # the destination and link only the fully written and verified file.
    pending = tempfile.NamedTemporaryFile(dir=target.parent, prefix=".pending-index-", delete=False)
    linked = False
    try:
        with pending:
            pending.write(raw)
            pending.flush()
            os.fsync(pending.fileno())
        result = review(args, Path(pending.name), sha(raw))
        if args.action == "pin":
            require(result["schema"] == "morning-review-v2" and "replay" in result,
                    "INDEX_REPLAY_REQUIRED")
            compare(previous, result)
            require(previous["observations"] == result["observations"], "INDEX_CHANGED")
        try:
            os.link(pending.name, target)
        except FileExistsError as error:
            raise DataError("INDEX_DESTINATION") from error
        linked = True
        return result
    finally:
        try:
            Path(pending.name).unlink(missing_ok=True)
        except OSError as error:
            if linked:
                raise IndexCleanup(result["indexSha256"]) from error
            # Keep the original write, verification or publication error.


def add_observation(args, book, folder):
    state = Path(os.path.abspath(args.state))
    require(state.is_relative_to(folder) and args.state.resolve() == state, "CALENDAR_PATH")
    key = require_id(args.observation)
    saved = morning.artifact(args.root.resolve() / "morning-observations" / key, "observed.json", key)
    item = dict(day=saved["day"], state=state.relative_to(folder).as_posix(),
                stateSha256=require_id(args.state_sha256), observation=key)
    if args.night_evidence is not None:
        item["nightEvidence"] = require_id(args.night_evidence)
    book["observations"].append(item)


def pin_snapshots(book, pairs):
    # Never infer the expected release from the very reports under review.
    pins = {}
    for day, version in pairs:
        require(day not in pins, "INDEX_SNAPSHOT_DUPLICATE")
        pins[day] = require_id(version)
    # The calendar checks the exact set of days, then replays all of them.
    book.update(schema="morning-calendar-v2", snapshots=pins)


def execute(args):
    previous = None
    if args.action != "start":
        previous = review(args, args.previous, args.previous_sha256)
    if args.action == "compare":
        current = review(args, args.index, args.sha256)
        compare(previous, current)
    else:
        folder = args.index.parent.resolve()
        if previous is None:
            book = dict(schema="morning-calendar-v1", firstDay=str(args.first_day),
                        scope=args.scope, observations=[])
        else:
            require(args.previous.resolve().parent == folder, "INDEX_FOLDER")
            # Recheck the same pin if the previous file changed after review.
            book = json.loads(verified(args.previous, args.previous_sha256), object_pairs_hook=morning.unique)
            require(book["schema"] == "morning-calendar-v1", "INDEX_VERSION")
        if args.action == "pin":
            pin_snapshots(book, args.snapshot)
        else:
            add_observation(args, book, folder)
        current = publish(args, book, previous)
    kept = previous["observations"] if previous else 0
    result = dict(status="INDEX_COMPARED" if args.action == "compare" else "INDEX_CREATED",
                  scope=current["scope"], firstDay=current["firstDay"], sha256=current["indexSha256"],
                  previousSha256=previous["indexSha256"] if previous else None, retained=kept,
                  added=current["observations"] - kept, observations=current["observations"],
                  calendarStatus=current["status"], accepted=False)
    if args.action == "pin":
        result["replay"] = current["replay"]
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("start", "append", "pin", "compare"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--root", type=Path, required=True)
        cmd.add_argument("--first-day", required=True, type=date.fromisoformat)
        cmd.add_argument("--scope", required=True, choices=("demo", "observation"))
        cmd.add_argument("--index", type=Path, required=True)
        if action != "start":
            cmd.add_argument("--previous", type=Path, required=True)
            cmd.add_argument("--previous-sha256", required=True)
        if action == "compare":
            cmd.add_argument("--sha256", required=True)
        elif action == "pin":
            cmd.add_argument("--snapshot", action="append", nargs=2, metavar=("YYYY-MM-DD", "VERSION"),
                             default=[], help="Independent release id for each completed date (repeatable)")
        else:
            cmd.add_argument("--state", type=Path, required=True)
            cmd.add_argument("--state-sha256", required=True)
            cmd.add_argument("--observation", required=True)
            cmd.add_argument("--night-evidence")
    args = cli.parse_args(argv)
    try:
        result = execute(args)
    except IndexCleanup as error:
        print(json.dumps(dict(error="INDEX_CLEANUP", published=True, sha256=error.digest)), file=sys.stderr)
        return 2
    except DataError as error:
        code = str(error).split()[0]
    except OSError as error:
        full = error.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(error, "winerror", 0) in (39, 112)
        code = "DISK_LIMIT" if full else "INDEX_IO"
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError, RuntimeError):
        code = "CALENDAR_INPUT"
    else:
        print(json.dumps(result, sort_keys=True))
        return 0
    print(json.dumps(dict(error=code)), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
