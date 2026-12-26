"""Rebuild or verify one pinned local report without a registry or a network."""

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
if __package__:
    from . import replay_difference, snapshot_copy
else:
    # -I omits the script directory, including sibling recovery helpers.
    sys.path.insert(1, str(Path(__file__).resolve().parent))
    import replay_difference
    import snapshot_copy

from atomic_directory import publish_new  # noqa: E402
from contracts import unique_object  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from idea_evidence import check_report_scope  # noqa: E402
from search import PLAN_SHA, compact, protocol, search  # noqa: E402
from vision import DataError, sha  # noqa: E402

if __package__:
    from . import recover_windows
else:
    import recover_windows


def copy_input(source, target, relative, digest):
    check_path(source, relative, directory=False)
    try:
        data = verified(source / relative, digest)
    except DataError as exc:
        raise MemberError(str(exc), relative) from exc
    except OSError as exc:
        raise MemberError("BACKUP_INVALID_OR_INACCESSIBLE", relative) from exc
    if target is not None:
        out = target / relative
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    return data


def read_report(root, digest):
    protocol()
    folder = Path("search") / require_id(digest)
    raw = copy_input(root, None, folder / "summary.json", digest)
    try:
        summary = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError as exc:
        raise MemberError("RESTORE_CONTENTS", folder / "summary.json") from exc
    if summary["protocol"] != PLAN_SHA:
        raise DataError("PROTOCOL_CHANGED")
    mode = summary["spec"]["mode"]
    if mode not in ("explore", "validation", "research"):
        raise DataError("REPORT_MODE")
    version = require_id(summary["dataset"])
    prefix = Path("validation") if mode == "validation" else Path()
    return summary, mode, version, prefix, folder


class MemberError(DataError):
    """Report only a name constructed from the protocol and validated IDs."""

    def __init__(self, code, relative):
        super().__init__(code)
        self.member = relative.as_posix()


