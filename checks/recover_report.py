"""Rebuild or verify one pinned local report without a registry or a network."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from atomic_directory import publish_new  # noqa: E402
from dataset import read_dataset, require_id, verified  # noqa: E402
from search import PLAN_SHA, protocol, search  # noqa: E402
from vision import DataError  # noqa: E402

if __package__:
    from . import recover_windows
else:
    import recover_windows


def copy_input(source, target, relative, digest):
    path = (source / relative).resolve(strict=True)
    if not path.is_relative_to(source):
        raise DataError("BACKUP_PATH")
    data = verified(path, digest)
    if target is not None:
        out = target / relative
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    return data


def read_report(root, digest):
    protocol()
    folder = Path("search") / require_id(digest)
    raw = copy_input(root, None, folder / "summary.json", digest)
    summary = json.loads(raw)
    if summary["protocol"] != PLAN_SHA:
        raise DataError("PROTOCOL_CHANGED")
    mode = summary["spec"]["mode"]
    if mode not in ("explore", "validation", "research"):
        raise DataError("REPORT_MODE")
    version = require_id(summary["dataset"])
    prefix = Path("validation") if mode == "validation" else Path()
    return summary, mode, version, prefix, folder


def check_directory(path, names):
    # Do not follow links to files left behind on the source machine.
    entries = list(path.iterdir())
    if {p.name for p in entries} != set(names):
        raise DataError("RESTORE_CONTENTS")
    if any(p.is_symlink() or p.resolve(strict=True) != p for p in entries):
        raise DataError("BACKUP_PATH")


def verify_restored(root, digest):
    """Check a standalone export against an independently saved report digest."""
    root = root.resolve(strict=True)
    summary, mode, version, prefix, folder = read_report(root, digest)
    if mode == "validation":
        check_directory(root, {"search", "validation"})
        check_directory(root / prefix, {"versions", "snapshots"})
    else:
        check_directory(root, {"search", "versions", "snapshots"})
    check_directory(root / "search", {digest})
    check_directory(root / prefix / "versions", {version})
    release = root / prefix / "versions" / version
    check_directory(release, {"manifest.json", "quality.json"})
    manifest = json.loads(verified(release / "manifest.json", version))
    snapshots = {require_id(item["id"]) for item in manifest["series"].values()}
    check_directory(root / prefix / "snapshots", snapshots)
    for snapshot in snapshots:
        check_directory(root / prefix / "snapshots" / snapshot, {"manifest.json", "source.csv", "bars.csv"})
    read_dataset(root / prefix, version, validation=mode == "validation")

    files = {"summary.json": digest}
    if mode == "validation":
        files["bootstrap.json"] = summary["bootstrap"]
    rows = summary["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 160:
        raise DataError("RESTORE_CONTENTS")
    for row in rows:
        key = row["id"]
        if not re.fullmatch(r"(BTC|ETH)-[a-z]{2,12}(-and-[a-z]{2,12})?-[0-9]{1,3}", key):
            raise DataError("RESTORE_CONTENTS")
        name = key + ".json"
        if name in files:
            raise DataError("RESTORE_CONTENTS")
        files[name] = row["hash"]
    check_directory(root / folder, files)
    for name, checksum in files.items():
        verified(root / folder / name, checksum)
    return dict(status="VERIFIED", mode=mode, dataset=version, digest=digest, variants=len(rows))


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
    release = prefix / "versions" / version
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".restore-") as temp:
        stage = Path(temp)
        manifest = json.loads(copy_input(backup, stage, release / "manifest.json", version))
        copy_input(backup, stage, release / "quality.json", manifest["quality_sha256"])
        for entry in manifest["series"].values():
            pair = prefix / "snapshots" / require_id(entry["id"])
            meta = json.loads(copy_input(backup, stage, pair / "manifest.json",
                                        entry["manifest_sha256"]))
            for name in ("source", "bars"):
                copy_input(backup, stage, pair / (name + ".csv"), meta[name + "_sha256"])

        if mode == "research" and recover_windows.queued(summary):
            actual = recover_windows.replay(stage, summary)
        else:
            actual = search(stage, spec, version, previous=previous)
        if actual != digest:
            rebuilt = json.loads(verified(stage / "search" / actual / "summary.json", actual))
            if rebuilt["fingerprint"] != summary["fingerprint"]:
                raise DataError("REPLAY_ENVIRONMENT_CHANGED")
            raise DataError("REPLAY_RESULT_CHANGED")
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
        print(json.dumps({"error": str(error)}), file=sys.stderr)
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError):
        print('{"error":"BACKUP_INVALID_OR_INACCESSIBLE"}', file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
