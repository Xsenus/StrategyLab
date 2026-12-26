"""Private file staging for read-only verifiers of local archives."""

from dataclasses import dataclass, replace
from pathlib import Path
import re
import stat

from vision import DataError, sha

DEMO = "SYNTHETIC-DEMO.txt"
LABEL = b"StrategyLab synthetic data (DEMO)\n"


def require(condition, code):
    if not condition:
        raise DataError(code)


def regular(path, *, folder=False):
    info = path.lstat()
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    require(kind(info.st_mode) and (folder or info.st_nlink == 1) and not (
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
    """Stage only bytes selected and read by the verifier."""

    root: Path
    stage: Path | None
    files: dict
    relative: Path = Path()
    prefix: Path = Path()

    def __truediv__(self, part):
        if part == Path():
            return self
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", str(part)), "BUNDLE_PATH")
        return replace(self, relative=self.relative / part)

    @property
    def name(self):
        return self.relative.name

    def read_bytes(self):
        for parent in reversed(self.relative.parents):
            regular(self.root / parent, folder=True)
        return self.record(regular(self.root / self.relative).read_bytes())

    def record(self, data):
        key = (self.prefix / self.relative).as_posix()
        entry = dict(bytes=len(data), sha256=sha(data))
        if key in self.files:
            require(self.files[key] == entry, "BUNDLE_CHANGED")
        else:
            if self.stage is not None:
                target = self.stage / self.prefix / self.relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
            self.files[key] = entry
        return data


def check_contents(root, files, index):
    # Only enumerate directories reached by the verifier, never follow extra entries.
    children = {}
    for key in [index, *files]:
        path = Path(key)
        while path.name:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for folder, expected in children.items():
        path = regular(root / folder, folder=True)
        require({p.name for p in path.iterdir()} == expected, "BUNDLE_CONTENTS")
