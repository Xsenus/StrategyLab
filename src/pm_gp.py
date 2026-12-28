"""Genetic programming over a bounded vocabulary of cross-asset features."""

from copy import deepcopy
import math
import random

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

WARMUP = 60
MAX_DEPTH = 5
MAX_NODES = 25
_LABEL = {
    "mom5": "импульс 5 дн.",
    "mom20": "импульс 20 дн.",
    "mom60": "импульс 60 дн.",
    "trend20": "тренд 20 дн.",
    "trend50": "тренд 50 дн.",
    "vol10": "волатильность 10 дн.",
    "vol30": "волатильность 30 дн.",
    "liquidity20": "оборот 20 дн.",
    "flow5": "ускорение оборота 5 дн.",
    "draw20": "близость к пику 20 дн.",
}
LEAVES = tuple(_LABEL)
THEMES = ("trend", "reversal", "defense", "volume")
ARITY = {"neg": 1, "abs": 1, "mean": 2, "sub": 2, "min": 2, "max": 2, "mul": 2, "if": 3}
_COMMUTATIVE = {"mean", "min", "max", "mul"}


def _ranks(values):
    """Centred daily midranks. Equal observations get the same score."""
    n = values.shape[1]
    if n == 1:
        return np.zeros_like(values)
    order = values.argsort(axis=1)
    sorted_values = np.take_along_axis(values, order, axis=1)
    different = sorted_values[:, 1:] != sorted_values[:, :-1]
    # Inclusive first and last column of each run of equal values.
    first = np.zeros_like(order)
    first[:, 1:] = np.where(different, np.arange(1, n), 0)
    first = np.maximum.accumulate(first, axis=1)
    last = np.full_like(order, n - 1)
    last[:, :-1] = np.where(different, np.arange(n - 1), n - 1)
    last = np.minimum.accumulate(last[:, ::-1], axis=1)[:, ::-1]
    ranks = np.empty(values.shape)
    np.put_along_axis(ranks, order, (first + last - n + 1) / (n - 1), axis=1)
    return ranks


def features(close, volume):
    """Use only information through each close. Volume is daily quote turnover."""
    close = np.asarray(close, dtype=float)
    volume = np.asarray(volume, dtype=float)
    if (
        close.ndim != 2
        or not close.size
        or volume.shape != close.shape
        or not np.isfinite(close).all()
        or not np.isfinite(volume).all()
        or (close <= 0).any()
        or (volume < 0).any()
    ):
        raise ValueError("GP_INPUT")
    bank = {name: np.zeros_like(close) for name in LEAVES}
    if len(close) <= WARMUP:
        return bank

    prices = np.log(close)
    activity = np.log1p(volume)
    change = np.diff(prices, axis=0)
    count = len(close) - WARMUP

    def trailing(x, n):
        return sliding_window_view(x, n, axis=0)[-count:]

    def add(name, values):
        # Ignore rounding noise for assets with identical proportional moves.
        bank[name][WARMUP:] = _ranks(np.round(values, 12))

    current = prices[WARMUP:]
    for n in (5, 20, 60):
        add(f"mom{n}", current - prices[WARMUP - n : -n])
    for n in (20, 50):
        add(f"trend{n}", current - trailing(prices, n).mean(axis=-1))
    for n in (10, 30):
        add(f"vol{n}", trailing(change, n).std(axis=-1))
    add("draw20", current - trailing(prices, 20).max(axis=-1))
    liquidity = trailing(activity, 20).mean(axis=-1)
    add("liquidity20", liquidity)
    add("flow5", trailing(activity, 5).mean(axis=-1) - liquidity)
    return bank


def validate(tree):
    """Check the raw JSON tree before any normalization, formatting or recursion."""
    remaining = MAX_NODES

    def visit(node, depth):
        nonlocal remaining
        remaining -= 1
        if depth > MAX_DEPTH or remaining < 0:
            raise ValueError("GP_SIZE")
        if type(node) is str and node in _LABEL:
            return
        if (
            type(node) is not list
            or not node
            or type(node[0]) is not str
            or len(node) != 1 + ARITY.get(node[0], -1)
        ):
            raise ValueError("GP_TREE")
        for child in node[1:]:
            visit(child, depth + 1)

    visit(tree, 1)


def canonical(tree):
    """Give identical keys to commuted expressions and simple redundant forms."""
    validate(tree)

    def fold(node):
        if type(node) is str:
            return node
        op = node[0]
        args = [fold(child) for child in node[1:]]
        a = args[0]
        if op in _COMMUTATIVE:
            if op != "mul" and a == args[1]:
                return a
            args.sort(key=repr)
        elif op == "neg" and type(a) is list and a[0] == "neg":
            return a[1]
        elif op == "abs" and type(a) is list:
            if a[0] == "abs":
                return a
            if a[0] == "neg":
                return fold(["abs", a[1]])
        elif op == "if" and args[1] == args[2]:
            return args[1]
        return [op, *args]

    return fold(tree)


def describe(tree):
    validate(tree)
    labels = {"mean": "среднее", "max": "макс.", "min": "мин."}

    def render(node):
        if type(node) is str:
            return _LABEL[node]
        op = node[0]
        words = [render(x) for x in node[1:]]
        a = words[0]
        if op == "if":
            return f"(если {a} > 0, то {words[1]}, иначе {words[2]})"
        if op == "neg":
            return f"−({a})"
        if op == "abs":
            return f"модуль({a})"
        if op in labels:
            return f"{labels[op]}({a}, {words[1]})"
        sign = "−" if op == "sub" else "×"
        return f"({a} {sign} {words[1]})"

    return render(tree)


