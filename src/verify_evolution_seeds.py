"""Compare full development matrices across a pinned list of search seeds."""

import argparse
import json
from pathlib import Path
import sys

from dataset import bounded_bytes, require_id
import evolution as lab
import verify_evolution_matrix as matrix
from verify_evolution_matrix import MatrixError
from vision import sha


def read_plan(path, digest):
    raw = bounded_bytes(path, 4096, "SEED_PLAN_SIZE")
    if sha(raw) != require_id(digest):
        raise MatrixError("SEED_PLAN_DIGEST")
    plan = json.loads(raw, object_pairs_hook=matrix.unique_object)
    if not isinstance(plan, dict) or set(plan) != {"seeds", "population", "generations", "snapshots"}:
        raise MatrixError("SEED_PLAN")
    seeds = plan["seeds"]
    snapshots = plan["snapshots"]
    if (not isinstance(seeds, list) or not 2 <= len(seeds) <= 8
            or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds)
            or not isinstance(snapshots, dict) or set(snapshots) != set(lab.SYMBOLS)):
        raise MatrixError("SEED_PLAN")
    try:
        for digest in snapshots.values():
            require_id(digest)
        # Use the same bounds as the search, including integer type checks.
        symbol, frame = matrix.CELLS[0]
        for seed in seeds:
            lab.plan(symbol, frame, snapshots[symbol], seed, plan["population"], plan["generations"])
    except ValueError as err:
        raise MatrixError("SEED_PLAN") from err
    return plan


def stability(runs):
    """Align the same 72 market/frame/quarter cells, not 72 new observations per seed."""
    totals = {field: dict(wins=0, ties=0, losses=0, mixed=0, reversals=0)
              for field in ("netPct", "stressPct")}
    consistent = dict(genetic=0, random=0)
    details = []
    for symbol, frame in matrix.CELLS:
        for quarter in range(1, 5):
            pairs = [run[symbol, frame, quarter] for run in runs]
            item = dict(symbol=symbol, frame=frame, quarter=quarter)
            for field, counts in totals.items():
                outcomes = [pair[field] for pair in pairs]
                unique = set(outcomes)
                counts[outcomes[0] if len(unique) == 1 else "mixed"] += 1
                counts["reversals"] += int("wins" in unique and "losses" in unique)
                item[field] = outcomes
            for arm in consistent:
                consistent[arm] += int(len({pair[arm] for pair in pairs}) == 1)
            details.append(item)
    return dict(geneticVsRandom=totals, unchangedWinner=consistent, cells=details)


def compare(root, plan_path, plan_pin, matrices):
    plan = read_plan(plan_path, plan_pin)
    seeds = plan["seeds"]
    if len(matrices) != len(seeds):
        raise MatrixError("SEED_COUNT")

    # Validate the entire cohort before spending any replay budget.
    prepared = {}
    for path, digest in matrices:
        rows = matrix.read_index(path, digest)
        settings, snapshots = matrix.preflight(root, rows)
        seed, population, generations = settings
        if seed not in seeds or seed in prepared:
            raise MatrixError("SEED_SET", seed)
        if (population, generations) != (plan["population"], plan["generations"]):
            raise MatrixError("SEED_BUDGET", seed)
        if snapshots != plan["snapshots"]:
            raise MatrixError("SEED_SNAPSHOTS", seed)
        prepared[seed] = (rows, digest, settings, snapshots)

    reports, runs = [], []
    for seed in seeds:
        try:
            result, pairs = matrix.replay_matrix(root, *prepared[seed])
        except MatrixError as err:
            raise MatrixError(*err.args, seed) from err
        reports.append(result)
        runs.append(pairs)
    # Quarter q uses seed + q. Consecutive base seeds can reuse streams.
    streams = {seed + q for seed in seeds for q in range(1, 5)}
    return dict(
        schema="evolution-seed-check-v1", status="SEEDS_VERIFIED", accepted=False,
        planSha256=plan_pin, seeds=seeds, quarterSeedReuses=4 * len(seeds) - len(streams),
        verifiedStudies=sum(row["verifiedStudies"] for row in reports),
        evaluationsPerArm=sum(row["evaluationsPerArm"] for row in reports),
        pairedQuarters=len(matrix.CELLS) * 4, stability=stability(runs), matrices=reports,
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", required=True, type=Path)
    cli.add_argument("--plan", required=True, nargs=2, metavar=("FILE", "SHA256"))
    cli.add_argument("--matrix", action="append", required=True, nargs=2, metavar=("FILE", "SHA256"))
    args = cli.parse_args(argv)
    try:
        result = compare(args.root, Path(args.plan[0]), args.plan[1],
                         [(Path(path), pin) for path, pin in args.matrix])
    except MatrixError as err:
        print("SEEDS_FAILED", *err.args, file=sys.stderr)
        return 2
    except matrix.INPUT_ERRORS:
        print("SEEDS_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
