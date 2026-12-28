"""Deterministic, capped allocation of trials to asset × rule-family populations."""

from math import isfinite, sqrt
from random import Random

from fleet_rules import FAMILIES, child, spawn, validate

MIN_TRIALS = 12
MAX_TRIALS = 48
PILOT = 3
MAX_ATTEMPTS = 24


def quality(result):
    """Same cost, risk and inactivity tradeoff for exploration and deployment."""
    metrics = result["netPct"], result["stressPct"], result["ddPct"]
    fills, cycles = result["fills"], result["cycles"]
    if (
        not all(type(x) in (int, float) and isfinite(x) for x in metrics)
        or type(fills) is not int
        or type(cycles) is not int
        or not 0 <= cycles <= fills
        or not 0 <= metrics[2] <= 100
    ):
        raise ValueError("FLEET_METRICS")
    return (
        (metrics[0] + metrics[1] - metrics[2]) / 2
        - 5 * max(0, 4 - cycles)
        - (150 if fills == 0 else 0)
    )


def deployable(row):
    m = row["metrics"]
    return m["cycles"] >= 2 and min(m["stressPct"], m["netPct"]) > 0


def _rank(row):
    return deployable(row), row["score"]


def _priority(pool):
    # Allocate additional trials according to the mean quality of the top two.
    # The denominator grows after each allocation, leaving room to explore.
    best = sorted(pool, key=_rank, reverse=True)[:2]
    reward = (
        sum(
            (1 if deployable(r) else 0) + 0.5 + r["score"] / (20 + 2 * abs(r["score"]))
            for r in best
        )
        / 2
    )
    return (0.3 + reward) / sqrt(len(pool))


def search(assets, evaluate, seed, budget):
    """budget is the average evaluations per asset, shared across all populations."""
    if (
        type(seed) is not int
        or seed < 0
        or type(budget) is not int
        or not MIN_TRIALS <= budget <= MAX_TRIALS
        or not assets
        or len(set(assets)) != len(assets)
    ):
        raise ValueError("FLEET_BUDGET")
    rng = Random(seed)
    total = budget * len(assets)
    pools = {(a, f): [] for a in sorted(assets) for f in FAMILIES}
    trace = []
    seen = set()

    def trial(key, phase):
        asset, family = key
        pool = pools[key]
        for attempt in range(MAX_ATTEMPTS):
            parents = []
            if phase != "pilot" and attempt < MAX_ATTEMPTS // 2:
                # Select two distinct parents, at least one from the elite.
                elite = sorted(pool, key=_rank, reverse=True)
                a = rng.choice(elite[:2])
                b = rng.choice([p for p in elite[:5] if p is not a])
                gene = child(rng, tuple(a["gene"]), tuple(b["gene"]))
                parents = [a["id"], b["id"]]
            else:
                gene = spawn(rng, family)
            validate(gene)
            if gene[0] != family:
                raise ValueError("FLEET_FAMILY")
            if (asset, gene) not in seen:
                break
        else:
            raise ValueError("FLEET_UNIQUE")
        seen.add((asset, gene))
        metrics = evaluate(asset, gene)
        row = dict(
            id=len(trace) + 1,
            asset=asset,
            gene=list(gene),
            phase=phase,
            parents=parents,
            metrics=metrics,
            score=quality(metrics),
        )
        trace.append(row)
        pool.append(row)

    # A minimum pilot and at least one child per population even on a bear tape.
    for _ in range(PILOT):
        for key in pools:
            trial(key, "pilot")
    for key in pools:
        trial(key, "cross")
    while len(trace) < total:
        # No population can consume more than twice the average asset budget.
        eligible = [k for k, p in pools.items() if len(p) < 2 * budget]
        trial(max(eligible, key=lambda k: _priority(pools[k])), "adaptive")

    best = {}
    leaders = {}
    counts = {}
    for asset in assets:
        rows = [r for r in trace if r["asset"] == asset]
        winner = max(rows, key=_rank)
        best[asset] = dict(**winner, eligible=deployable(winner))
        leader = max(rows, key=lambda r: r["score"])
        leaders[asset] = dict(**leader, eligible=deployable(leader))
        counts[asset] = {f: len(pools[asset, f]) for f in FAMILIES}
    return dict(
        evaluated=len(trace),
        adaptive=total - len(pools) * (PILOT + 1),
        counts=counts,
        winners=best,
        leaders=leaders,
        trials=trace,
    )