def check_path(root, relative, *, directory):
    # The operator supplies a fixed local root. Inspect each component before
    # descending into it. Neither junctions nor special files are report inputs.
    if relative.anchor or ".." in relative.parts:
        raise DataError("BACKUP_PATH")
    part = Path()
    for name in relative.parts:
        part /= name
        try:
            info = (root / part).lstat()
        except OSError as exc:
            raise MemberError("BACKUP_INVALID_OR_INACCESSIBLE", part) from exc
        want_dir = directory or part != relative
        expected = stat.S_ISDIR if want_dir else stat.S_ISREG
        # A hard link outside the export is invisible to the directory inventory.
        if (not expected(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (not want_dir and info.st_nlink != 1)):
            raise MemberError("BACKUP_PATH", part)


def check_directory(root, relative, names):
    check_path(root, relative, directory=True)
    try:
        found = {item.name for item in (root / relative).iterdir()}
    except OSError as exc:
        raise MemberError("BACKUP_INVALID_OR_INACCESSIBLE", relative) from exc
    missing = set(names) - found
    if missing:
        raise MemberError("RESTORE_CONTENTS", relative / min(missing))
    if found != set(names):
        # Unexpected names may contain unrelated, private information.
        raise MemberError("RESTORE_CONTENTS", relative)


class ReplayChanged(DataError):
    def __init__(self, difference):
        super().__init__("REPLAY_RESULT_CHANGED")
        self.difference = difference


def diagnostic_detail(root, relative, digest):
    # A backup may have only the summary. Never require old detail files
    # to recover a correct report or read an unbounded file for diagnostics.
    limit = 4 * 1024 * 1024
    check_path(root, relative, directory=False)
    with (root / relative).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or sha(raw) != require_id(digest):
        raise DataError("INVALID_DETAIL")
    item = json.loads(raw)
    if compact(item) != raw:
        raise DataError("INVALID_DETAIL")
    return item


def copy_release(source, target, prefix, version):
    # A backup can contain multiple releases. A standalone export must be exact.
    release = prefix / "versions" / version
    if target is None:
        check_directory(source, prefix / "versions", {version})
        check_directory(source, release, {"manifest.json", "quality.json"})
    manifest = json.loads(copy_input(source, target, release / "manifest.json", version))
    copy_input(source, target, release / "quality.json", manifest["quality_sha256"])
    entries = manifest["series"].values()
    if target is None:
        check_directory(source, prefix / "snapshots", {require_id(item["id"]) for item in entries})
    for entry in entries:
        pair = prefix / "snapshots" / require_id(entry["id"])
        if target is None:
            check_directory(source, pair, {"manifest.json", "source.csv", "bars.csv"})
        meta = json.loads(copy_input(source, target, pair / "manifest.json", entry["manifest_sha256"]))
        for name in ("source", "bars"):
            copy_input(source, target, pair / (name + ".csv"), meta[name + "_sha256"])
    # Check the staged bytes before any replay, and the exported copy on readback.
    location = {}
    try:
        return snapshot_copy.check_copy(target or source, version, prefix == Path("validation"), location)
    except DataError as exc:
        if "file" in location:
            raise MemberError(str(exc), Path(location["file"])) from exc
        raise


def check_scope(summary, folder, demo):
    try:
        check_report_scope(summary, demo, "RESTORE_SCOPE")
    except DataError as exc:
        raise MemberError(str(exc), folder / "summary.json") from exc


def verify_restored(root, digest):
    """Check a standalone export against an independently saved report digest."""
    root = root.resolve(strict=True)
    summary, mode, version, prefix, folder = read_report(root, digest)
    if mode == "validation":
        check_directory(root, Path(), {"search", "validation"})
        check_directory(root, prefix, {"versions", "snapshots"})
    else:
        check_directory(root, Path(), {"search", "versions", "snapshots"})
    check_directory(root, Path("search"), {digest})
    demo = copy_release(root, None, prefix, version)

    files = {"summary.json": digest}
    if mode == "validation":
        files["bootstrap.json"] = summary["bootstrap"]
    rows = replay_difference.variant_rows(summary)
    check_scope(summary, folder, demo)
    for key, row in rows.items():
        files[key + ".json"] = row["hash"]
    check_directory(root, folder, files)
    for name, checksum in files.items():
        copy_input(root, None, folder / name, checksum)
    result = dict(status="VERIFIED", mode=mode, dataset=version, digest=digest, variants=len(rows))
    if demo:
        result["demo"] = True
    return result


def restore(backup, digest, destination):
    """The trusted report ID comes from the operator's independent inventory."""
    digest = require_id(digest)
    backup = backup.resolve(strict=True)
    if os.path.lexists(destination):
        raise DataError("DESTINATION")
    destination = destination.parent.resolve() / destination.name
    if destination.is_relative_to(backup):
        raise DataError("DESTINATION")
    summary, mode, version, prefix, folder = read_report(backup, digest)
    spec = summary["spec"]
    previous = summary["research"]["previous"] if mode == "research" else []
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".restore-") as temp:
        stage = Path(temp)
        demo = copy_release(backup, stage, prefix, version)
        # A replay may start with a producer header alone. The final exported
        # report must contain every variant and pass verification in full.
        check_scope({"rows": [], **summary}, folder, demo)

        if mode == "research" and recover_windows.queued(summary):
            actual = recover_windows.replay(stage, summary)
        else:
            actual = search(stage, spec, version, previous=previous)
        if actual != digest:
            rebuilt = json.loads(verified(stage / "search" / actual / "summary.json", actual))
            if rebuilt["fingerprint"] != summary["fingerprint"]:
                raise DataError("REPLAY_ENVIRONMENT_CHANGED")

            def read_pair(key, original, current):
                name = key + ".json"
                return (diagnostic_detail(backup, folder / name, original),
                        diagnostic_detail(stage, Path("search") / require_id(actual) / name, current))

            raise ReplayChanged(replay_difference.locate(summary, rebuilt, read_pair))
        # Export only the reconstructed files, never any previous report, lock or latest pointer.
        export = stage / "export"
        shutil.copytree(stage / prefix / "versions", export / prefix / "versions")
        shutil.copytree(stage / prefix / "snapshots", export / prefix / "snapshots")
        shutil.copytree(stage / folder, export / folder)
        result = verify_restored(export, digest)
        # Competing recoveries may have finished during replay. Publish only a
        # complete, nonempty directory on the same volume, never merge trees.
        publish_new(export, destination, "DESTINATION")
    return dict(result, status="RESTORED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--backup", type=Path)
    mode.add_argument("--verify-restored", type=Path, help="Check a standalone restored directory in place")
    parser.add_argument("--digest", required=True)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    if (args.backup is None) != (args.destination is None):
        parser.error("--destination must be used together with --backup")
    try:
        if args.verify_restored is not None:
            result = verify_restored(args.verify_restored, args.digest)
        else:
            result = restore(args.backup, args.digest, args.destination)
    except DataError as error:
        details = {"error": str(error)}
        if isinstance(error, MemberError):
            details["member"] = error.member
        elif isinstance(error, ReplayChanged):
            details["difference"] = error.difference
        print(json.dumps(details), file=sys.stderr)
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError):
        print('{"error":"BACKUP_INVALID_OR_INACCESSIBLE"}', file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
