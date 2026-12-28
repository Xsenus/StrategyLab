"""L32: read-only paired comparison of a sealed proposal and systematic blends."""

import argparse
from pathlib import Path
import sys
from time import process_time_ns

import numpy as np

from director import valid_day
from history import default_root
import league
import league_formula as formula
import league_play as play
from search_checkpoint import compact
from vision import sha

# No champion, training rank or validation outcome contributes to the design.
TEMPLATE = dict(direction=1, level=0.20, stop=2.5, take=4.0, trail=2.0, hold=8)
IDEAS = 8


def _grid():
    """Cross four anchor families with two horizons in a fixed cyclic order."""
    families = "TRPV"
    return [
        formula._formula(f"{anchor}{first}+{families[(i + 1) % 4]}{second}", 65)
        for first, second in ((12, 96), (96, 12))
        for i, anchor in enumerate(families)
    ]


def _source(folder, day):
    reports = folder / "reports"
    if day is None:
        day = max(
            (p.name for p in reports.iterdir() if p.is_dir() and p.name[:1].isdigit()),
            default=None,
        )
    if not day:
        raise ValueError("COMPARISON_NO_REPORT")
    record, key = league.read(reports / valid_day(day))
    previous, pin = league.last(folder, day)
    end = league.cycle(day)
    if (
        record["schema"] != "league-v1"
        or record["day"] != day
        or record["previous"] != pin
        or record["until"] != end.isoformat()
    ):
        raise ValueError("COMPARISON_DAY")
    decided = valid_day(record["decided"])
    if decided != day:
        if (
            decided > day
            or not previous
            or record != dict(previous, day=day, previous=pin)
        ):
            raise ValueError("COMPARISON_REFERENCE")
        original, _ = league.read(reports / decided)
        if original["decided"] != decided or record != dict(
            original, day=day, previous=pin
        ):
            raise ValueError("COMPARISON_REFERENCE")
        previous, _ = league.last(folder, decided)
    first = league.bounds(end, previous)
    slate, stored = league.read(folder / "slates" / end.isoformat())
    codes = league.versions()
    if (
        stored != record["slate"]
        or slate["first"] != first.isoformat()
        or record["first"] != slate["first"]
        or slate["until"] != record["until"]
        or slate["predecessor"] != (previous["slate"] if previous else None)
        or slate["seed"] != end.toordinal()
        or slate["ideas"] != record["ideas"]
        or codes != slate["code"]
        or codes != record["code"]
        or set(record["rows"]) != set(league.feed.ASSETS)
        or set(slate["snapshots"]) != set(record["rows"])
    ):
        raise ValueError("COMPARISON_SLATE")
    # Validate the author and critic transcripts without invoking a model.
    formula.propose(None, end.toordinal(), replay=slate["ideas"])
    return record, key, slate, first, end


def _check(bars, first, ideas):
    """Measure signal construction and actual simulated fills for one instrument."""
    arena = play.Arena(bars, ideas, first)
    results = []
    for i, idea in enumerate(ideas):
        rule = dict(**TEMPLATE, formula=i)
        row = arena.score(rule)
        signal = arena.scores[i] * rule["direction"]
        hit = arena.available & (np.abs(signal) >= rule["level"])
        sides = np.where(hit, np.sign(signal), 0).astype(np.int8)
        # Entry times, sides, market and exits fully determine the fills.
        if int(hit.sum()) != row["trades"]:
            raise ValueError("COMPARISON_FILLS")
        orders = sha(sides.tobytes())
        results.append(
            dict(
                orders=orders,
                trades=row["trades"],
                feasible=row["violation"] == 0,
                positive=row["netPct"] > 0,
                proof=sha(compact([idea, orders, row])),
            )
        )
    return results


