"""Append one allocation decision per UTC day. No access to a trading API."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from dataset import _release_parents, bounded_bytes, publish, require_id
import director_ai as ai
from director import stamp, valid_day
from fleet import code_hash
from history import default_root
from language_lab import locked
import pm_book as book
import pm_market as market
import pm_research as research
from search_checkpoint import compact
from vision import sha

SCHEMA = "allocator-v1"
SOURCES = (
    "allocator",
    "pm_market",
    "pm_book",
    "pm_research",
    "pm_stats",
    "pm_gp",
    "director_ai",
    "language_model",
    "fleet_quotes",
    "search_checkpoint",
    "dataset",
    "vision",
)
LIMIT = 8 * 1024 * 1024


def code():
    return {name: code_hash(name) for name in SOURCES}


def canonical(value):
    """Stabilize JSON against insignificant floating-point differences across runtimes."""
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [canonical(v) for v in value]
    if isinstance(value, float):
        return round(value, 9) or 0.0
    return value


def fetch(folder, name, day):
    path = folder / name / valid_day(day)
    raw = bounded_bytes(path / "report.json", LIMIT, "PM_SIZE")
    digest = require_id(bounded_bytes(path / "sha256", 64, "PM_DIGEST").decode("ascii"))
    if sha(raw) != digest:
        raise ValueError("PM_DIGEST")
    record = json.loads(raw)
    if record["schema"] != SCHEMA or record["day"] != day:
        raise ValueError("PM_HEADER")
    return record, digest


def save(path, report):
    body = compact(report)
    if len(body) > LIMIT:
        raise ValueError("PM_SIZE")
    digest = sha(body)
    publish(path, {"report.json": body, "sha256": digest.encode()})
    return digest


def days(folder):
    reports = folder / "reports"
    return (
        sorted(
            valid_day(p.name)
            for p in reports.iterdir()
            if p.name[:1].isdigit() and p.is_dir()
        )
        if reports.exists()
        else []
    )


def replay(item):
    if item["mode"] == "fallback":
        return None
    reply = json.dumps(item["raw"]) if "raw" in item else item["choice"]
    return lambda *_: reply


def header(day, snapshot, previous, digest):
    return dict(
        schema=SCHEMA,
        day=day,
        snapshot=snapshot,
        previous=digest,
        previousDay=previous["day"] if previous else None,
        code=code(),
    )


def frozen(folder, context, previous, complete):
    day = context["day"]
    path = folder / "plans" / day
    seed = date.fromisoformat(day).toordinal()
    if not path.exists():
        save(path, dict(**context, plan=research.plan(previous, seed, complete)))
    stored, digest = fetch(folder, "plans", day)
    plan = research.plan(previous, seed, replay(stored["plan"]))
    if sha(compact(dict(**context, plan=plan))) != digest:
        raise ValueError("PM_PLAN")
    return plan


def build(context, data, previous, plan, complete):
    day = context["day"]
    tape = book.Tape(data, day)
    if previous:
        length = previous["bars"]
        if (
            length >= len(tape.dates)
            or sha(compact({a: v[:length] for a, v in data.items()}))
            != previous["series"]
        ):
            raise ValueError("PM_HISTORY_CHANGED")
    accounts = {
        k: book.accrue(tape, previous[k] if previous else None)
        for k in ("paper", "shadow")
    }
    rows = research.search(tape, previous, plan)
    memory = research.remember(previous, day, rows)
    summary, paths, targets = research.validate(tape, rows, plan["seed"])
    regime = tape.regime()
    manager = research.decide(
        complete, regime, summary, rows, accounts["paper"], plan["seed"]
    )
    for label in accounts:
        observe = label == "shadow"
        policy = "cautious" if observe else manager["policy"]
        accounts[label] = book.allocate(
            tape,
            rows,
            paths,
            targets,
            regime,
            policy,
            accounts[label],
            shadow=observe,
            style=manager["style"],
        )
    roster = [
        dict(
            asset=tape.names[i],
            volume=float(tape.turn[-1, i]),
            price=float(tape.close[-1, i]),
            changePct=float((tape.close[-1, i] / tape.close[-31, i] - 1) * 100),
            liquid=bool(tape.liquid[-1, i]),
        )
        for i in tape.order
    ]
    return canonical(
        dict(
            **context,
            series=sha(compact(data)),
            bars=len(tape.dates),
            assets=tape.names,
            roster=roster,
            summary=summary,
            rows=rows,
            plan=plan,
            manager=manager,
            regime=regime,
            memory=memory,
            model=ai.lm.MODEL,
            modelSha=ai.lm.GGUF_SHA,
            runtime=ai.lm.ENGINE,
            runtimeSha=ai.lm.ZIP_SHA,
            **accounts,
        )
    )


def chain(folder, history):
    previous = pin = None
    for other in history:
        item, key = fetch(folder, "reports", other)
        if item["previous"] != pin or item["previousDay"] != (
            previous["day"] if previous else None
        ):
            raise ValueError("PM_CHAIN")
        previous, pin = item, key
    return previous, pin


def run(root, enabled=True):
    folder = root / "allocator"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        day = stamp()
        history = days(folder)
        previous, digest = chain(folder, history)
        if history:
            last = history[-1]
            if last > day:
                raise ValueError("PM_CLOCK")
            if previous["code"] != code():
                raise ValueError("PM_VERSION")
            if last == day:
                return previous, digest
        snapshot = market.sync(root, day, previous["assets"] if previous else None)
        data = market.load(root, snapshot)
        context = header(day, snapshot, previous, digest)
        with ai.advisor(root / "language-assets", enabled) as complete:
            plan = frozen(folder, context, previous, complete)
            result = build(context, data, previous, plan, complete)
        if stamp() != day or code() != context["code"]:
            raise ValueError("PM_BOUNDARY")
        return result, save(folder / "reports" / day, result)


def verify(root, day):
    folder = root / "allocator"
    valid_day(day)
    prev, pin = chain(folder, [d for d in days(folder) if d < day])
    report, digest = fetch(folder, "reports", day)
    context = header(day, report["snapshot"], prev, pin)
    if not (folder / "plans" / day).exists():
        raise ValueError("PM_PLAN")
    plan = frozen(folder, context, prev, None)
    data = market.load(root, report["snapshot"])
    rebuilt = build(context, data, prev, plan, replay(report["manager"]))
    if sha(compact(rebuilt)) != digest:
        raise ValueError("PM_REPLAY")
    return digest


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    cmd = cli.add_subparsers(dest="command", required=True)
    cmd.add_parser("run").add_argument("--no-model", action="store_true")
    cmd.add_parser("verify").add_argument("day")
    args = cli.parse_args()
    try:
        root = args.root or default_root()
        if args.command == "verify":
            print("ALLOCATOR_VERIFIED", verify(root, args.day))
        else:
            report, digest = run(root, not args.no_model)
            print(
                "ALLOCATOR_COMPLETED",
                digest,
                report["plan"]["mode"],
                report["manager"]["mode"],
            )
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
        KeyError,
        ArithmeticError,
        IndexError,
    ) as exc:
        print("ALLOCATOR_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