_OPS = {
    "neg": np.negative,
    "abs": np.abs,
    "mean": lambda a, b: (a + b) / 2,
    "min": np.minimum,
    "max": np.maximum,
    "sub": np.subtract,
    "mul": np.multiply,
    "if": lambda test, yes, no: np.where(test > 0, yes, no),
}


def score(bank, tree):
    """Higher scores have priority. The returned array never aliases the bank."""
    validate(tree)

    def apply(node):
        if type(node) is str:
            return bank[node]
        return _OPS[node[0]](*(apply(x) for x in node[1:]))

    result = apply(tree)
    if not np.isfinite(result).all():
        raise ValueError("GP_SCORE")
    return result.copy() if type(tree) is str else result


def _grow(rng, depth):
    if depth == 1 or rng.random() < 0.35:
        return rng.choice(LEAVES)
    op = rng.choice(tuple(ARITY))
    return [op, *(_grow(rng, depth - 1) for _ in range(ARITY[op]))]


def generate(rng, theme):
    """Draw a fresh expression whose leading signal follows the chosen theme."""
    if theme == "trend":
        anchor = rng.choice(("trend20", "trend50", "mom20", "mom60"))
    elif theme == "reversal":
        anchor = ["neg", rng.choice(("mom5", "mom20", "trend20", "draw20"))]
    elif theme == "defense":
        anchor = ["neg", rng.choice(("vol10", "vol30"))]
    elif theme == "volume":
        anchor = rng.choice(("flow5", "liquidity20"))
    else:
        raise ValueError("GP_THEME")
    op = rng.choice(("mean", "mean", "sub", "min", "max", "if"))
    other = _grow(rng, 3)
    if op == "if":
        return canonical(["if", _grow(rng, 2), anchor, other])
    if other == anchor:
        other = "vol30"
    return canonical([op, anchor, other])


def _paths(node, prefix=()):
    yield prefix
    if type(node) is list:
        for i in range(1, len(node)):
            yield from _paths(node[i], (*prefix, i))


def _cancels(tree):
    """Reject expressions containing exact algebraic cancellation."""
    if type(tree) is str:
        return False
    if tree[0] == "sub" and tree[1] == tree[2]:
        return True
    if tree[0] == "mean" and (
        tree[1] == ["neg", tree[2]] or tree[2] == ["neg", tree[1]]
    ):
        return True
    return any(_cancels(child) for child in tree[1:])


def viable(tree):
    """Apply the same structural screen to initial and evolved trees."""
    return not _cancels(canonical(tree))


def _offspring(rng, left, right):
    """Graft a subtree of another parent, or mutate one branch in place on a copy."""
    recipients = list(_paths(left))
    path = rng.choice(recipients[1:] or recipients)
    if rng.random() < 0.4:
        graft = _grow(rng, min(3, MAX_DEPTH - len(path)))
    else:
        graft = right
        for index in rng.choice(list(_paths(right))):
            graft = graft[index]
    if not path:
        return graft
    child = deepcopy(left)
    branch = child
    for index in path[:-1]:
        branch = branch[index]
    branch[path[-1]] = graft
    return child


def evolve(evaluate, seed, starters, population=16, generations=3, *, exclude=()):
    """Return unique trees in evaluation order. Pass training-only fitness to evaluate."""
    if (
        type(seed) is not int
        or type(population) is not int
        or not 2 <= population <= 128
        or type(generations) is not int
        or not 1 <= generations <= 32
    ):
        raise ValueError("GP_BUDGET")
    rng = random.Random(seed)
    seen = {repr(canonical(tree)) for tree in exclude}
    archive = []
    fitness = []

    def admit(tree):
        node = canonical(tree)
        key = repr(node)
        if key in seen or _cancels(node):
            return False
        value = float(evaluate(deepcopy(node)))
        if not math.isfinite(value):
            raise ValueError("GP_FITNESS")
        seen.add(key)
        # Equal fitness favours a smaller tree and then the earlier trial.
        fitness.append((-value, sum(1 for _ in _paths(node)), len(archive)))
        archive.append(node)
        return True

    for tree in starters:
        if len(archive) == population:
            break
        admit(tree)

    def tournament(indices):
        return min(rng.sample(indices, min(3, len(indices))), key=fitness.__getitem__)

    for generation in range(generations):
        parents = sorted(range(len(archive)), key=fitness.__getitem__)[:population]
        while len(archive) < (generation + 1) * population:
            for attempt in range(64):
                if generation and attempt < 24:
                    left = tournament(parents)
                    right = tournament([i for i in parents if i != left])
                    child = _offspring(rng, archive[left], archive[right])
                    # Reject bloat before normalization, even if it might fold away.
                    if len(list(_paths(child))) > MAX_NODES or any(
                        len(path) >= MAX_DEPTH for path in _paths(child)
                    ):
                        continue
                else:
                    child = generate(
                        rng, THEMES[(len(archive) + attempt) % len(THEMES)]
                    )
                if admit(child):
                    break
            else:
                raise ValueError("GP_UNIQUE")
    return archive
