"""Causal daily cross-asset target weights. Execution belongs to the caller."""

from datetime import date
from itertools import combinations
from math import fsum, log, sqrt
import re

LABELS = {
    "strength": "Относительная сила",
    "rotation": "Ротация лидеров",
    "pairs": "Парный трейдинг",
}
FAMILIES = tuple(LABELS)
WARMUP = 60
_WINDOWS = (5, 10, 15, 20, 30, 45, 60)
_REBALANCE = (1, 3, 5, 7, 14, 21)
_THRESHOLDS = (0, 100, 300, 500, 1000)
_SIZES = (1000, 1500, 2000, 2500, 3000, 3500, 4000)
_NAME = re.compile(r"[A-Z][A-Z0-9]{0,11}")


def _names(assets):
    if isinstance(assets, (str, bytes)):
        raise ValueError("DIRECTOR_ASSETS")
    try:
        names = tuple(assets)
    except TypeError as error:
        raise ValueError("DIRECTOR_ASSETS") from error
    if (
        not 2 <= len(names) <= 12
        or any(type(a) is not str or not _NAME.fullmatch(a) for a in names)
        or len(names) != len(set(names))
    ):
        raise ValueError("DIRECTOR_ASSETS")
    return tuple(sorted(names))


def _grammar(family, names):
    if type(family) is not str or family not in FAMILIES:
        raise ValueError("DIRECTOR_FAMILY")
    if family == "pairs":
        pairs = tuple(a + "/" + b for a, b in combinations(names, 2))
        return (
            (family,),
            pairs,
            _WINDOWS,
            (10, 15, 20, 25, 30),
            (0, 2, 5, 8),
            (3, 5, 10, 15, 20, 30),
            _SIZES,
        )
    capacity = len(names) if names is not None else 12
    common = ((family,), _WINDOWS, _REBALANCE)
    if family == "strength":
        counts = tuple(range(1, min(3, capacity // 2) + 1))
        return (*common, counts, _THRESHOLDS, _SIZES)
    counts = tuple(range(1, min(4, capacity) + 1))
    return (*common, counts, _THRESHOLDS, (5, 10, 20, 40, 60), _SIZES[:4])


def spawn(rng, family, assets):
    return [rng.choice(values) for values in _grammar(family, _names(assets))]


def validate(gene, assets):
    _check(gene, _names(assets))


def _check(gene, names):
    if type(gene) not in (tuple, list) or not gene:
        raise ValueError("DIRECTOR_GENE")
    options = _grammar(gene[0], names)
    if len(gene) != len(options):
        raise ValueError("DIRECTOR_GENE")
    for value, values in zip(gene, options, strict=True):
        if type(value) is not type(values[0]) or value not in values:
            raise ValueError("DIRECTOR_GENE")


def child(rng, left, right, assets):
    """Cross at an internal boundary, then introduce a new allele."""
    names = _names(assets)
    _check(left, names)
    _check(right, names)
    if left[0] != right[0]:
        raise ValueError("DIRECTOR_CROSS_FAMILY")
    if rng.randrange(2):
        left, right = right, left
    cut = rng.randrange(2, len(left))
    mixed = [*left[:cut], *right[cut:]]
    changes = []
    for i, values in enumerate(_grammar(left[0], names)):
        alternatives = [v for v in values if v not in (left[i], right[i])]
        if alternatives:
            changes.append((i, alternatives))
    index, options = rng.choice(changes)
    mixed[index] = rng.choice(options)
    return mixed


def _number(x):
    return f"{x:g}".replace(".", ",")


def describe(gene):
    """Render saved parameters without depending on a particular data snapshot."""
    if type(gene) not in (list, tuple) or len(gene) < 2:
        raise ValueError("DIRECTOR_GENE")
    if gene[0] == "pairs":
        if type(gene[1]) is not str or gene[1].count("/") != 1:
            raise ValueError("DIRECTOR_GENE")
        validate(gene, gene[1].split("/"))
        _, pair, window, entry, exit_at, days, size = gene
        return (
            f"Пара {pair} · логарифм отношения цен за {window} дн. "
            f"При отклонении от среднего на {_number(entry / 10)} σ "
            f"купить отставший актив и продать опередивший по {size // 100}% каждый. "
            f"Выход при возврате к {_number(exit_at / 10)} σ или через {days} дн."
        )
    _check(gene, None)
    family, window, period, count, hurdle, *parameters = gene
    label = f"{LABELS[family]} · доходность за {window} дн., шаг {period} дн. "
    if family == "strength":
        return (
            label + f"Купить лидеров и продать отстающих при разрыве свыше "
            f"{hurdle // 100} п. п. На каждой стороне по {count} поз., "
            f"бюджет стороны {parameters[0] // 100}%."
        )
    ma, size = parameters
    return (
        label + f"До {count} лидеров по {size // 100}% при доходности "
        f"выше {hurdle // 100}% и цене выше средней за {ma} дн. Остаток в деньгах."
    )


def _series(history, names):
    """Validate one synchronized daily grid and count uninterrupted trading days."""
    prices, runs, grid = {}, {}, []
    for a in names:
        rows = history[a]
        if not isinstance(rows, (list, tuple)) or (
            a != names[0] and len(rows) != len(grid)
        ):
            raise ValueError("DIRECTOR_GRID")
        sequence, lengths = [], []
        length = 0
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError("DIRECTOR_BAR")
            stamp = row.get("time_utc")
            if a == names[0]:
                if (
                    type(stamp) is not str
                    or len(stamp) != 20
                    or not stamp.endswith("T00:00:00Z")
                ):
                    raise ValueError("DIRECTOR_GRID")
                day = date.fromisoformat(stamp[:10])
                if not i:
                    first = day.toordinal()
                if day.isoformat() != stamp[:10] or day.toordinal() != first + i:
                    raise ValueError("DIRECTOR_GRID")
                grid.append(stamp)
            elif stamp != grid[i]:
                raise ValueError("DIRECTOR_GRID")
            value, active = row.get("close"), row.get("tradable")
            if type(value) not in (str, float, int) or active not in ("true", "false"):
                raise ValueError("DIRECTOR_BAR")
            try:
                price = float(value)
            except (ValueError, OverflowError) as error:
                raise ValueError("DIRECTOR_PRICE") from error
            if not 1e-12 <= price <= 1e16:
                raise ValueError("DIRECTOR_PRICE")
            length = length + 1 if active == "true" else 0
            sequence.append(price)
            lengths.append(length)
        prices[a], runs[a] = sequence, lengths
    return prices, runs, len(grid)


def _ranked(gene, prices, runs, out, begin, end):
    family, n, step, count, hurdle, *parameters = gene
    spread = family == "strength"
    required = n + 1 if spread else max(n + 1, parameters[0])
    book = {}
    for i in range(begin, end):
        if (i - begin) % step == 0:
            book = {}
            ranks = []
            for a, p in prices.items():
                if runs[a][i] < required:
                    continue
                gain = 10000 * (p[i] - p[i - n]) / p[i - n]
                if not spread:
                    ma = parameters[0]
                    if gain <= hurdle or p[i] <= fsum(p[i - ma + 1 : i + 1]) / ma:
                        continue
                ranks.append((gain, a))
            ranks.sort(key=lambda item: (-item[0], item[1]))
            if not spread:
                book = {a: parameters[1] for _, a in ranks[:count]}
            elif (
                len(ranks) >= 2 * count
                and ranks[count - 1][0] - ranks[-count][0] > hurdle
            ):
                weight = parameters[0] // count
                book = {a: weight for _, a in ranks[:count]}
                book.update({a: -weight for _, a in ranks[-count:]})
        elif any(not runs[a][i] for a in book):
            # A partial strength basket would break the long/short symmetry.
            book = {} if spread else {a: v for a, v in book.items() if runs[a][i]}
        for a, weight in book.items():
            out[a][i] = weight


def _pairs(gene, prices, runs, out, begin, end):
    _, pair, n, entry, exit_at, limit, size = gene
    a, b = pair.split("/")
    ratios = [log(x / y) for x, y in zip(prices[a], prices[b], strict=True)]
    side = opened = 0
    for i in range(begin, end):
        if min(runs[a][i], runs[b][i]) < n + 1:
            side = 0
            continue
        # Exclude the signal bar from its own reference distribution.
        sample = ratios[i - n : i]
        mean = fsum(sample) / n
        sigma = sqrt(fsum((x - mean) ** 2 for x in sample) / n)
        if sigma <= 1e-12:
            side = 0
            continue
        z = (ratios[i] - mean) / sigma
        if side:
            if side * z >= -exit_at / 10 or i - opened >= limit:
                side = 0
        elif abs(z) >= entry / 10:
            side = -1 if z > 0 else 1
            opened = i
        out[a][i] = side * size
        out[b][i] = -side * size


def targets(history, gene, *, start):
    """Targets at close t, for the caller to execute at close t+1 or later."""
    if not isinstance(history, dict):
        raise ValueError("DIRECTOR_HISTORY")
    names = _names(history)
    _check(gene, names)
    prices, runs, end = _series(history, names)
    if type(start) is not int or not 0 <= start <= end:
        raise ValueError("DIRECTOR_START")
    out = {a: [0] * end for a in names}
    compute = _pairs if gene[0] == "pairs" else _ranked
    compute(gene, prices, runs, out, max(WARMUP, start), end)
    return out
