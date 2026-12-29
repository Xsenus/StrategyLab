"""Copy one exact batch to a new local directory and replay it before publication."""

import argparse
import json
from pathlib import Path
import sys
import tempfile

from atomic_directory import publish_new
from dataset import _release_entry, _release_parents, bounded_bytes, require_id
from evolution import LIMIT as REPORT_LIMIT
import evolution_batch as batch
from evolution_batch import BatchError
import evolution_market as market
from search_checkpoint import compact
from search_storage import disk_errors
from verify_evolution_matrix import INDEX_LIMIT, INPUT_ERRORS
from vision import DataError, sha


def collect(root, pin, plans, index, ready):
    """Derive names from validated IDs and the market calendar, never a directory listing."""
    files = {}

    def add(path, limit):
        files[path] = bounded_bytes(root / path, limit, "COPY_MEMBER")

    folder = Path("evolution")
    series = folder / "batches" / pin
    add(series / "input" / "batch.json", 4096)
    snapshots = {plan["symbol"]: plan["snapshot"] for plan in plans}
    for symbol, digest in snapshots.items():
        path = folder / "markets" / digest
        try:
            add(path / "manifest.json", 32 * 1024)
            for month in market.MONTHS:
                name = market._path(symbol, month).rsplit("/", 1)[1]
                raw, proof = market._read(root / path, name)
                files[path / name] = raw
                files[path / (name + ".CHECKSUM")] = proof
        except INPUT_ERRORS as err:
            raise BatchError("MARKET_INVALID", symbol) from err
    for i, row in enumerate(index.splitlines()):
        digest = require_id(json.loads(row)["digest"])
        add(series / "parts" / f"{i + 1:02}" / "digest", 64)
        add(folder / "plans" / sha(compact(plans[i])) / "plan.json", 4096)
        add(folder / "studies" / digest / "report.json", REPORT_LIMIT)
    if ready:
        add(series / "complete" / "matrix.jsonl", INDEX_LIMIT)
    return files


def recheck(root, staged, files):
    """Compare selected input and output bytes, allowing unrelated files only at source."""
    children = {}
    try:
        for path, data in files.items():
            for base in (root, staged):
                if bounded_bytes(base / path, len(data), "COPY_MEMBER") != data:
                    raise BatchError("COPY_MISMATCH")
            while path.parts:
                children.setdefault(path.parent, set()).add(path.name)
                path = path.parent
        for parent, names in children.items():
            folder = staged / parent
            _release_parents(folder)
            _release_entry(folder, folder=True)
            if {entry.name for entry in folder.iterdir()} != names:
                raise BatchError("COPY_MISMATCH")
    except (DataError, FileNotFoundError, NotADirectoryError) as err:
        raise BatchError("COPY_MISMATCH") from err


def destination(root, target):
    if not target.name or target.name == "..":
        raise BatchError("COPY_TARGET")
    _release_parents(target)
    target = target.parent.resolve(strict=True) / target.name
    if batch.present(target) or target.is_relative_to(root.resolve(strict=True)):
        raise BatchError("COPY_TARGET")
    return target


def copy_series(root, pin, target, expected):
    target = destination(root, target)
    folder = root / "evolution"
    series = folder / "batches" / require_id(pin)
    plans = batch.read_plans(series, pin)
    count, index, ready = batch.checkpoint(folder, series, plans)
    state = batch.progress(pin, count, 0, ready, index)
    # Copy exactly the selected prefix. Unlike resume, a stale receipt must
    # never silently select more reports than the caller requested.
    if state["progressSha256"] != require_id(expected):
        raise BatchError("PROGRESS_MISMATCH")

    # Six 24-month snapshots and at most 18 reports, under 55 MiB in total.
    files = collect(root, pin, plans, index, ready)
    size = sum(map(len, files.values()))
    batch.check_space(target.parent, size)
    with disk_errors(), tempfile.TemporaryDirectory(dir=target.parent, prefix=".copy-") as tmp:
        staged = Path(tmp) / "archive"
        for path, data in files.items():
            output = staged / path
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as stream:
                stream.write(data)
        # Reconstruct the markets and studies from the new root alone, with
        # no fallback to the source cache, latest pointers or unrelated work.
        result = batch.audit(staged, pin, expected)
        if (result["progressSha256"] != expected or result["indexSha256"] != state["indexSha256"]
                or batch.resume(root, pin) != state):
            raise BatchError("CHECKPOINT_CHANGED")
        recheck(root, staged, files)
        batch.check_space(target.parent, 0)
        try:
            publish_new(staged, target, "COPY_TARGET")
        except DataError as err:
            raise BatchError("COPY_TARGET") from err
    return dict(result, status="BATCH_COPIED", files=len(files), bytes=size)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("batch", help="Batch SHA-256 printed by plan")
    cli.add_argument("target", type=Path, help="New directory outside the source root")
    cli.add_argument("--expect", required=True, help="Exact progressSha256 for the requested copy")
    args = cli.parse_args(argv)
    try:
        result = copy_series(args.root, args.batch, args.target, args.expect)
    except BatchError as err:
        print("BATCH_FAILED", *err.args, file=sys.stderr)
        return 2
    except INPUT_ERRORS as err:
        code = "DISK_LIMIT" if isinstance(err, DataError) and str(err) == "DISK_LIMIT" else "INVALID_INPUT"
        print("BATCH_FAILED", code, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
