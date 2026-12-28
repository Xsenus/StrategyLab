"""Constrained NSGA-II over finite genomes. All objectives are maximized."""

from copy import deepcopy
from math import inf, isfinite, prod
from numbers import Real
import random


def _number(x):
    if isinstance(x, bool) or not isinstance(x, Real):
        raise ValueError("NSGA_NUMBER")
    try:
        x = float(x)
    except OverflowError as exc:
        raise ValueError("NSGA_NUMBER") from exc
    if not isfinite(x):
        raise ValueError("NSGA_NUMBER")
    return x


def _point(metrics, width):
    if not isinstance(metrics, dict) or "violation" not in metrics:
        raise ValueError("NSGA_METRICS")
    values = metrics.get("objectives")
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("NSGA_OBJECTIVES")
    if width is not None and len(values) != width:
        raise ValueError("NSGA_DIMENSION")
    violation = _number(metrics["violation"])
    if violation < 0:
        raise ValueError("NSGA_VIOLATION")
    return violation, tuple(_number(x) for x in values)


def _compare(left, right):
    """-1 when left dominates, +1 when right does, 0 for ties or tradeoffs."""
    a, x = left
    b, y = right
    if a != b:
        return -1 if a < b else 1
    if a > 0:
        return 0
    better = worse = False
    for u, v in zip(x, y):
        better |= u > v
        worse |= u < v
        if better and worse:
            return 0
    return int(worse) - int(better)


def _crowding(points, front):
    distances = dict.fromkeys(front, 0.0)
    for j in range(len(points[front[0]][1])):
        order = sorted(front, key=lambda i: points[i][1][j])
        values = [points[i][1][j] for i in order]
        width = values[-1] - values[0]
        if not width:
            continue
        if not isfinite(width):
            # A range between finite extreme values may overflow.
            scale = max(abs(values[0]), abs(values[-1]))
            values = [x / scale for x in values]
            width = values[-1] - values[0]
        distances[order[0]] = distances[order[-1]] = inf
        for k in range(1, len(order) - 1):
            distances[order[k]] += (values[k + 1] - values[k - 1]) / width
    return distances


def _fitness(points):
    """Smaller pairs of (front number, negative crowding) are preferred."""
    n = len(points)
    dominates = [[] for _ in points]
    degree = [0] * n
    for i in range(n):
        for j in range(i):
            relation = _compare(points[i], points[j])
            if relation:
                best, worst = (i, j) if relation < 0 else (j, i)
                dominates[best].append(worst)
                degree[worst] += 1
    front = [i for i, count in enumerate(degree) if count == 0]
    result = [None] * n
    depth = 0
    while front:
        distance = _crowding(points, front)
        following = []
        for i in front:
            result[i] = (depth, -distance[i])
            for j in dominates[i]:
                degree[j] -= 1
                if degree[j] == 0:
                    following.append(j)
        front = sorted(following)
        depth += 1
    return result


def rank(rows):
    """Indices ordered by constrained front, diversity and input order."""
    points = []
    for row in rows:
        points.append(_point(row, len(points[0][1]) if points else None))
    fitness = _fitness(points)
    return sorted(range(len(points)), key=fitness.__getitem__)


def _choices(options):
    if not isinstance(options, (list, tuple)) or not options:
        raise ValueError("NSGA_SPACE")
    # A formula can itself be an unhashable structure. Index its distinct
    # choices instead of hashing the input object or its display string.
    unique = []
    for value in options:
        if isinstance(value, Real) and not isinstance(value, bool):
            _number(value)
        if value not in unique:
            unique.append(value)
    return unique


def _child(rng, parents, fitness, sizes, mutation):
    def tournament():
        i, j = rng.sample(range(len(parents)), 2)
        return parents[i] if fitness[i] <= fitness[j] else parents[j]

    if len(parents) < 2:
        return tuple(rng.randrange(n) for n in sizes)
    a, b = tournament(), tournament()
    cross = rng.random() < 0.9
    child = []
    for j, n in enumerate(sizes):
        index = b[j] if cross and rng.random() < 0.5 else a[j]
        if n > 1 and rng.random() < mutation:
            # Mutating a locus must change its value.
            index = (index + rng.randrange(1, n)) % n
        child.append(index)
    return tuple(child)


def evolve(space, score, seed, *, population=32, generations=5):
    """Evaluate up to population * generations unique parameter combinations."""
    if (
        type(seed) is not int
        or type(population) is not int
        or type(generations) is not int
        or min(population, generations) < 1
        or not callable(score)
    ):
        raise ValueError("NSGA_CONFIG")
    if (
        not isinstance(space, dict)
        or not space
        or any(type(k) is not str for k in space)
    ):
        raise ValueError("NSGA_SPACE")
    names = sorted(space)
    choices = [_choices(space[name]) for name in names]
    sizes = [len(opts) for opts in choices]
    total = prod(sizes)
    mutation = 1.0 / max(1, sum(n > 1 for n in sizes))
    rng = random.Random(seed)
    cursor = rng.randrange(total)
    evaluated = {}
    points = {}
    parents = []
    archive = []
    history = []
    width = None

    def novel(fitness):
        nonlocal cursor
        for _ in range(16):
            candidate = _child(rng, parents, fitness, sizes, mutation)
            if candidate not in evaluated:
                return candidate
        # Bounded novelty near saturation without allocating the full product.
        while True:
            code = cursor
            cursor = (cursor + 1) % total
            alleles = []
            for n in sizes:
                code, k = divmod(code, n)
                alleles.append(k)
            candidate = tuple(alleles)
            if candidate not in evaluated:
                return candidate

    for generation in range(1, generations + 1):
        if len(evaluated) == total:
            break
        fitness = _fitness([points[p] for p in parents])
        pool = parents.copy()
        for _ in range(min(population, total - len(evaluated))):
            candidate = novel(fitness)
            gene = {name: choices[j][candidate[j]] for j, name in enumerate(names)}
            metrics = deepcopy(score(deepcopy(gene)))
            point = _point(metrics, width)
            width = len(point[1])
            evaluated[candidate] = dict(gene=gene, metrics=metrics)
            points[candidate] = point
            pool.append(candidate)
            # Keep every globally non-dominated genome, including those lost
            # when crowding truncates the tournament population.
            survivors = []
            for old in archive:
                relation = _compare(point, points[old])
                if relation > 0:
                    break
                if relation == 0:
                    survivors.append(old)
            else:
                archive = survivors + [candidate]

        order = _fitness([points[p] for p in pool])
        parents = [
            pool[i]
            for i in sorted(range(len(pool)), key=order.__getitem__)[:population]
        ]
        history.append(
            dict(
                generation=generation,
                trials=len(evaluated),
                feasible=sum(points[p][0] == 0 for p in parents),
                frontSize=len(archive),
            )
        )
    distances = _crowding(points, archive)
    archive.sort(key=distances.__getitem__, reverse=True)
    return dict(
        front=[evaluated[p] for p in archive],
        population=[evaluated[p] for p in parents],
        trials=len(evaluated),
        history=history,
    )
