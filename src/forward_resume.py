"""Freeze the standard Forward plan offline, one complete contract at a time."""

import argparse
import json
import os
import re
from pathlib import Path
import sys
from time import monotonic

from dataset import (
    _check_release, _release_entry, _release_parents, bounded_bytes, require_id,
)
import forward
import forward_feed as feed
import forward_rules as rules
from history import default_root
from search_checkpoint import compact
import search_storage as storage
from vision import sha


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("FORWARD_PINS")
    return dict(items)


def _inputs(root, path):
    raw = bounded_bytes(path, 16384, "FORWARD_PINS")
    pins = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if type(pins) is not dict or set(pins) != set(feed.ASSETS) or len(pins) != 50:
        raise ValueError("FORWARD_UNIVERSE")
    # feed.load reconstructs every day named by the manifest. Reject an extended
    # snapshot before opening any archive, including for the last contract.
    for asset, pin in pins.items():
        directory = root / "forward" / "market" / "snapshots" / require_id(pin)
        raw = bounded_bytes(directory / "manifest.json", 2**20, "FORWARD_SIZE")
        if sha(raw) != pin:
            raise ValueError("FORWARD_MANIFEST")
        meta = json.loads(raw, object_pairs_hook=_unique)
        if (
            type(meta) is not dict
            or meta.get("asset") != asset
            or meta.get("schema") != feed.SCHEMA
            or meta.get("first") != rules.START.isoformat()
            or meta.get("until") != rules.CUT.isoformat()
        ):
            raise ValueError("FORWARD_TRAINING_ONLY")
    return pins


def _header(pins):
    return dict(
        schema="forward-training-v1",
        assets=list(feed.ASSETS),
        pins=pins,
        config=rules.CONFIG,
        versions=rules.versions(),
        python=sys.version,
        driver=forward.code_hash("forward_resume"),
    )


def _read(folder):
    _check_release(folder, {"report.json", "sha256"})
    result, pin = forward.read(folder)
    if type(result) is not dict or sha(compact(result)) != pin:
        raise ValueError("FORWARD_CHECKPOINT")
    return result, pin


def _valid_row(row):
    """Reject incomplete or mismatched winners even in a re-packaged checkpoint."""
    if type(row) is not dict or row.keys() != {
        "seed", "prefix", "training", "key", "trials",
        "winner", "history", "train", "folds", "fitted",
    }:
        return False
    gene, history, train = row["winner"], row["history"], row["train"]
    if type(gene) is not dict or gene.keys() != rules.evolution.SPACE.keys():
        return False
    for name, options in rules.evolution.SPACE.items():
        if name == "probability" and gene["model"] == "off":
            options = (0.0,)
        if type(gene[name]) is not type(options[0]) or gene[name] not in options:
            return False
    return (
        type(train) is dict
        and train.keys() == {
            "score", "trades", "wins", "netPct", "stressPct",
            "drawdownPct", "stressDrawdownPct", "periodsPct",
        }
        and type(history) is list
        and len(history) == rules.CONFIG["generations"]
        and all(
            type(item) is dict and item.get("generation") == i
            and item.get("trials") == i * rules.CONFIG["population"]
            for i, item in enumerate(history, 1)
        )
        and all(
            history[-1].get(k) == train[k]
            for k in ("score", "trades", "netPct", "stressPct", "drawdownPct")
        )
        and history[-1].get("model") == gene["model"]
        and history[-1].get("side") == gene["side"]
    )


def _restore(folder, header, after):
    names = {p.name for p in folder.iterdir() if not p.name.startswith(".pending-")}
    rows = {}
    tip = None
    ancestry = set()
    if names:
        if "inputs" not in names:
            raise ValueError("FORWARD_CHECKPOINT")
        _, tip = _read(folder / "inputs")
        if tip != sha(compact(header)):
            raise ValueError("FORWARD_INPUTS_CHANGED")
        ancestry.add(tip)
        names.remove("inputs")
        for index, asset in enumerate(feed.ASSETS):
            if asset not in names:
                break
            data, digest = _read(folder / asset)
            row = data.get("row")
            if (
                data.get("previous") != tip
                or data.get("asset") != asset
                or not _valid_row(row)
                or row.get("training") != header["pins"][asset]
                or row.get("seed") != rules.CONFIG["seed"] + index
                or row.get("key") != sha(compact([asset, row.get("winner")]))
                or row.get("trials") != _batch()
            ):
                raise ValueError("FORWARD_CHECKPOINT")
            rows[asset] = row
            names.remove(asset)
            tip = digest
            ancestry.add(tip)
        if names:
            raise ValueError("FORWARD_CHECKPOINT")
    if after is not None and require_id(after) not in ancestry:
        raise ValueError("FORWARD_CHECKPOINT_LOST")
    return rows, tip


def _batch():
    return rules.CONFIG["population"] * rules.CONFIG["generations"]


