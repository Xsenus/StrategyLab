"""Daily derivatives research, with independent evidence and no broker interface."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys
import numpy as np
from dataset import _release_parents, bounded_bytes, publish, require_id
from director import stamp, valid_day
import director_ai as ai
from fleet import code_hash
from history import default_root
from language_lab import locked
from search_checkpoint import compact
import team_roles as roles
import team_study as study
from vision import sha

SCHEMA = "team-v1"
LIMIT = 8 * 1024 * 1024
SOURCES = (
    "team",
    "team_roles",
    "team_grid",
    "team_study",
    "team_tape",
    "team_engine",
    "team_ml",
    "director_ai",
    "language_model",
    "pm_stats",
    "intraday_market",
    "dataset",
    "vision",
    "search_checkpoint",
)


def versions():
    return {name: code_hash(name) for name in SOURCES}


def normalized(x):
    if isinstance(x, dict):
        return {k: normalized(v) for k, v in x.items()}
    if isinstance(x, list):
        return [normalized(v) for v in x]
    if isinstance(x, float):
        return round(x, 10) or 0.0
    return x


def read(folder, day):
    path = folder / "reports" / valid_day(day)
    body = bounded_bytes(path / "report.json", LIMIT, "TEAM_SIZE")
    digest = require_id(bounded_bytes(path / "sha256", 64, "TEAM_SIZE").decode("ascii"))
    if sha(body) != digest:
        raise ValueError("TEAM_HASH")
    result = json.loads(body)
    if result.get("schema") != SCHEMA or result.get("day") != day:
        raise ValueError("TEAM_HEADER")
    return result, digest


def chain(folder, day, *, writing):
    reports = folder / "reports"
    previous = pin = None
    if reports.exists():
        for other in sorted(
            p.name for p in reports.iterdir() if p.is_dir() and p.name[:1].isdigit()
        ):
            if other > day:
                if writing:
                    raise ValueError("TEAM_CLOCK")
                break
            if other == day and not writing:
                break
            item, key = read(folder, other)
            if item["previous"] != pin or item["previousDay"] != (
                previous["day"] if previous else None
            ):
                raise ValueError("TEAM_CHAIN")
            previous, pin = item, key
    return previous, pin


def build(root, day, pins, previous, pin, complete, workers, *, replay=None):
    council = roles.Council(
        previous, date.fromisoformat(day).toordinal(), complete, replay
    )
    plan = council.strategy()
    result = study.run(root, pins, plan, council, previous, workers)
    return normalized(
        dict(
            schema=SCHEMA,
            day=day,
            previous=pin,
            previousDay=previous["day"] if previous else None,
            code=versions(),
            numpy=np.__version__,
            snapshots=pins,
            plan=plan,
            agents=council.log,
            memory=council.remember(day, plan, result["counts"]),
            study=result,
            model=ai.lm.MODEL,
            modelSha=ai.lm.GGUF_SHA,
            runtimeSha=ai.lm.ZIP_SHA,
        )
    )


def run(root, workers, enabled=True):
    folder = root / "team"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        day = stamp()
        prev, pin = chain(folder, day, writing=True)
        if prev and prev["day"] == day:
            return prev, pin
        code = versions()
        # Every day uses the original, closed development calendar.
        pins = prev["snapshots"] if prev else study.snapshots(root)
        with ai.advisor(root / "language-assets", enabled) as complete:
            result = build(root, day, pins, prev, pin, complete, workers)
        body = compact(result)
        if len(body) > LIMIT or result["code"] != code or stamp() != day:
            raise ValueError("TEAM_BOUNDARY")
        digest = sha(body)
        publish(
            folder / "reports" / day, {"report.json": body, "sha256": digest.encode()}
        )
        return result, digest


def verify(root, day, workers):
    folder = root / "team"
    previous, pin = chain(folder, valid_day(day), writing=False)
    report, digest = read(folder, day)
    if report["code"] != versions():
        raise ValueError("TEAM_VERSION")
    rebuilt = build(
        root,
        day,
        report["snapshots"],
        previous,
        pin,
        None,
        workers,
        replay=report["agents"],
    )
    if sha(compact(rebuilt)) != digest:
        raise ValueError("TEAM_REPLAY")
    return digest


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=3)
    modes = parser.add_subparsers(dest="command", required=True)
    modes.add_parser("run").add_argument("--no-model", action="store_true")
    modes.add_parser("verify").add_argument("day")
    args = parser.parse_args()
    try:
        root = args.root or default_root()
        if args.command == "verify":
            print("TEAM_VERIFIED", verify(root, args.day, args.workers))
        else:
            r, digest = run(root, args.workers, not args.no_model)
            print("TEAM_COMPLETED", digest, r["day"], r["memory"]["trials"])
        return 0
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
        ArithmeticError,
        IndexError,
        ImportError,
    ) as exc:
        print("TEAM_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
