"""Rebuild one pinned local report in a new directory without a registry or a network."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dataset import read_dataset, require_id, verified  # noqa: E402
from search import PLAN_SHA, protocol, search  # noqa: E402
from vision import DataError  # noqa: E402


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


def restore(backup, digest, destination):
    """The trusted report ID comes from the operator's independent inventory."""
    digest = require_id(digest)
    backup = backup.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(backup):
        raise DataError("DESTINATION")
    protocol()
    folder = Path("search") / digest
    raw = copy_input(backup, None, folder / "summary.json", digest)
    summary = json.loads(raw)
    if summary["protocol"] != PLAN_SHA:
        raise DataError("PROTOCOL_CHANGED")
    spec = summary["spec"]
    mode = spec["mode"]
    if mode not in ("explore", "validation", "research"):
        raise DataError("REPORT_MODE")
    previous = summary["research"]["previous"] if mode == "research" else []
    version = require_id(summary["dataset"])
    prefix = Path("validation") if mode == "validation" else Path()
    release = prefix / "versions" / version
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp)
        manifest = json.loads(copy_input(backup, stage, release / "manifest.json", version))
        copy_input(backup, stage, release / "quality.json", manifest["quality_sha256"])
        for entry in manifest["series"].values():
            pair = prefix / "snapshots" / require_id(entry["id"])
            meta = json.loads(copy_input(backup, stage, pair / "manifest.json",
                                        entry["manifest_sha256"]))
            for name in ("source", "bars"):
                copy_input(backup, stage, pair / (name + ".csv"), meta[name + "_sha256"])

        actual = search(stage, spec, version, previous=previous)
        if actual != digest:
            rebuilt = json.loads(verified(stage / "search" / actual / "summary.json", actual))
            if rebuilt["fingerprint"] != summary["fingerprint"]:
                raise DataError("REPLAY_ENVIRONMENT_CHANGED")
            raise DataError("REPLAY_RESULT_CHANGED")
        # Export only the reconstructed files, never any previous report, lock or latest pointer.
        destination.mkdir()
        shutil.copytree(stage / prefix / "versions", destination / prefix / "versions")
        shutil.copytree(stage / prefix / "snapshots", destination / prefix / "snapshots")
        shutil.copytree(stage / folder, destination / folder)
        # A successful replay verified the staging inputs, not the exported copy.
        read_dataset(destination / prefix, version, validation=mode == "validation")
        verified(destination / folder / "summary.json", digest)
        for row in summary["rows"]:
            verified(destination / folder / (row["id"] + ".json"), row["hash"])
        if "bootstrap" in summary:
            verified(destination / folder / "bootstrap.json", summary["bootstrap"])
    return dict(status="RESTORED", mode=mode, dataset=version, digest=digest,
                variants=len(summary["rows"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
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
