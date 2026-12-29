"""Build or check a self-contained, private copy of one full registry export."""

import argparse
import errno
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_backup as backup  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, Members, check_contents, marked, recheck, regular  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

REGISTRY = "checkpoint.registry.local.json"
INDEX = "registry-bundle.local.json"


def inventory(root, data, stage=None, *, freeze_digest=None):
    files = {}
    regular(root, folder=True)
    demo = marked(root)
    members = Members(root, stage, files)
    (members / REGISTRY).record(data)
    if demo:
        marker = members / DEMO
        if stage is None:
            backup.require(marker.read_bytes() == LABEL, "BUNDLE_DEMO")
        else:
            marker.record(LABEL)  # Preserve scope without copying arbitrary operator notes.
    info = backup.verify(members, data)
    index = dict(schema="registry-bundle-v1", demoMarker=demo, registry=info, files=files)
    if freeze_digest is not None:
        from registry_freeze import verify_registration
        index.update(schema="registry-bundle-v2", freeze=verify_registration(members, data, freeze_digest))
    backup.require(marked(root) == demo, "BUNDLE_CHANGED")
    return index


def verified_export(root, digest, *, freeze_digest=None):
    regular(root, folder=True)
    index = backup.verified(regular(root / INDEX), digest)
    # No path in the supplied index is used for reading or enumerating files.
    data = regular(root / REGISTRY).read_bytes()
    actual = inventory(root, data, freeze_digest=freeze_digest)
    backup.require(encode(actual) == index, "BUNDLE_INDEX")
    recheck(root, actual["files"], INDEX, index)
    info = actual["registry"]
    result = dict(status="BUNDLE_VERIFIED", manifestSha256=digest, registrySha256=info["sha256"],
                  demoMarker=actual["demoMarker"], files=len(actual["files"]),
                  jobs=info["jobs"], results=info["results"], datasets=info["datasets"])
    if freeze_digest is not None:
        result["freeze"] = actual["freeze"]
    return result, data


def verify(root, digest, *, freeze_digest=None):
    return verified_export(root, digest, freeze_digest=freeze_digest)[0]


def check_destination(root, destination):
    backup.require(not os.path.lexists(destination)
                   and not destination.resolve().is_relative_to(root.resolve()), "BUNDLE_DESTINATION")


def recover_study(root, digest, study_id, run_id, destination, *, freeze_digest=None):
    """Recover only a description from the two IDs in a saved launch receipt."""
    from registry_freeze import study_bytes

    check_destination(root, destination)
    # Use exactly the export bytes checked against the pinned inventory. Reopening
    # the checkpoint here would detach the selected row from that verification.
    info, data = verified_export(root, digest, freeze_digest=freeze_digest)
    archive = json.loads(data, object_pairs_hook=backup.unique_fields)
    run = next((job for job in archive["jobs"] if job["id"] == run_id), None)
    backup.require(run is not None, "BUNDLE_STUDY_RUN")
    backup.require(run["spec"]["mode"] in ("explore", "validation"), "BUNDLE_STUDY_MODE")
    body, budget = study_bytes(run["spec"], run["dataset"])
    backup.require(sha(body) == study_id, "BUNDLE_STUDY")

    # Failed or cancelled jobs have no result, even if a different attempt
    # with the same passport has succeeded.
    report = next((r["digest"] for r in archive["results"]
                   if r["fingerprint"] == run["fingerprint"]), None)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pending-study-") as tmp:
        stage = Path(tmp) / "export"
        relative = Path("studies") / (study_id + ".json")
        target = stage / relative
        target.parent.mkdir(parents=True)
        target.write_bytes(body)
        check_contents(stage, {}, relative)
        backup.verified(regular(target), study_id)
        publish_new(stage, destination, "BUNDLE_DESTINATION")
    return dict(status="STUDY_RECOVERED", manifestSha256=digest, registrySha256=info["registrySha256"],
                demoMarker=info["demoMarker"], studyId=study_id, runId=run_id, state=run["state"],
                dataset=run["dataset"], budget=budget, resultDigest=report)


def create(root, file, digest, destination, *, freeze_digest=None):
    check_destination(root, destination)
    data = backup.verified(regular(file), digest)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pending-bundle-") as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        index = encode(inventory(root, data, stage, freeze_digest=freeze_digest))
        (stage / INDEX).write_bytes(index)
        result = verify(stage, sha(index), freeze_digest=freeze_digest)
        publish_new(stage, destination, "BUNDLE_DESTINATION")
    return dict(result, status="BUNDLE_CREATED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "verify", "recover-study"):
        command = commands.add_parser(action)
        command.add_argument("--root", required=True, type=Path)
        command.add_argument("--sha256", required=True)
        command.add_argument("--freeze-sha256", help="Independent pin of the registered validation decision")
        if action == "create":
            command.add_argument("--file", required=True, type=Path)
        if action == "recover-study":
            command.add_argument("--study-id", required=True, help="studyId from the saved launch receipt")
            command.add_argument("--run-id", required=True, help="id from the same launch receipt")
        if action != "verify":
            command.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "create":
            result = create(args.root, args.file, args.sha256, args.destination, freeze_digest=args.freeze_sha256)
        elif args.action == "recover-study":
            result = recover_study(args.root, args.sha256, args.study_id, args.run_id,
                                   args.destination, freeze_digest=args.freeze_sha256)
        else:
            result = verify(args.root, args.sha256, freeze_digest=args.freeze_sha256)
    except DataError as error:
        code = str(error).split()[0]
    except OSError as error:
        full = error.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(error, "winerror", 0) in (39, 112)
        code = "DISK_LIMIT" if full else "BUNDLE_IO"
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, IndexError, RecursionError):
        code = "BUNDLE_INVALID"
    else:
        print(json.dumps(result))
        return 0
    print(json.dumps(dict(error=code)), file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
