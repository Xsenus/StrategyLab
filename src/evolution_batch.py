"""Run a bounded number of studies from a pinned, entirely offline matrix."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from dataset import bounded_bytes, publish, require_id
import evolution as lab
from search_checkpoint import compact
import search_storage as storage
from verify_evolution_matrix import CELLS, INDEX_LIMIT, INPUT_ERRORS, unique_object
from vision import DataError, sha


class BatchError(ValueError):
    """Fixed reason codes and validated cell labels only."""


def configure(snapshots, seed, population, generations):
    if not isinstance(snapshots, dict) or set(snapshots) != set(lab.SYMBOLS):
        raise BatchError("SNAPSHOTS")
    plans = [
        lab.plan(symbol, frame, snapshots[symbol], seed, population, generations)
        for symbol, frame in CELLS
    ]
    body = compact(dict(
        schema="evolution-batch-v1", snapshots=snapshots, seed=seed,
        population=population, generations=generations,
        plans=[sha(compact(plan)) for plan in plans],
    ))
    return body, plans


def prepare(root, source, seed, population, generations):
    raw = bounded_bytes(source, 4096, "SNAPSHOTS_SIZE")
    snapshots = json.loads(raw, object_pairs_hook=unique_object)
    body, plans = configure(snapshots, seed, population, generations)
    pin = sha(body)
    folder = root / "evolution"
    # Check all six immutable local releases before committing any work.
    for symbol in lab.SYMBOLS:
        try:
            lab.load(root, symbol, snapshots[symbol], "1d")
        except INPUT_ERRORS as err:
            raise BatchError("MARKET_INVALID", symbol) from err
    with lab.locked(folder):
        store(folder, folder / "batches" / pin / "input", {"batch.json": body})
    return dict(status="BATCH_PLANNED", batchSha256=pin, studies=len(plans),
                evaluationsPerArm=len(plans) * 4 * (1 + (population - 1) * generations))


def read_plans(batch, pin):
    raw = bounded_bytes(batch / "input" / "batch.json", 4096, "BATCH_SIZE")
    if sha(raw) != pin:
        raise BatchError("BATCH_DIGEST")
    saved = json.loads(raw)
    body, plans = configure(
        saved["snapshots"], saved["seed"], saved["population"], saved["generations"]
    )
    if body != raw:
        raise BatchError("PLAN_VERSION")
    return plans


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def checkpoint(folder, batch, plans):
    rows = []
    for i, plan in enumerate(plans):
        slot = batch / "parts" / f"{i + 1:02}"
        if not present(slot):
            continue
        if len(rows) != i:
            raise BatchError("GAP", *CELLS[len(rows)])
        try:
            digest = require_id(bounded_bytes(slot / "digest", 64, "DIGEST_SIZE").decode("ascii"))
            path = folder / "studies" / digest / "report.json"
            raw = bounded_bytes(path, lab.LIMIT, "REPORT_SIZE")
            expected = compact(plan)
            path = folder / "plans" / sha(expected) / "plan.json"
            if sha(raw) != digest or bounded_bytes(path, 4096, "PLAN_SIZE") != expected:
                raise ValueError("DAMAGED_STUDY")
            report = json.loads(raw)
            if compact(report["plan"]) != expected or not isinstance(report["summary"], dict):
                raise ValueError("DIFFERENT_PLAN")
            rows.append(compact(dict(symbol=plan["symbol"], frame=plan["frame"],
                                     digest=digest, summary=report["summary"])) + b"\n")
        except INPUT_ERRORS as err:
            raise BatchError("CHECKPOINT_INVALID", *CELLS[i]) from err

    complete = batch / "complete"
    index = b"".join(rows)
    if len(index) > INDEX_LIMIT:
        raise BatchError("INDEX_SIZE")
    ready = present(complete)
    if ready:
        saved = bounded_bytes(complete / "matrix.jsonl", INDEX_LIMIT, "INDEX_SIZE")
        if len(rows) != len(plans) or saved != index:
            raise BatchError("INDEX_CONFLICT")
    return len(rows), index, ready


def check_space(folder, size):
    try:
        reserve = storage.limit("STRATEGYLAB_RESERVE_MIB", 256)
    except DataError as err:
        raise BatchError("DISK_CONFIG") from err
    if shutil.disk_usage(folder).free < reserve + size:
        raise BatchError("DISK_LIMIT")


def store(folder, directory, files):
    # Existing immutable packages still have to match, even on a full disk.
    if not present(directory):
        check_space(folder, sum(map(len, files.values())))
    try:
        with storage.disk_errors():
            publish(directory, files)
    except DataError as err:
        if str(err) == "DISK_LIMIT":
            raise BatchError("DISK_LIMIT") from err
        raise


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise BatchError("TIME_LIMIT")
    return seconds


def timed_evaluation(root, raw, deadline):
    # Only the parent has the writer lock and commits files. A timeout may
    # interrupt a calculation but never a report or checkpoint publication.
    worker = Path(__file__).with_name("evolution_batch_worker.py")
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(worker), str(root)],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=remaining(deadline),
        )
    except subprocess.TimeoutExpired as err:
        raise BatchError("TIME_LIMIT") from err
    remaining(deadline)
    if result.returncode or len(result.stdout) > lab.LIMIT:
        raise ValueError("WORKER_FAILED")
    return json.loads(result.stdout)


def calculate(root, batch, i, plan, deadline):
    # Publish in dependency order. A crash before the digest is committed
    # can repeat this one study. Identical immutable artifacts are reused.
    folder = root / "evolution"
    raw = compact(plan)
    if deadline is not None:
        remaining(deadline)
    path = folder / "plans" / sha(raw)
    # Allow for one maximum report and its marker before doing any work.
    check_space(folder, lab.LIMIT + 64 + (0 if present(path) else len(raw)))
    store(folder, path, {"plan.json": raw})
    result = lab.evaluate(root, plan) if deadline is None else timed_evaluation(root, raw, deadline)
    if compact(result["plan"]) != raw or not isinstance(result["summary"], dict):
        raise ValueError("UNEXPECTED_RESULT")
    data = compact(result)
    if len(data) > lab.LIMIT:
        raise ValueError("REPORT_SIZE")
    digest = sha(data)
    store(folder, folder / "studies" / digest, {"report.json": data})
    store(folder, batch / "parts" / f"{i + 1:02}", {"digest": digest.encode("ascii")})


def progress(pin, completed, computed, ready, index):
    return dict(
        status="BATCH_COMPLETE" if ready else "BATCH_PENDING",
        batchSha256=pin, completed=completed, computed=computed, remaining=len(CELLS) - completed,
        indexSha256=sha(index) if ready else None,
    )


def resume(root, pin, limit=None, *, seconds=None):
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 900):
        raise BatchError("TIME_CONFIG")
    deadline = None if seconds is None else time.monotonic() + seconds
    folder = root / "evolution"
    batch = folder / "batches" / require_id(pin)
    plans = read_plans(batch, pin)
    if limit is None:
        count, index, ready = checkpoint(folder, batch, plans)
        return progress(pin, count, 0, ready, index)
    if type(limit) is not int or not 1 <= limit <= len(plans):
        raise BatchError("LIMIT")
    with lab.locked(folder):
        start, prefix, _ = checkpoint(folder, batch, plans)
        end = min(start + limit, len(plans))
        for i in range(start, end):
            try:
                calculate(root, batch, i, plans[i], deadline)
            except BatchError as err:
                raise BatchError(*err.args, *CELLS[i]) from err
            except INPUT_ERRORS as err:
                raise BatchError("STUDY_FAILED", *CELLS[i]) from err
        count, index, _ = checkpoint(folder, batch, plans)
        if count != end or not index.startswith(prefix):
            raise BatchError("CHECKPOINT_CHANGED")
        if count == len(plans):
            store(folder, batch / "complete", {"matrix.jsonl": index})
        return progress(pin, count, end - start, count == len(plans), index)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    commands = cli.add_subparsers(dest="action", required=True)
    plan = commands.add_parser("plan", allow_abbrev=False)
    plan.add_argument("snapshots", type=Path, help="Local JSON map of six symbols to snapshot IDs")
    plan.add_argument("--seed", type=int, default=lab.DEFAULT_SEED)
    plan.add_argument("--population", type=int, default=8)
    plan.add_argument("--generations", type=int, default=3)
    for name in ("run", "status"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("batch", help="Batch SHA-256 printed by plan")
        if name == "run":
            command.add_argument("--limit", type=int, default=1)
            command.add_argument("--seconds", type=int, help="Shared calculation budget, 1 to 900 seconds")
    args = cli.parse_args(argv)
    try:
        if args.action == "plan":
            result = prepare(args.root, args.snapshots, args.seed, args.population, args.generations)
        elif args.action == "run":
            result = resume(args.root, args.batch, args.limit, seconds=args.seconds)
        else:
            result = resume(args.root, args.batch)
    except BatchError as err:
        print("BATCH_FAILED", *err.args, file=sys.stderr)
        return 2
    except (BlockingIOError, PermissionError):
        print("BATCH_FAILED BUSY_OR_DENIED", file=sys.stderr)
        return 2
    except INPUT_ERRORS:
        print("BATCH_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
