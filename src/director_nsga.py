"""Constrained NSGA-II on return, drawdown and stability for daily rules."""

from copy import deepcopy
import json
from math import inf
from random import Random

import director_rules as rules

MIN_CYCLES = 2
ATTEMPTS = 48


def _metrics(values):
    if not isinstance(values, dict):
        raise ValueError("NSGA_METRICS")
    for key in ("netPct", "ddPct", "stability", "stressPct"):
        x = values.get(key)
        if type(x) not in (float, int) or not -1e300 <= x <= 1e300:
            raise ValueError("NSGA_METRICS")
    cycles, fills = values.get("cycles"), values.get("fills")
    if (
        type(cycles) is not int
        or type(fills) is not int
        or not 0 <= cycles <= fills
        or not 0 <= values["ddPct"] <= 100
    ):
        raise ValueError("NSGA_METRICS")
    # Validate optional diagnostics too, and detach reused evaluator buffers.
    json.dumps(values, allow_nan=False)
    return deepcopy(values)


def _dominates(a, b):
    # Fewer missing cycles wins. Equal violations tie until both are feasible.
    if min(a["cycles"], b["cycles"]) < MIN_CYCLES:
        return a["cycles"] > b["cycles"]
    return (
        a["netPct"] >= b["netPct"]
        and a["ddPct"] <= b["ddPct"]
        and a["stability"] >= b["stability"]
        and (
            a["netPct"] > b["netPct"]
            or a["ddPct"] < b["ddPct"]
            or a["stability"] > b["stability"]
        )
    )


def _fronts(pool):
    """Layer a mapping from trial ID to metrics in quadratic time."""
    count = dict.fromkeys(pool, 0)
    beaten = {i: [] for i in pool}
    ids = list(pool)
    for pos, i in enumerate(ids):
        for j in ids[pos + 1 :]:
            if _dominates(pool[i], pool[j]):
                beaten[i].append(j)
                count[j] += 1
            elif _dominates(pool[j], pool[i]):
                beaten[j].append(i)
                count[i] += 1
    front = [i for i in pool if not count[i]]
    while front:
        yield front
        following = []
        for i in front:
            for j in beaten[i]:
                count[j] -= 1
                if not count[j]:
                    following.append(j)
        front = following


def _crowding(pool, front):
    distance = dict.fromkeys(front, 0.0)
    for key in ("netPct", "ddPct", "stability"):
        ordered = sorted(front, key=lambda i: pool[i][key])
        values = [pool[i][key] for i in ordered]
        span = values[-1] - values[0]
        if span == 0:
            continue
        distance[ordered[0]] = distance[ordered[-1]] = inf
        for k in range(1, len(ordered) - 1):
            distance[ordered[k]] += (values[k + 1] - values[k - 1]) / span
    return distance


def _select(pool, population, rng):
    selected, priority, pareto = [], {}, []
    for rank, front in enumerate(_fronts(pool)):
        # Break ties reproducibly, including equal extreme values.
        rng.shuffle(front)
        distance = _crowding(pool, front)
        priority.update({i: (-rank, distance[i]) for i in front})
        front.sort(key=priority.get, reverse=True)
        keep = front[: population - len(selected)]
        selected.extend(keep)
        if rank == 0:
            pareto = [i for i in keep if pool[i]["cycles"] >= MIN_CYCLES]
        if len(selected) == population:
            break
    return selected, priority, pareto


def _tournament(ids, priority, rng):
    if len(ids) == 1:
        return ids[0]
    a, b = rng.sample(ids, 2)
    return a if priority[a] >= priority[b] else b


def search(assets, evaluate, seed, population, generations):
    """Spend exactly population * generations unique calls, or fail explicitly."""
    if (
        type(assets) not in (list, tuple)
        or not 2 <= len(assets) <= 12
        or any(type(a) is not str or not a for a in assets)
        or len(set(assets)) != len(assets)
        or not callable(evaluate)
        or type(seed) is not int
        or seed < 0
        or type(population) is not int
        or not 12 <= population <= 60
        or population % len(rules.FAMILIES)
        or type(generations) is not int
        or not 1 <= generations <= 8
    ):
        raise ValueError("NSGA_INPUT")
    assets = tuple(sorted(assets))
    rng = Random(seed)
    trials, seen, survivors = [], set(), []
    priority = {}

    def propose(slot):
        for attempt in range(ATTEMPTS):
            parents = []
            if not survivors:
                family = rules.FAMILIES[slot % len(rules.FAMILIES)]
            elif attempt >= ATTEMPTS // 2:
                # Random immigrants when a converged population repeats itself.
                family = rng.choice(rules.FAMILIES)
            else:
                a = _tournament(survivors, priority, rng)
                family = trials[a - 1]["gene"][0]
                mates = [
                    i
                    for i in survivors
                    if i != a and trials[i - 1]["gene"][0] == family
                ]
                if mates:
                    parents = [a, _tournament(mates, priority, rng)]
            if parents:
                left, right = (trials[i - 1]["gene"].copy() for i in parents)
                gene = rules.child(rng, left, right, assets)
            else:
                gene = rules.spawn(rng, family, assets)
            rules.validate(gene, assets)
            if gene[0] != family:
                raise ValueError("NSGA_FAMILY")
            if tuple(gene) not in seen:
                seen.add(tuple(gene))
                return gene, parents
        raise ValueError("NSGA_UNIQUE")

    for generation in range(1, generations + 1):
        pool = {i: trials[i - 1]["metrics"] for i in survivors}
        for slot in range(population):
            gene, parents = propose(slot)
            metrics = _metrics(evaluate(gene.copy()))
            number = len(trials) + 1
            trials.append(
                dict(
                    id=number,
                    generation=generation,
                    gene=gene,
                    parents=parents,
                    metrics=metrics,
                )
            )
            pool[number] = metrics
        survivors, priority, front = _select(pool, population, rng)

    return dict(trials=trials, front=front, survivors=survivors)
