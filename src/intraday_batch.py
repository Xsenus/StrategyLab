"""Prepare and resume the six intraday studies from one offline daily snapshot."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from dataset import _release_parents, bounded_bytes, publish, require_id
import intraday as lab
import intraday_market as market
from search_checkpoint import compact
from search_storage import disk_errors, limit as disk_limit
from verify_evolution_matrix import INPUT_ERRORS, MatrixError, unique_object
from verify_intraday_matrix import check_markets, read_plan
from vision import DataError, sha


FRAMES = tuple(lab.FRAMES)


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def check_space(folder, size):
    reserve = disk_limit("STRATEGYLAB_RESERVE_MIB", 256)
    if shutil.disk_usage(folder).free < reserve + size:
        raise MatrixError("DISK_LIMIT")


def store(folder, path, files):
    if not present(path):
        check_space(folder, sum(map(len, files.values())))
    publish(path, files)


def writer(folder, symbol):
    lock = folder / "locks" / symbol.split("/")[0]
    _release_parents(lock / "writer.lock", create=True)
    return lab.locked(lock)


def configure(symbol, through, daily, short, seed, population, generations, islands):
    plans = {
        frame: lab.plan(symbol, frame, through, daily if frame == "1d" else short,
                        seed, population, generations, islands)
        for frame in FRAMES
    }
    raw = compact(dict(
        schema="intraday-batch-v1", symbol=symbol, through=through, daily=daily, short=short,
        seed=seed, population=population, generations=generations, islands=islands,
        plans=[sha(compact(plan)) for plan in plans.values()],
    ))
    return raw, plans


def snapshots(source, daily, seed, population, generations, islands):
    """Derive both immutable market inputs from the same verified daily bytes."""
    manifest = bounded_bytes(source / "manifest.json", 32 * 1024, "MANIFEST_SIZE")
    if sha(manifest) != daily:
        raise MatrixError("MANIFEST_DIGEST", "1d")
    meta = json.loads(manifest, object_pairs_hook=unique_object)
    symbol, through = meta["symbol"], meta["end"]
    params = seed, population, generations, islands
    full = lab.plan(symbol, "1d", through, daily, *params)
    if full["start"] != meta["start"]:
        raise MatrixError("MARKET_SCOPE", "1d")
    start = lab.plan(symbol, "5m", through, daily, *params)["start"]
    # Rebuild both manifests with the original market reader. In particular,
    # use the same validated ZIP bytes and proofs even if the cache changes.
    try:
        files, _ = market._collect(symbol, full["start"], through,
                                   lambda _, name: market._read(source, name))
        if files["manifest.json"] != manifest:
            raise ValueError("DAILY_MANIFEST")
        subset, _ = market._collect(symbol, start, through,
                                    lambda _, name: (files[name], files[name + ".CHECKSUM"]))
    except INPUT_ERRORS as err:
        raise MatrixError("SOURCE_INVALID") from err
    return symbol, through, files, subset


def prepare(root, daily, seed, population, generations, islands):
    folder = root / "intraday"
    source = folder / "markets" / require_id(daily)
    params = seed, population, generations, islands
    symbol, through, _, subset = snapshots(source, daily, *params)
    short = sha(subset["manifest.json"])
    body, plans = configure(symbol, through, daily, short, *params)
    pin = sha(body)
    batch = folder / "batches" / pin
    market_path = folder / "markets" / short
    needed = 0 if present(market_path) else sum(map(len, subset.values()))
    if not present(batch / "input"):
        needed += len(body)
    if needed:
        check_space(folder, needed)
    with writer(folder, symbol):
        store(folder, market_path, subset)
        store(folder, batch / "input", {"batch.json": body})
    return dict(status="INTRADAY_BATCH_PLANNED", batchSha256=pin, dailySnapshot=daily,
                shortSnapshot=short, symbol=symbol, through=through, studies=len(plans),
                evaluationsPerArm=len(plans) * lab.FOLDS * islands * (1 + generations * (population - 1)))


def read_plans(batch, pin):
    raw = bounded_bytes(batch / "input" / "batch.json", 4096, "BATCH_SIZE")
    return decode_plans(raw, pin)


def decode_plans(raw, pin):
    if sha(raw) != pin:
        raise MatrixError("BATCH_DIGEST")
    spec = json.loads(raw, object_pairs_hook=unique_object)
    body, plans = configure(*(spec[k] for k in (
        "symbol", "through", "daily", "short", "seed", "population", "generations", "islands"
    )))
    if body != raw:
        raise MatrixError("PLAN_VERSION")
    return plans


def step(batch, n):
    return batch / "steps" / f"{n:02}"


def mark(pin, rows):
    return sha(compact(dict(batch=pin, reports=rows)))


def checkpoint(folder, batch, pin, plans, expected=None):
    rows = {}
    marks = [mark(pin, rows)]
    for i, frame in enumerate(FRAMES, 1):
        path = step(batch, i)
        if not present(path):
            continue
        if i != len(rows) + 1:
            raise MatrixError("GAP", FRAMES[len(rows)])
        try:
            raw = bounded_bytes(path / "index.json", 4096, "INDEX_SIZE")
            digest = require_id(json.loads(raw)[frame])
            rows[frame] = digest
            if compact(rows) != raw or read_plan(folder, frame, digest) != plans[frame]:
                raise ValueError("CONFLICT")
        except INPUT_ERRORS as err:
            raise MatrixError("CHECKPOINT_INVALID", frame) from err
        marks.append(mark(pin, rows))
    if expected is not None and require_id(expected) not in marks:
        raise MatrixError("PROGRESS_MISMATCH")
    return rows


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise MatrixError("TIME_LIMIT")
    return seconds


def evaluate(root, plan, deadline):
    if deadline is None:
        return lab.evaluate(root, plan)
    worker = Path(__file__).with_name("intraday_batch_worker.py")
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(worker), str(root)],
            input=compact(plan), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=remaining(deadline),
        )
    except subprocess.TimeoutExpired as err:
        raise MatrixError("TIME_LIMIT") from err
    remaining(deadline)
    if result.returncode or len(result.stdout) > lab.LIMIT:
        raise ValueError("WORKER_FAILED")
    return json.loads(result.stdout)


def calculate(root, batch, rows, frame, plan, deadline):
    folder = root / "intraday"
    raw = compact(plan)
    path = folder / "plans" / sha(raw)
    if deadline is not None:
        remaining(deadline)
    check_space(folder, lab.LIMIT + 4096 + (0 if present(path) else len(raw)))
    store(folder, path, {"plan.json": raw})
    result = evaluate(root, plan, deadline)
    if compact(result["plan"]) != raw or not isinstance(result["summary"], dict):
        raise ValueError("UNEXPECTED_RESULT")
    data = compact(result)
    if len(data) > lab.LIMIT:
        raise ValueError("REPORT_SIZE")
    digest = sha(data)
    store(folder, folder / "studies" / digest, {"report.json": data})
    # One atomic commit point per frame. The sixth step is itself the final
    # index for verify_intraday_matrix, with no second publication to repair.
    updated = {**rows, frame: digest}
    store(folder, step(batch, len(updated)), {"index.json": compact(updated)})
    return updated


def checked_calculation(root, batch, rows, frame, plan, deadline):
    try:
        with disk_errors():
            return calculate(root, batch, rows, frame, plan, deadline)
    except MatrixError as err:
        raise MatrixError(*err.args, frame) from err
    except DataError:
        raise
    except INPUT_ERRORS as err:
        raise MatrixError("STUDY_FAILED", frame) from err


def progress(pin, rows, computed):
    count = len(rows)
    done = count == len(FRAMES)
    return dict(
        status="INTRADAY_BATCH_COMPLETE" if done else "INTRADAY_BATCH_PENDING",
        batchSha256=pin, completed=count, computed=computed, remaining=len(FRAMES) - count,
        nextFrame=None if done else FRAMES[count], progressSha256=mark(pin, rows),
        indexSha256=sha(compact(rows)) if done else None, accepted=False,
    )


def resume(root, pin, limit=None, *, seconds=None, expected=None):
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 900):
        raise MatrixError("TIME_CONFIG")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= len(FRAMES)):
        raise MatrixError("LIMIT")
    deadline = None if seconds is None else time.monotonic() + seconds
    folder = root / "intraday"
    batch = folder / "batches" / require_id(pin)
    plans = read_plans(batch, pin)
    if limit is None:
        return progress(pin, checkpoint(folder, batch, pin, plans, expected), 0)
    with writer(folder, plans["1d"]["symbol"]):
        rows = checkpoint(folder, batch, pin, plans, expected)
        start = len(rows)
        if start < len(FRAMES):
            check_markets(folder, plans)
        for frame in FRAMES[start:start + limit]:
            rows = checked_calculation(root, batch, rows, frame, plans[frame], deadline)
        if checkpoint(folder, batch, pin, plans) != rows:
            raise MatrixError("CHECKPOINT_CHANGED")
        return progress(pin, rows, len(rows) - start)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    commands = cli.add_subparsers(dest="action", required=True)
    plan = commands.add_parser("plan", allow_abbrev=False)
    plan.add_argument("daily", help="SHA-256 of an existing 11-month daily study snapshot")
    plan.add_argument("--seed", type=int, default=lab.DEFAULT_SEED)
    plan.add_argument("--population", type=int, default=5)
    plan.add_argument("--generations", type=int, default=3)
    plan.add_argument("--islands", type=int, default=2)
    for name in ("run", "status"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("batch")
        command.add_argument("--expect", help="Progress SHA-256 from a separate log")
        if name == "run":
            command.add_argument("--limit", type=int, default=1)
            command.add_argument("--seconds", type=int, help="Shared calculation budget, 1 to 900 seconds")
    args = cli.parse_args(argv)
    try:
        with disk_errors():
            if args.action == "plan":
                result = prepare(args.root, args.daily, args.seed, args.population, args.generations, args.islands)
            elif args.action == "run":
                result = resume(args.root, args.batch, args.limit, seconds=args.seconds, expected=args.expect)
            else:
                result = resume(args.root, args.batch, expected=args.expect)
    except MatrixError as err:
        print("INTRADAY_BATCH_FAILED", *err.args, file=sys.stderr)
        return 2
    except (BlockingIOError, PermissionError):
        print("INTRADAY_BATCH_FAILED BUSY_OR_DENIED", file=sys.stderr)
        return 2
    except INPUT_ERRORS as err:
        code = str(err) if isinstance(err, DataError) and str(err) in ("DISK_LIMIT", "DISK_CONFIG") else "INVALID_INPUT"
        print("INTRADAY_BATCH_FAILED", code, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
