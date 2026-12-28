"""Risk-aware island search. Only the caller has access to training bars."""

from collections import deque
from math import isclose, isfinite, isqrt
from numbers import Integral
from random import Random

import intraday_genes as base

SIZES = (2500, 5000, 7500, 10000)
STOPS = (0, 200, 500, 1000)
VOLATILITIES = (0, 50, 150)
RISK_GRID = (SIZES, STOPS, VOLATILITIES)
RISK_NAMES = ("sizeBps", "stopBps", "volatilityBps")
SPACE = base.SPACE * len(SIZES) * len(STOPS) * len(VOLATILITIES)
NO_FILL_PENALTY = 150.0
WINDOW = 20
PARTS_PER_BP = 100_000


def size_targets(
    prices, tradable, signals, size_bps, stop_bps, volatility_bps, *, start=0
):
    """Produce decision-time weights. The executor alone handles lag and fills.

    Prices before start warm only the RMS. A blocked bar clears exposure and
    volatility history, but it cannot re-arm a previously stopped signal.
    """
    if any(
        type(v) is not int or v not in choices
        for v, choices in zip(
            (size_bps, stop_bps, volatility_bps), RISK_GRID, strict=True
        )
    ):
        raise ValueError("CAPITAL_RISK_SETTINGS")
    if (
        not isinstance(prices, (list, tuple))
        or not isinstance(tradable, (list, tuple))
        or not isinstance(signals, (bytes, bytearray, list, tuple))
        or not len(prices) == len(tradable) == len(signals)
        or type(start) is not int
        or not 0 <= start <= len(prices)
    ):
        raise ValueError("CAPITAL_INPUT")
    targets = [0] * len(prices)
    previous = None
    squares = deque()
    total = weight = 0
    peak = 0.0
    stopped = False
    # Compare the volatility limit and compute floor(size * limit / RMS)
    # in integer parts per billion, with no rolling floating-point drift.
    budget_sq = WINDOW * (size_bps * volatility_bps * PARTS_PER_BP) ** 2
    for i, (price, live, signal) in enumerate(
        zip(prices, tradable, signals, strict=True)
    ):
        if (
            type(price) not in (int, float)
            or not isfinite(price)
            or price <= 0
            or type(live) is not bool
            or type(signal) is not int
            or signal not in (0, 1)
        ):
            raise ValueError("CAPITAL_INPUT")
        if not live:
            previous = None
            squares.clear()
            total = weight = 0
            peak = 0.0
            continue
        if volatility_bps:
            if previous is not None:
                change = round(abs(price - previous) / previous * 10_000 * PARTS_PER_BP)
                squared = change * change
                if len(squares) == WINDOW:
                    total -= squares.popleft()
                total += squared
                squares.append(squared)
            previous = price
        if i < start:
            continue
        if not signal:
            weight = 0
            peak = 0.0
            stopped = False
            continue
        if stopped:
            continue
        if not peak:
            if volatility_bps and len(squares) < WINDOW:
                continue
            weight = min(size_bps, isqrt(budget_sq // total)) if total else size_bps
            peak = price
        elif stop_bps:
            peak = max(peak, price)
            threshold = peak * (10_000 - stop_bps) / 10_000
            if price <= threshold or isclose(price, threshold, rel_tol=1e-14):
                weight = 0
                stopped = True
        targets[i] = weight
    return targets


def _decode(index):
    index, vol = divmod(index, len(VOLATILITIES))
    index, stop = divmod(index, len(STOPS))
    index, size = divmod(index, len(SIZES))
    return (*base._decode(index), SIZES[size], STOPS[stop], VOLATILITIES[vol])


def utility(metrics):
    """Percentage-point penalty for zero actual orders, in addition to cycle deficit."""
    return base.utility(metrics) - (NO_FILL_PENALTY if not metrics["fills"] else 0.0)


def _record(evaluate, candidate):
    raw = evaluate(*candidate)
    # The existing validator normalizes finite numbers and cycle counts.
    row = base._record(lambda *_: raw, candidate)
    metrics = row["metrics"]
    fills = raw.get("fills")
    if (
        isinstance(fills, bool)
        or not isinstance(fills, Integral)
        or fills < 2 * metrics["cycles"]
        or (not fills and any(metrics[key] for key in ("netPct", "stressPct", "ddPct")))
    ):
        raise ValueError("CAPITAL_FILLS")
    metrics["fills"] = int(fills)
    row["inactivityPenalty"] = NO_FILL_PENALTY if not fills else 0.0
    row["score"] = utility(metrics)
    return row


def _eligible(keys, records):
    # Inactive hypotheses can be inspected, but a zero-risk idle point
    # must not skew the crowding distance or win over an active strategy.
    active = [k for k in keys if records[k]["metrics"]["fills"]]
    return active or keys


def _priorities(pool, records):
    ranked = base._tournament_keys(_eligible(pool, records), records)
    return {k: ranked.get(k, (float("-inf"), 0, 0)) for k in pool}


def _cross(rng, left, right):
    signal = base._cross(rng, left[:3], right[:3])
    return (
        *signal,
        *(rng.choice((a, b)) for a, b in zip(left[3:], right[3:], strict=True)),
    )


def _mutate(rng, crossed, rate):
    if rng.random() >= rate:
        return crossed, None
    if rng.choice((True, False)):
        signal, name = base._mutate(rng, crossed[:3], 1.0)
        return (*signal, *crossed[3:]), name
    slot = rng.randrange(len(RISK_GRID))
    child = list(crossed)
    child[slot + 3] = rng.choice([v for v in RISK_GRID[slot] if v != crossed[slot + 3]])
    return tuple(child), RISK_NAMES[slot]


def _child(rng, pool, priorities, migrant, rate, records, reserve):
    for _ in range(base.TRIES):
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
    return next(c for c in reserve if c not in records), dict(source="immigrant")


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
        raise ValueError("INVALID_CAPITAL_SEARCH")

    budget = islands * (1 + generations * (population - 1))
    reserve = map(_decode, Random(seed).sample(range(SPACE), budget))
    control = Random(seed + 2**128).sample(range(SPACE), budget)
    streams = [Random(seed + (k + 2) * 2**128) for k in range(islands)]
    stalls = [0] * islands
    pools = [[] for _ in streams]
    records, history = {}, []

    for generation in range(1, generations + 1):
        next_pools, rows, rates, migrations = [], [], [], []
        elites = (
            [base._leader(_eligible(p, records), records) for p in pools]
            if generation > 1
            else []
        )
        for i, (rng, pool) in enumerate(zip(streams, pools, strict=True)):
            new = []
            rate = base.RATES[min(stalls[i], len(base.RATES) - 1)] if pool else 0.0
            rates.append(rate)
            if pool:
                priorities = _priorities(pool, records)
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
                    records[base._leader(new, records)]["score"]
                    > records[elites[i]]["score"]
                )
                stalls[i] = 0 if improved else stalls[i] + 1
            next_pools.append(new)

        pools = next_pools
        front = next(base._fronts(_eligible(records, records), records))
        best = base._leader(front, records)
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
    random_best = base._leader(
        next(base._fronts(_eligible(baseline, baseline), baseline)), baseline
    )
    return dict(
        winner=list(best),
        score=records[best]["score"],
        evaluated=len(records),
        candidates=list(records.values()),
        history=history,
        pareto=[records[k] for k in front],
        randomWinner=list(random_best),
        randomScore=baseline[random_best]["score"],
        randomEvaluated=len(baseline),
        randomCandidates=list(baseline.values()),
    )