def _summary(ideas, mode, records, timing):
    initial = []
    repeated = []
    executable = feasible = positive = trades = 0
    duplicates = reproduced = active_repeat = 0
    for asset, (one, two) in sorted(records.items()):
        active = set()
        if len(one) != IDEAS or len(two) != IDEAS:
            raise ValueError("COMPARISON_BUDGET")
        for i, (a, b) in enumerate(zip(one, two, strict=True)):
            initial.append([asset, i, a["proof"]])
            repeated.append([asset, i, b["proof"]])
            reproduced += int(a == b)
            if not a["trades"]:
                continue
            executable += 1
            trades += a["trades"]
            feasible += int(a["feasible"])
            positive += int(a["positive"])
            active_repeat += int(a == b)
            if a["orders"] in active:
                duplicates += 1
            active.add(a["orders"])
    checks = len(initial)
    return dict(
        mode=mode,
        ideas=IDEAS,
        formulas=ideas,
        checks=checks,
        duplicates=IDEAS - len({(idea["code"], idea["weight"]) for idea in ideas}),
        behavioralDuplicates=duplicates,
        executable=executable,
        executableShare=executable / checks,
        trades=trades,
        feasible=feasible,
        positive=positive,
        reproducible=reproduced,
        reproducibleShare=reproduced / checks,
        executableReproducible=active_repeat,
        executableReproducibleShare=active_repeat / executable if executable else None,
        cpuMs=timing[0] / 1e6,
        cpuMsPerCheck=timing[0] / 1e6 / checks,
        replayCpuMs=timing[1] / 1e6,
        digest=sha(compact(initial)),
        replayDigest=sha(compact(repeated)),
    )


def compare(root, day=None):
    """Read only pinned archives. CPU fields are observations, excluded from proofs."""
    root = Path(root)
    record, key, slate, first, end = _source(root / "league", day)
    ideas = slate["ideas"]
    modes = [row["mode"] for row in ideas["log"]]
    source = (
        "model"
        if all(m == "model" for m in modes)
        else ("mixed" if "model" in modes else "fallback")
    )
    proposals = {"ai": ideas["formulas"], "grid": _grid()}
    if any(len(items) != IDEAS for items in proposals.values()):
        raise ValueError("COMPARISON_BUDGET")
    elapsed = {a: [0, 0] for a in proposals}
    records = {a: {} for a in proposals}
    overlap = 0
    for index, asset in enumerate(sorted(slate["snapshots"])):
        bars = league.feed.load(root, asset, slate["snapshots"][asset])
        if (
            bars["time"][-1] + 3600 != play.stamp(end)
            or play.prefix(bars) != record["rows"][asset]["prefix"]
        ):
            raise ValueError("COMPARISON_MARKET")
        for arm in proposals:
            records[arm][asset] = []
        # Alternate order by instrument, then reverse it for independent replay.
        for repeat in range(2):
            for arm in reversed(proposals) if (index + repeat) % 2 else proposals:
                start = process_time_ns()
                results = _check(bars, first, proposals[arm])
                elapsed[arm][repeat] += process_time_ns() - start
                records[arm][asset].append(results)
        left, right = (
            {r["orders"] for r in records[a][asset][0] if r["trades"]}
            for a in proposals
        )
        overlap += len(left & right)
    if league.versions() != slate["code"]:
        raise ValueError("COMPARISON_CHANGED")
    return dict(
        schema="league-comparison-v1",
        day=record["day"],
        decided=record["decided"],
        first=first.isoformat(),
        until=end.isoformat(),
        report=key,
        slate=record["slate"],
        comparisonIsAI=source == "model",
        agents=ideas["log"],
        contracts=len(slate["snapshots"]),
        commonBehaviors=overlap,
        protocol=dict(
            ideas=IDEAS,
            passes=2,
            template=dict(TEMPLATE),
            grid="cyclic-anchors-12-96-v1",
            clock="process_time_ns",
            cpuScope="signal, fills, metrics and proof, excluding market loading and idea generation",
            executable="one or more completed trades",
            behavioralDuplicates="repeated non-empty entry side sequences within an asset",
            reproducible="same orders and all numerical metrics on two fresh simulations",
        ),
        arms={
            a: _summary(
                proposals[a], source if a == "ai" else "grid", records[a], elapsed[a]
            )
            for a in proposals
        },
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    cli.add_argument("--day")
    args = cli.parse_args()
    try:
        result = compare(args.root or default_root(), args.day)
        sys.stdout.buffer.write(compact(result) + b"\n")
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        OSError,
        ImportError,
        IndexError,
    ) as exc:
        print("COMPARISON_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
