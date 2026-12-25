"""Read-only inventory of Windows profile owner records. No cleanup or process control."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import stat
import sys

MAX_RECORD = 256


def _plain(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("unexpected path type")


def _root(path):
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\"):
        raise ValueError("expected an absolute local path")
    for item in (*reversed(path.parents), path):
        _plain(item, stat.S_ISDIR)


def _visible(path):
    try:
        _plain(path, stat.S_ISDIR)
    except FileNotFoundError:
        return False
    return True


def _read(marker):
    if sys.platform != "win32":
        with marker.open("rb") as stream:
            return stream.read(MAX_RECORD + 1)

    # Python's open() maps both access denied and sharing violations to
    # errno 13. Keep the Windows error code and allow concurrent cleanup.
    import _winapi as win

    share_read_write_delete = 1 | 2 | 4
    open_reparse_point = 0x00200000
    handle = win.CreateFile(str(marker), win.GENERIC_READ, share_read_write_delete, 0,
                            win.OPEN_EXISTING, open_reparse_point, 0)
    try:
        return win.ReadFile(handle, MAX_RECORD + 1)[0]
    finally:
        win.CloseHandle(handle)


def _inspect(marker, packages):
    match = re.fullmatch(r"sl-owner-([0-9a-f]{32})\.lease", marker.name)
    if not match:
        return "INVALID"
    profile = "StrategyLab." + match[1]
    try:
        try:
            _plain(marker, stat.S_ISREG)
            raw = _read(marker)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32:
                return "BUSY"
            raise
        if len(raw) > MAX_RECORD:
            return "INVALID"
        data = json.loads(raw.decode("ascii"))
        folder = data.get("folder") if isinstance(data, dict) else None
        if not isinstance(folder, str) or not re.fullmatch(r"sl-model-[a-z0-9]{8}\.[a-z0-9]{3}", folder):
            return "INVALID"
        # Require the owner's exact v1 encoding, including field order. This
        # also rules out duplicate properties, extra keys and bool/int aliases.
        expected = dict(schema=1, profile=profile, folder=folder)
        if raw != json.dumps(expected, separators=(",", ":")).encode("ascii"):
            return "INVALID"
        workspace = _visible(marker.parent / folder)
        package = _visible(packages / profile)
        if workspace and package:
            return "BOTH"
        if workspace:
            return "WORKSPACE_ONLY"
        if package:
            return "PACKAGE_ONLY"
        return "NO_VISIBLE_PATHS"
    except (ValueError, RecursionError):
        return "INVALID"
    except FileNotFoundError:
        return "CHANGED"
    except OSError:
        return "UNAVAILABLE"


def inventory(temp, packages):
    try:
        _root(temp)
        _root(packages)
        counts = Counter(_inspect(item, packages) for item in temp.iterdir()
                         if item.name.lower().startswith("sl-owner-") and item.name.lower().endswith(".lease"))
        _root(temp)
        _root(packages)
    except (OSError, ValueError):
        return {"status": "UNAVAILABLE", "counts": None}
    return {"status": "REVIEW" if counts else "NO_RECORDS", "counts": dict(counts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--temp", type=Path, required=True, help="Local temporary directory of the Windows owner")
    args = parser.parse_args()
    base = os.environ.get("LOCALAPPDATA")
    if sys.platform == "win32" and base:
        report = inventory(args.temp, Path(base) / "Packages")
    else:
        report = {"status": "UNAVAILABLE", "counts": None}
    print(json.dumps(report, sort_keys=True))
    return {"NO_RECORDS": 0, "REVIEW": 1, "UNAVAILABLE": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
