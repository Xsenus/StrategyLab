"""Multiobjective island search. Only the caller has access to training bars."""

from math import isfinite
from numbers import Integral, Real
from random import Random

from strategy_catalog import FAMILIES, SINGLE

FILTERS = ("all", "calm", "up", "range", "no_down")
PERIODS = range(5, 121)
SPACE = len(FAMILIES) * len(PERIODS) * len(FILTERS)
TRIES = 16
RATES = (0.25, 0.45, 0.65, 0.85)


def _decode(index):
    pair, mode = divmod(index, len(FILTERS))
    family, period = divmod(pair, len(PERIODS))
    return FAMILIES[family], PERIODS[period], FILTERS[mode]


def utility(metrics):
    """Fixed research score in percentage points, shared by both arms."""
    return (
        0.5 * metrics["netPct"]
        + 0.5 * metrics["stressPct"]
        - 0.5 * metrics["ddPct"]
        - 5 * max(0, 4 - metrics["cycles"])
    )


def _record(evaluate, candidate):
    raw = evaluate(*candidate)
    cycles = raw.get("cycles") if isinstance(raw, dict) else None
    if isinstance(cycles, bool) or not isinstance(cycles, Integral) or cycles < 0:
        raise ValueError("INVALID_INTRADAY_METRICS")
    metrics = {"cycles": int(cycles)}
    for field in ("netPct", "stressPct", "ddPct"):
        value = raw.get(field)
        if isinstance(value, bool) or not isinstance(value, Real):
            raise ValueError("INVALID_INTRADAY_METRICS")
        try:
            value = float(value)
        except OverflowError:
            raise ValueError("INVALID_INTRADAY_METRICS") from None
        if not isfinite(value) or value < -100:
            raise ValueError("INVALID_INTRADAY_METRICS")
        metrics[field] = value
    score = utility(metrics)
    if not 0 <= metrics["ddPct"] <= 100 or not isfinite(score):
        raise ValueError("INVALID_INTRADAY_METRICS")
    return dict(candidate=list(candidate), metrics=metrics, score=score)


def _objectives(row):
    m = row["metrics"]
    return (m["netPct"], m["stressPct"], -m["ddPct"], min(m["cycles"], 4))


def _dominates(left, right):
    return left != right and all(a >= b for a, b in zip(left, right, strict=True))


def _fronts(cohort, records):
    # Keep the original evaluation order when objectives coincide. Islands
    # contain at most eight candidates; for the full archive only yield front 1.
    values = {key: _objectives(records[key]) for key in cohort}
    while values:
        front = [
            key
            for key, point in values.items()
            if not any(_dominates(other, point) for other in values.values())
        ]
        yield front
        for key in front:
            del values[key]


def _tournament_keys(cohort, records):
    """Prefer lower Pareto ranks, then wider normalized gaps within a front."""
    priorities = {}
    for rank, front in enumerate(_fronts(cohort, records)):
        distance = dict.fromkeys(front, 0.0)
        for axis in range(4):
            values = {k: _objectives(records[k])[axis] for k in front}
            order = sorted(front, key=values.get)
            span = values[order[-1]] - values[order[0]]
            if not span:
                continue
            distance[order[0]] = distance[order[-1]] = float("inf")
            for i in range(1, len(order) - 1):
                distance[order[i]] += (
                    values[order[i + 1]] - values[order[i - 1]]
                ) / span
        for key in front:
            priorities[key] = (-rank, distance[key], records[key]["score"])
    return priorities


def _cross(rng, left, right):
    # Start with a rule from one parent and a period from the other.
    if rng.choice((True, False)):
        left, right = right, left
    family = left[0]
    if rng.choice((True, False)):
        parts = [rng.choice(parent[0].split("-and-")) for parent in (left, right)]
        family = "-and-".join(name for name in SINGLE if name in parts)
    return family, right[1], rng.choice((left[2], right[2]))


def _mutate(rng, crossed, rate):
    if rng.random() >= rate:
        return crossed, None
    family, period, mode = crossed
    gene = rng.choice(("rule", "period", "filter"))
    if gene == "rule":
        family = rng.choice([f for f in FAMILIES if f != family])
    elif gene == "period":
        period = rng.choice(
            [period + d for d in (-10, -3, -1, 1, 3, 10) if period + d in PERIODS]
        )
    else:
        mode = rng.choice([m for m in FILTERS if m != mode])
    return (family, period, mode), gene


