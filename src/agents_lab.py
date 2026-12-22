"""Offline proposal and critique models. Inputs are development data only."""

import math
import re
from numbers import Real

import numpy as np

INDICATORS = ("sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout")
META = {"id", "symbol", "family", "period"}
MONTHS_2020 = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _rng(seed):
    if type(seed) is not int or not 0 <= seed < 2**128:
        raise ValueError("INVALID_SEED")
    return np.random.Generator(np.random.PCG64(seed))


def _identity(row):
    if (
        not isinstance(row, dict)
        or not META.issubset(row)
        or not isinstance(row["id"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", row["id"])
        or row["symbol"] not in ("BTC/USDT", "ETH/USDT")
        or not isinstance(row["family"], str)
        or type(row["period"]) is not int
        or not 5 <= row["period"] <= 120
    ):
        raise ValueError("INVALID_IDEA")
    parts = row["family"].split("-and-")
    if (
        len(parts) not in (1, 2)
        or len(set(parts)) != len(parts)
        or any(name not in INDICATORS for name in parts)
    ):
        raise ValueError("INVALID_FAMILY")
    return row["symbol"], frozenset(parts), row["period"]


def _check_metrics(row, *, include_net=False):
    for name in ("edge", "stress", "late", "dd", "holdDD") + (
        ("net",) if include_net else ()
    ):
        value = row.get(name)
        if (
            isinstance(value, bool)
            or not isinstance(value, Real)
            or not abs(value) <= 1e12
        ):
            raise ValueError("INVALID_METRICS")
    if (
        type(row.get("cycles")) is not int
        or row["cycles"] < 0
        or not 0 <= row["dd"] <= 100
        or not 0 <= row["holdDD"] <= 100
    ):
        raise ValueError("INVALID_METRICS")


def _features(row):
    """Fixed encoding. Neither prices nor previous test verdicts enter the features."""
    parts = row["family"].split("-and-")
    flags = [int(name in parts) for name in INDICATORS]
    pair = 1 if row["symbol"] == "BTC/USDT" else -1
    window = 2 * math.log(row["period"] / 5) / math.log(120 / 5) - 1
    return [
        pair,
        window,
        window**2,
        len(parts) - 1,
        *flags,
        *(pair * x for x in flags),
        *(window * x for x in flags),
    ]


def _ridge(training, candidates):
    x = np.array([_features(r) for r in training])
    y = np.array(
        [min(r["edge"], r["stress"], r["late"]) for r in training], dtype=float
    )
    center = x.mean(axis=0)
    x -= center
    beta = np.linalg.solve(x.T @ x + 4 * np.eye(x.shape[1]), x.T @ (y - y.mean()))
    query = np.array([_features(r) for r in candidates])
    return np.round(y.mean() + (query - center) @ beta, 8).tolist()


def _diverse(ordered, budget):
    """Prefer new pairs and rules, breaking ties in the supplied ranking order."""
    ranked = list(ordered)
    result, pairs, rules = [], set(), set()
    for _ in range(budget):

        def novelty(row):
            new_rule = frozenset(row["family"].split("-and-")) not in rules
            return int(new_rule) + int(row["symbol"] not in pairs), new_rule

        choice = max(ranked, key=novelty)
        result.append(choice)
        ranked.remove(choice)
        pairs.add(choice["symbol"])
        rules.add(frozenset(choice["family"].split("-and-")))
    return result


def propose(pool, training, seed, budget):
    """Fit to 2019, returning equally many model picks and blind controls."""
    rng = _rng(seed)
    if type(budget) is not int or not 1 <= budget <= 80 or len(pool) < budget * 2:
        raise ValueError("INVALID_BUDGET")
    if len(training) < 4:
        raise ValueError("INSUFFICIENT_TRAINING")
    seen, keys = set(), set()
    for row in [*pool, *training]:
        key = _identity(row)
        if row["id"] in seen or key in keys:
            raise ValueError("DUPLICATE_IDEA")
        seen.add(row["id"])
        keys.add(key)
    if any(set(row) != META for row in pool):
        raise ValueError("UNEXPECTED_CANDIDATE_DATA")
    for row in training:
        _check_metrics(row)

    # Reserve the control arm before inspecting model scores. Random order also
    # resolves equal predictions without favoring alphabetical identifiers.
    ordered = sorted(pool, key=lambda r: r["id"])
    shuffled = [ordered[i] for i in rng.permutation(len(ordered))]
    controls = _diverse(shuffled, budget)
    reserved = {r["id"] for r in controls}
    candidates = [r for r in shuffled if r["id"] not in reserved]
    estimates = _ridge(sorted(training, key=lambda r: r["id"]), candidates)
    scores = {r["id"]: y for r, y in zip(candidates, estimates)}
    picks = _diverse(sorted(candidates, key=lambda r: -scores[r["id"]]), budget)

    proposals = []
    for row in picks + controls:
        value = scores.get(row["id"])
        hypothesis = (
            "Два сигнала могут отсечь ложные входы."
            if "-and-" in row["family"]
            else "Движение цены может продолжиться."
        )
        basis = (
            "Случайный контроль без прогноза."
            if value is None
            else f"Прогноз минимума по трём сценариям {value:+.2f} б.п. в день."
        )
        proposals.append(
            dict(
                id=row["id"],
                arm="baseline" if value is None else "researcher",
                prediction=value,
                rationale=f"{hypothesis} {basis}",
            )
        )
    return proposals


def _regimes(delta):
    """Exact two-means fit on monthly volatility, independent of return signs."""
    blocks = np.split(delta, np.cumsum(MONTHS_2020)[:-1])
    vol = np.round([x.std() for x in blocks], 8)
    # Maximizing between-group dispersion minimizes within-group squared loss.
    best, quiet = 0.0, None
    for threshold in sorted(set(vol))[:-1]:
        low = vol <= threshold
        score = low.sum() * (~low).sum() * (vol[low].mean() - vol[~low].mean()) ** 2
        if score > best:
            best, quiet = score, low
    if quiet is None or min(quiet.sum(), (~quiet).sum()) < 3:
        return None, None
    mask = np.repeat(quiet, MONTHS_2020)
    return float(delta[mask].mean()), float(delta[~mask].mean())


def _lower(delta, rng):
    """50th smallest of 999 circular block bootstrap means (14-day blocks)."""
    n = len(delta)
    full, tail = divmod(n, 14)
    prefix = np.cumsum(np.r_[0.0, delta, delta[:14]])
    idx = rng.integers(n, size=(999, full + 1))
    starts, end = idx[:, :full], idx[:, -1]
    sums = (prefix[starts + 14] - prefix[starts]).sum(axis=1)
    sums += prefix[end + tail] - prefix[end]
    return float(np.sort(sums / n)[49])


def critique(row, daily, seed):
    """Diagnose one calendar year independently of the arm, rank and forecast."""
    rng = _rng(seed)
    _identity(row)
    _check_metrics(row, include_net=True)
    values = np.asarray(daily)
    if (
        values.ndim != 1
        or values.size > 366
        or values.dtype.kind not in "iuf"
        or not (np.abs(values.astype(float)) <= 1e12).all()
    ):
        raise ValueError("INVALID_DAILY")
    delta = values.astype(float)
    metrics = dict(
        nDays=len(delta),
        nCycles=row["cycles"],
        lowerBps=None,
        quietBps=None,
        volatileBps=None,
    )
    if len(delta) < 366:
        return dict(
            verdict="INSUFFICIENT",
            reasons=["Нужен полный 2020 год, 366 дней."],
            **metrics,
        )
    if not math.isclose(float(delta.mean()), row["edge"], abs_tol=1e-6, rel_tol=0):
        raise ValueError("EDGE_MISMATCH")

    low, high = _regimes(delta)
    lower = _lower(delta, rng)
    metrics.update(lowerBps=lower, quietBps=low, volatileBps=high)
    failures, doubts = [], []
    if row["net"] <= 0:
        failures.append("После издержек нет положительной доходности.")
    if row["edge"] <= 0:
        failures.append("Средняя дневная разница с удержанием не положительна.")
    if row["stress"] <= 0:
        failures.append("Двойные издержки не оставляют преимущества.")
    if row["late"] <= 0:
        failures.append("Дополнительный день задержки не оставляет преимущества.")
    if row["dd"] > row["holdDD"]:
        failures.append("Просадка глубже, чем у удержания.")
    if low is None:
        doubts.append("Не удалось выделить два режима хотя бы по три месяца.")
    elif min(low, high) <= 0:
        failures.append("Преимущество не сохраняется в обоих режимах изменчивости.")
    if lower <= 0:
        doubts.append("В нижних 5% блочных повторов преимущество неустойчиво.")
    if row["cycles"] < 10:
        doubts.insert(0, "Меньше 10 полных циклов за год.")
    if row["cycles"] < 10 or (doubts and not failures):
        verdict = "INSUFFICIENT"
    elif failures:
        verdict = "REJECT"
    else:
        verdict = "INVESTIGATE"
        doubts.append(
            "Преимущество сохраняется в стрессах и обоих режимах. Нужна независимая проверка."
        )
    return dict(verdict=verdict, reasons=failures + doubts, **metrics)