def _fit_one(bars, index, asset, pin, prefix):
    # Keep the pinned rules.fit implementation unchanged. The parity test covers
    # the serialized plan, including every generation, seed and winner key.
    seed = rules.CONFIG["seed"] + index
    run = rules.evolution.evolve(
        bars, rules.simulate, rules.predict, seed,
        population=rules.CONFIG["population"],
        generations=rules.CONFIG["generations"],
    )
    if run["trials"] != _batch():
        raise ValueError("FORWARD_TRIALS")
    return dict(
        **run, seed=seed, training=pin, prefix=prefix,
        key=sha(compact([asset, run["winner"]])),
    )


def resume(root, pins_file, *, max_trials=14400, seconds=900, after=None):
    """Bound new trials per call. Time is checked between indivisible contracts."""
    if any(type(n) is not int or n <= 0 for n in (max_trials, seconds)):
        raise ValueError("FORWARD_BUDGET")
    deadline = monotonic() + seconds
    folder = root / "forward"
    training = folder / "training"
    plan_dir = folder / "plan"
    lock = folder / "writer.lock"
    _release_parents(lock, create=True)
    if os.path.lexists(lock):
        _release_entry(lock)
    with storage.disk_errors(), forward.locked(folder):
        pins = _inputs(root, pins_file)
        header = _header(pins)
        initial = sha(compact(header))
        _release_parents(training / "inputs", create=True)
        rows, tip = _restore(training, header, after)
        new = 0

        def result(reason=None, plan=None):
            return dict(
                status="FORWARD_FROZEN" if plan else "FORWARD_PAUSED",
                reason=reason, plan=plan, checkpoint=tip,
                completed=len(rows), total=len(feed.ASSETS),
                newTrials=new, completedTrials=len(rows) * _batch(),
            )

        if os.path.lexists(plan_dir):
            plan, key = _read(plan_dir)
            rules.validate(plan)
            for asset, row in plan["rows"].items():
                if not _valid_row(row) or row["training"] != pins[asset] or (
                    asset in rows and compact(rows[asset]) != compact(row)
                ):
                    raise ValueError("FORWARD_PLAN_CONFLICT")
            rows = plan["rows"]
            return result(plan=key)
        if os.path.lexists(folder / "reports"):
            _release_entry(folder / "reports", folder=True)
            if any((folder / "reports").iterdir()):
                raise ValueError("FORWARD_PLAN_MISSING")

        budget = storage.limit("STRATEGYLAB_FORWARD_MIB", 8)
        reserve = storage.limit("STRATEGYLAB_RESERVE_MIB", 256)

        def room(value=None):
            # Enforce a logical byte quota for checkpoints and the final plan.
            # Keep a margin before starting the next irreversible batch of work.
            size = 16384 if value is None else len(compact(value)) + 64
            return storage.capacity(training, budget, reserve) >= size

        if tip is None:
            if not room(header):
                return result("DISK_LIMIT")
            _, tip = forward.write(training / "inputs", header)

        for index, asset in enumerate(feed.ASSETS):
            if monotonic() >= deadline:
                return result("TIME_LIMIT")
            if asset not in rows:
                if new + _batch() > max_trials:
                    return result("TRIAL_LIMIT")
                if not room():
                    return result("DISK_LIMIT")
            bars = feed.load(root, asset, pins[asset])
            rules.check_bars(bars, rules.CUT)
            prefix = rules.fingerprint(bars, rules.CUT)
            if asset in rows:
                if rows[asset]["prefix"] != prefix:
                    raise ValueError("FORWARD_TRAINING_CHANGED")
                continue
            if monotonic() >= deadline:
                return result("TIME_LIMIT")
            if not room():
                return result("DISK_LIMIT")
            row = _fit_one(bars, index, asset, pins[asset], prefix)
            new += _batch()
            if sha(compact(_header(pins))) != initial:
                raise ValueError("FORWARD_CHANGED")
            checkpoint = dict(previous=tip, asset=asset, row=row)
            if not room(checkpoint):
                return result("DISK_LIMIT")
            _, tip = forward.write(training / asset, checkpoint)
            rows[asset] = row

        if monotonic() >= deadline:
            return result("TIME_LIMIT")
        plan = dict(
            schema="forward-plan-v1", config=rules.CONFIG,
            rows=rows, versions=header["versions"],
        )
        rules.validate(plan)
        if not room(plan):
            return result("DISK_LIMIT")
        _, key = forward.write(plan_dir, plan)
        return result(plan=key)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--pins", type=Path, required=True, help="forward_feed.py JSON")
    parser.add_argument("--after", help="previously recorded checkpoint SHA-256")
    parser.add_argument("--max-trials", type=int, default=14400)
    parser.add_argument("--seconds", type=int, default=900)
    args = parser.parse_args(argv)
    try:
        record = resume(
            args.root or default_root(), args.pins,
            max_trials=args.max_trials, seconds=args.seconds, after=args.after,
        )
    except (ArithmeticError, OSError, RuntimeError, ImportError, ValueError,
            LookupError, TypeError) as exc:
        code = str(exc) if re.fullmatch("[A-Z][A-Z0-9_]{1,64}", str(exc)) else type(exc).__name__
        print("FORWARD_FAILED", code, file=sys.stderr)
        return 3
    print(json.dumps(record, sort_keys=True))
    return 0 if record["plan"] else 4


if __name__ == "__main__":
    sys.exit(main())
