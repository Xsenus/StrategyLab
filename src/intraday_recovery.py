"""Save the inputs of one offline intraday series and rebuild its committed prefix."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import time

from atomic_directory import publish_new
from dataset import _release_parents, bounded_bytes, require_id
import intraday as lab
import intraday_batch as batch
from search_checkpoint import compact
from search_storage import disk_errors
from verify_evolution_matrix import INPUT_ERRORS, MatrixError, unique_object
from verify_intraday_matrix import check_markets
from vision import DataError, sha


def destination(source, target):
    if not target.name or target.name == "..":
        raise MatrixError("COPY_TARGET")
    _release_parents(target)
    target = target.parent.resolve(strict=True) / target.name
    if batch.present(target) or target.is_relative_to(source.resolve(strict=True)):
        raise MatrixError("COPY_TARGET")
    return target


@contextmanager
def staging(target, size):
    batch.check_space(target.parent, size)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".intraday-") as directory:
        staged = Path(directory) / "copy"
        staged.mkdir()
        yield staged
        batch.check_space(target.parent, 0)
        try:
            publish_new(staged, target, "COPY_TARGET")
        except DataError as err:
            raise MatrixError("COPY_TARGET") from err


def inputs(source, plans):
    daily = plans["1d"]
    symbol, through, full, short = batch.snapshots(
        source, daily["snapshot"], daily["seed"], daily["population"],
        daily["generations"], daily["islands"],
    )
    if (symbol != daily["symbol"] or through != daily["through"]
            or sha(short["manifest.json"]) != plans["5m"]["snapshot"]):
        raise MatrixError("SNAPSHOT_MISMATCH")
    return full, short


def check_mark(pin, rows, expected):
    if batch.mark(pin, rows) != require_id(expected):
        raise MatrixError("PROGRESS_MISMATCH")


def read_index(source):
    raw = bounded_bytes(source / "index.json", 4096, "INDEX_SIZE")
    try:
        index = json.loads(raw, object_pairs_hook=unique_object)
        # JSON keys are sorted by compact(), not by the study calendar.
        if not isinstance(index, dict):
            raise ValueError("INDEX_TYPE")
        rows = {frame: require_id(index[frame]) for frame in batch.FRAMES[:len(index)]}
        if compact(rows) != raw:
            raise ValueError("INDEX_CONTENT")
        return rows
    except INPUT_ERRORS as err:
        raise MatrixError("INDEX_INVALID") from err


def recheck_files(folder, files, *, exact=False):
    """Compare only independently derived names with the original input bytes."""
    try:
        for name, data in files.items():
            if bounded_bytes(folder / name, len(data), "COPY_SIZE") != data:
                raise MatrixError("COPY_MISMATCH")
        if exact and {path.name for path in folder.iterdir()} != set(files):
            raise MatrixError("COPY_MISMATCH")
    except (DataError, FileNotFoundError, NotADirectoryError) as err:
        raise MatrixError("COPY_MISMATCH") from err


def pack(root, pin, target, expected):
    target = destination(root, target)
    folder = root / "intraday"
    series = folder / "batches" / require_id(pin)
    spec = bounded_bytes(series / "input" / "batch.json", 4096, "BATCH_SIZE")
    plans = batch.decode_plans(spec, pin)
    rows = batch.checkpoint(folder, series, pin, plans)
    check_mark(pin, rows, expected)
    check_markets(folder, plans)
    # Derive all names from the pinned calendar. No cache, pending reports,
    # lock files or neighbouring studies can enter the recovery directory.
    daily = folder / "markets" / plans["1d"]["snapshot"]
    full, short = inputs(daily, plans)
    files = {**full, "batch.json": spec, "index.json": compact(rows)}
    size = sum(map(len, files.values()))
    state = batch.progress(pin, rows, 0)
    with staging(target, size) as staged:
        for name, data in files.items():
            with (staged / name).open("xb") as stream:
                stream.write(data)
        if batch.resume(root, pin) != state:
            raise MatrixError("CHECKPOINT_CHANGED")
        recheck_files(daily, full)
        recheck_files(folder / "markets" / plans["5m"]["snapshot"], short)
        recheck_files(staged, files, exact=True)
    return dict(state, status="INTRADAY_PACKED", files=len(files), bytes=size, verifiedStudies=0)


def restore(source, pin, target, expected, seconds=None):
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 900):
        raise MatrixError("TIME_CONFIG")
    deadline = None if seconds is None else time.monotonic() + seconds
    target = destination(source, target)
    spec = bounded_bytes(source / "batch.json", 4096, "BATCH_SIZE")
    plans = batch.decode_plans(spec, require_id(pin))
    index = read_index(source)
    check_mark(pin, index, expected)
    full, short = inputs(source, plans)
    size = (sum(map(len, full.values())) + sum(map(len, short.values()))
            + len(spec) + len(index) * (lab.LIMIT + 8192))
    with staging(target, size) as staged:
        folder = staged / "intraday"
        series = folder / "batches" / pin
        batch.store(staged, folder / "markets" / plans["1d"]["snapshot"], full)
        batch.store(folder, folder / "markets" / plans["5m"]["snapshot"], short)
        batch.store(folder, series / "input", {"batch.json": spec})
        # The staging directory is private. Use the same commit points as run
        # and stop at the first discrepancy, without computing later frames.
        rows = {}
        for frame, digest in index.items():
            rows = batch.checked_calculation(staged, series, rows, frame, plans[frame], deadline)
            if rows[frame] != digest:
                raise MatrixError("REPLAY_MISMATCH", frame)
        if deadline is not None:
            batch.remaining(deadline)
        check_markets(folder, plans)
        state = batch.resume(staged, pin)
        if state != batch.progress(pin, index, 0):
            raise MatrixError("CHECKPOINT_CHANGED")
        # A long replay can outlive a change to the original recovery media.
        recheck_files(source, {**full, "batch.json": spec, "index.json": compact(index)})
        if deadline is not None:
            batch.remaining(deadline)
    return dict(state, status="INTRADAY_RESTORED", verifiedStudies=len(index))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Study root for pack, recovery directory for restore")
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("pack", "restore"):
        command = commands.add_parser(action, allow_abbrev=False)
        command.add_argument("batch", help="Original batchSha256")
        command.add_argument("target", type=Path, help="New directory outside the source root")
        command.add_argument("--expect", required=True, help="Exact progressSha256 from a separate log")
        if action == "restore":
            command.add_argument("--seconds", type=int, help="Shared replay budget, 1 to 900 seconds")
    args = cli.parse_args(argv)
    try:
        with disk_errors():
            if args.action == "pack":
                result = pack(args.root, args.batch, args.target, args.expect)
            else:
                result = restore(args.root, args.batch, args.target, args.expect, args.seconds)
    except MatrixError as err:
        print("INTRADAY_RECOVERY_FAILED", *err.args, file=sys.stderr)
        return 2
    except PermissionError:
        print("INTRADAY_RECOVERY_FAILED COPY_ACCESS", file=sys.stderr)
        return 2
    except INPUT_ERRORS as err:
        code = str(err) if isinstance(err, DataError) and str(err) in ("DISK_LIMIT", "DISK_CONFIG") else "INVALID_INPUT"
        print("INTRADAY_RECOVERY_FAILED", code, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