def _child(rng, pool, priorities, migrant, rate, records, reserve):
    for _ in range(TRIES):
        left = max(rng.sample(pool, 2), key=priorities.get)
        others = [k for k in pool if k != left]
        right = migrant or max(rng.sample(others, 2), key=priorities.get)
        crossed = _cross(rng, left, right)
        child, mutation = _mutate(rng, crossed, rate)
        if child not in records:
            return child, dict(
                source="crossover",
                parents=[list(left), list(right)],
                crossed=list(crossed),
                mutation=mutation,
            )
    # Reserve contains the full budget of distinct candidates. Every entry
    # consumed or skipped so far has already been evaluated.
    return next(c for c in reserve if c not in records), dict(source="immigrant")


def _leader(keys, records):
    return max(keys, key=lambda k: records[k]["score"])


def optimize(evaluate, seed, population=5, generations=3, islands=2):
    """Run fresh populations and a preselected, equal-budget random control."""
    if (
        not callable(evaluate)
        or type(seed) is not int
        or not 0 <= seed < 2**128
        or type(population) is not int
        or not 4 <= population <= 8
        or type(generations) is not int
        or not 2 <= generations <= 6
        or type(islands) is not int
        or not 2 <= islands <= 3
    ):
        raise ValueError("INVALID_INTRADAY_SEARCH")

    budget = islands * (1 + generations * (population - 1))
    reserve = map(_decode, Random(seed).sample(range(SPACE), budget))
    control = Random(seed + 2**128).sample(range(SPACE), budget)
    streams = [Random(seed + (k + 2) * 2**128) for k in range(islands)]
    stalls = [0] * islands
    pools = [[] for _ in streams]
    records, history = {}, []

    for generation in range(1, generations + 1):
        next_pools, rows, rates, migrations = [], [], [], []
        elites = [_leader(p, records) for p in pools] if generation > 1 else []
        for i, (rng, pool) in enumerate(zip(streams, pools, strict=True)):
            new = []
            rate = RATES[min(stalls[i], len(RATES) - 1)] if pool else 0.0
            rates.append(rate)
            if pool:
                priorities = _tournament_keys(pool, records)
                new.append(elites[i])
                rows.append(dict(**records[elites[i]], source="elite", island=i + 1))

            for slot in range(len(new), population):
                if pool:
                    # Ring migration: the previous island's *old* leader
                    # participates in the first mating, never a fresh child.
                    donor = (i - 1) % islands
                    migrant = elites[donor] if slot == 1 else None
                    key, lineage = _child(
                        rng, pool, priorities, migrant, rate, records, reserve
                    )
                    if migrant and lineage["source"] == "crossover":
                        migrations.append(
                            dict(
                                fromIsland=donor + 1,
                                toIsland=i + 1,
                                migrant=list(migrant),
                                child=list(key),
                            )
                        )
                else:
                    key, lineage = next(reserve), dict(source="initial")
                records[key] = _record(evaluate, key)
                rows.append(dict(**records[key], **lineage, island=i + 1))
                new.append(key)

            if pool:
                improved = (
                    records[_leader(new, records)]["score"]
                    > records[elites[i]]["score"]
                )
                stalls[i] = 0 if improved else stalls[i] + 1
            next_pools.append(new)

        pools = next_pools
        front = next(_fronts(records, records))
        best = _leader(front, records)
        history.append(
            dict(
                generation=generation,
                best=list(best),
                bestScore=records[best]["score"],
                mutationRates=rates,
                migrations=migrations,
                paretoSize=len(front),
                candidates=rows,
            )
        )

    baseline = {key: _record(evaluate, key) for key in map(_decode, control)}
    random_best = _leader(next(_fronts(baseline, baseline)), baseline)
    return dict(
        winner=list(best),
        score=records[best]["score"],
        evaluated=len(records),
        history=history,
        pareto=[records[k] for k in front],
        randomWinner=list(random_best),
        randomScore=baseline[random_best]["score"],
        randomEvaluated=len(baseline),
        randomCandidates=list(baseline.values()),
    )
