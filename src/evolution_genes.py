"""Seeded training-only genetic search and an equal-budget random baseline."""

from math import isfinite
from numbers import Real
from random import Random

from strategy_catalog import FAMILIES, SINGLE

PERIODS = range(5, 121)
SPACE = len(FAMILIES) * len(PERIODS)
TRIES = 16


def _decode(index):
    family, period = divmod(index, len(PERIODS))
    return FAMILIES[family], PERIODS[period]


def _family(parts):
    # Canonical catalog order, collapsing a duplicate component to one rule.
    return "-and-".join(name for name in SINGLE if name in parts)


def _fitness(score, candidate):
    value = score(*candidate)
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("INVALID_FITNESS")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError("INVALID_FITNESS") from None
    if not isfinite(value):
        raise ValueError("INVALID_FITNESS")
    return value


def _cross(rng, left, right):
    # Inherit the second parent's period. Either copy the first parent's
    # strategy or assemble one component from each strategy.
    family = left[0]
    if rng.choice((False, True)):
        a, b = (rng.choice(p[0].split("-and-")) for p in (left, right))
        family = _family((a, b))
    return family, right[1]


def _mutate(rng, family, period):
    mode = rng.choice((None, "period", "rule"))
    if mode == "period":
        moves = [d for d in (-10, -3, -1, 1, 3, 10) if period + d in PERIODS]
        period += rng.choice(moves)
    elif mode == "rule":
        parts = family.split("-and-")
        replacement = rng.choice([name for name in SINGLE if name not in parts])
        if len(parts) == 2:
            parts = [rng.choice(parts)]
        if rng.choice((False, True)):
            parts.append(replacement)
        else:
            parts = [replacement]
        family = _family(parts)
    return (family, period), mode


def _offspring(rng, cohort, scores, reserve):
    for _ in range(TRIES):
        left = max(rng.sample(cohort, 3), key=scores.get)
        others = [item for item in cohort if item != left]
        right = max(rng.sample(others, 2), key=scores.get)
        crossed = _cross(rng, left, right)
        candidate, mutation = _mutate(rng, *crossed)
        if candidate not in scores:
            return candidate, dict(
                source="crossover",
                parents=[list(left), list(right)],
                crossed=list(crossed),
                mutation=mutation,
            )
    # At most budget - 1 candidates have been used. A shuffled reserve of
    # budget distinct indices therefore always contains a fresh immigrant.
    candidate = next(item for item in reserve if item not in scores)
    return candidate, dict(source="immigrant")


def optimize(score, seed, population=8, generations=3):
    """Maximize score(family, period) over a fixed training slice, never test bars."""
    if (
        not callable(score)
        or type(seed) is not int
        or not 0 <= seed < 2**128
        or type(population) is not int
        or not 4 <= population <= 64
        or type(generations) is not int
        or not 2 <= generations <= 32
    ):
        raise ValueError("INVALID_EVOLUTION_CONFIG")
    budget = 1 + (population - 1) * generations
    rng = Random(seed)
    reserve = map(_decode, rng.sample(range(SPACE), budget))
    # Select the entire control arm before observing any fitness, from a
    # separate stream. Matching the genetic arm by chance is allowed.
    controls = Random(2**128 + seed).sample(range(SPACE), budget)
    scores, history = {}, []
    cohort = []
    for generation in range(1, generations + 1):
        rows, remaining = [], []
        if cohort:
            elite = max(cohort, key=scores.get)
            remaining.append(elite)
            rows.append(
                dict(candidate=list(elite), score=scores[elite], source="elite")
            )
        while len(remaining) < population:
            if cohort:
                item, lineage = _offspring(rng, cohort, scores, reserve)
            else:
                item, lineage = next(reserve), dict(source="initial")
            scores[item] = _fitness(score, item)
            remaining.append(item)
            rows.append(dict(candidate=list(item), score=scores[item], **lineage))
        cohort = remaining
        best = max(cohort, key=scores.get)
        history.append(
            dict(
                generation=generation,
                best=list(best),
                bestScore=scores[best],
                candidates=rows,
            )
        )

    baseline = [_decode(i) for i in controls]
    random_scores = {item: _fitness(score, item) for item in baseline}
    champion = max(scores, key=scores.get)
    control = max(random_scores, key=random_scores.get)
    return dict(
        winner=list(champion),
        score=scores[champion],
        evaluated=len(scores),
        history=history,
        randomWinner=list(control),
        randomScore=random_scores[control],
        randomEvaluated=len(random_scores),
        randomCandidates=[
            dict(candidate=list(item), score=value)
            for item, value in random_scores.items()
        ],
    )
