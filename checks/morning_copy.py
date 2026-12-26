"""Create or verify a private, independently readable L27 calendar directory."""

import argparse
from dataclasses import dataclass, replace
from datetime import date
import errno
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import morning_calendar as calendar  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, Members, check_contents, marked, regular  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from morning import require, unique  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

MANIFEST = "morning-copy.local.json"
EVIDENCE = Path("evidence")
INDEX = "calendar.local.json"


class Archive(Members):
    """Expose the path operations used by the existing calendar verifier."""

    def resolve(self):
        path = self.root / self.relative
        require(path.resolve() == path, "BUNDLE_PATH")
        return self

    def exists(self):
        require(self.relative == Path(DEMO), "BUNDLE_PATH")
        return marked(self.root)


class States(Archive):
    def __truediv__(self, name):
        # calendar.state_file has already checked the relative JSON path.
        # Keep nested names (including spaces and Unicode) in the index namespace.
        parts = name.split("/")
        require(not Path(name).anchor and "\\" not in name and ":" not in name
                and all(part not in ("", ".", "..") and not part.endswith((".", " "))
                        for part in parts) and parts[0].casefold() != INDEX, "CALENDAR_PATH")
        return replace(self, relative=self.relative / name)

    def is_file(self):
        return (self.root / self.relative).is_file()


@dataclass(frozen=True)
class Book:
    parent: States
    data: bytes

    def resolve(self):
        return self

    def read_bytes(self):
        return self.data


def inventory(root, index, digest, first, scope, stage=None):
    regular(root, folder=True)
    regular(index.parent, folder=True)
    raw = verified(regular(index), require_id(digest))
    files = {}
    archive = Archive(root.resolve(), stage, files)
    states = States(index.parent.resolve(), stage, files, prefix=EVIDENCE)
    (archive / EVIDENCE / INDEX).record(raw)
    marker = marked(root)
    report = calendar.review(archive, Book(states, raw), digest, first)
    require(report["scope"] == scope, "CALENDAR_SCOPE")
    require(marked(root) == marker, "BUNDLE_CHANGED")
    if scope == "demo":
        # Always label synthetic copies, even if only the index declared the scope.
        label = archive / DEMO
        if stage is None:
            require(label.read_bytes() == LABEL, "BUNDLE_DEMO")
        else:
            label.record(LABEL)
    result = dict(schema="morning-copy-v1", scope=scope, firstDay=str(first), indexSha256=digest,
                  observations=report["observations"], files=files)
    if "replay" in report:
        result["replay"] = report["replay"]
    return result


def verify(root, digest):
    regular(root, folder=True)
    raw = verified(regular(root / MANIFEST), require_id(digest))
    info = json.loads(raw, object_pairs_hook=unique)
    # Derive all paths again through L27. Never read a path supplied by the manifest.
    actual = inventory(root, root / EVIDENCE / INDEX, info["indexSha256"],
                       date.fromisoformat(info["firstDay"]), info["scope"])
    require(encode(actual) == raw, "BUNDLE_INDEX")
    check_contents(root, actual["files"], MANIFEST)
    return dict(actual, status="MORNING_COPY_VERIFIED", manifestSha256=digest,
                files=len(actual["files"]), accepted=False)


def create(root, index, digest, first, scope, destination):
    target = destination.resolve()
    require(not os.path.lexists(destination) and not target.is_relative_to(root.resolve())
            and not target.is_relative_to(index.parent.resolve()), "BUNDLE_DESTINATION")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pending-morning-") as tmp:
        stage = Path(tmp) / "copy"
        stage.mkdir()
        data = encode(inventory(root, index, digest, first, scope, stage))
        (stage / MANIFEST).write_bytes(data)
        result = verify(stage, sha(data))
        publish_new(stage, destination, "BUNDLE_DESTINATION")
    return dict(result, status="MORNING_COPY_CREATED")


def error_code(error):
    cause = error
    while cause is not None:
        if isinstance(cause, OSError) and (cause.errno in (errno.ENOSPC, errno.EDQUOT)
                                           or getattr(cause, "winerror", 0) in (39, 112)):
            return "DISK_LIMIT"
        cause = cause.__cause__
    if isinstance(error, DataError):
        return str(error).split()[0]
    return "BUNDLE_IO" if isinstance(error, OSError) else "BUNDLE_INVALID"


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("create", "verify"):
        command = commands.add_parser(action)
        command.add_argument("--root", required=True, type=Path)
        command.add_argument("--sha256", required=True)
        if action == "create":
            command.add_argument("--index", required=True, type=Path)
            command.add_argument("--first-day", required=True, type=date.fromisoformat)
            command.add_argument("--scope", required=True, choices=["demo", "observation"])
            command.add_argument("--destination", required=True, type=Path)
    args = cli.parse_args(argv)
    try:
        if args.action == "create":
            result = create(args.root, args.index, args.sha256, args.first_day, args.scope, args.destination)
        else:
            result = verify(args.root, args.sha256)
    except (DataError, OSError, KeyError, ValueError, TypeError, ArithmeticError, AttributeError,
            RuntimeError) as error:
        print(json.dumps(dict(error=error_code(error))), file=sys.stderr)
        return 3
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
