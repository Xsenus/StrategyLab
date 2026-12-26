"""Build or check a self-contained, private copy of one full registry export."""

import argparse
from dataclasses import dataclass, replace
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_backup as backup  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

REGISTRY = "checkpoint.registry.local.json"
INDEX = "registry-bundle.local.json"
DEMO = "SYNTHETIC-DEMO.txt"
LABEL = b"StrategyLab synthetic data (DEMO)\n"


def regular(path, *, folder=False):
    info = path.lstat()
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    backup.require(kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT), "BUNDLE_PATH")
    return path


def marked(root):
    try:
        regular(root / DEMO)
    except FileNotFoundError:
        return False
    return True


@dataclass(frozen=True)
class Members:
    """Let the registry verifier select files. Stage exactly the bytes it reads."""

    root: Path
    stage: Path | None
    files: dict
    relative: Path = Path()

    def __truediv__(self, part):
        if part == Path():
            return self
        backup.require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", str(part)), "BUNDLE_PATH")
        return replace(self, relative=self.relative / part)

    @property
    def name(self):
        return self.relative.name

    def read_bytes(self):
        for parent in reversed(self.relative.parents):
            regular(self.root / parent, folder=True)
        return self.record(regular(self.root / self.relative).read_bytes())

    def record(self, data):
        key = self.relative.as_posix()
        entry = dict(bytes=len(data), sha256=sha(data))
        if key in self.files:
            backup.require(self.files[key] == entry, "BUNDLE_CHANGED")
        else:
            if self.stage is not None:
                target = self.stage / self.relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
            self.files[key] = entry
        return data


def inventory(root, data, stage=None):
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
    backup.require(marked(root) == demo, "BUNDLE_CHANGED")
    return dict(schema="registry-bundle-v1", demoMarker=demo, registry=info, files=files)


def check_contents(root, files):
    # Only enumerate directories reached by the verifier, never follow extra entries.
    children = {}
    for key in [INDEX, *files]:
        path = Path(key)
        while path.name:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for folder, expected in children.items():
        path = regular(root / folder, folder=True)
        backup.require({p.name for p in path.iterdir()} == expected, "BUNDLE_CONTENTS")


def verify(root, digest):
    regular(root, folder=True)
    index = backup.verified(regular(root / INDEX), digest)
    # No path in the supplied index is used for reading or enumerating files.
    data = regular(root / REGISTRY).read_bytes()
    actual = inventory(root, data)
    backup.require(encode(actual) == index, "BUNDLE_INDEX")
    check_contents(root, actual["files"])
    info = actual["registry"]
    return dict(status="BUNDLE_VERIFIED", manifestSha256=digest, registrySha256=info["sha256"],
                demoMarker=actual["demoMarker"], files=len(actual["files"]),
                jobs=info["jobs"], results=info["results"], datasets=info["datasets"])


def create(root, file, digest, destination):
    backup.require(not os.path.lexists(destination)
                   and not destination.resolve().is_relative_to(root.resolve()), "BUNDLE_DESTINATION")
    data = backup.verified(regular(file), digest)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pending-bundle-") as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        index = encode(inventory(root, data, stage))
        (stage / INDEX).write_bytes(index)
        result = verify(stage, sha(index))
        publish_new(stage, destination, "BUNDLE_DESTINATION")
    return dict(result, status="BUNDLE_CREATED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "verify"):
        command = commands.add_parser(action)
        command.add_argument("--root", required=True, type=Path)
        command.add_argument("--sha256", required=True)
        if action == "create":
            command.add_argument("--file", required=True, type=Path)
            command.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "create":
            result = create(args.root, args.file, args.sha256, args.destination)
        else:
            result = verify(args.root, args.sha256)
    except DataError as error:
        code = str(error).split()[0]
    except OSError as error:
        full = error.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(error, "winerror", 0) in (39, 112)
        code = "DISK_LIMIT" if full else "BUNDLE_IO"
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        code = "BUNDLE_INVALID"
    else:
        print(json.dumps(result))
        return 0
    print(json.dumps(dict(error=code)), file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
