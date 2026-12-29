"""Eight grammar-bound blends of closed hourly factors, with offline replay."""

import random
import re

import numpy as np

import language_model as lm
from search_checkpoint import compact
from vision import sha

FACTORS = {
    "T": "Тренд",
    "R": "Возврат к среднему",
    "P": "Положение в канале",
    "V": "Импульс объёма",
}
FAST = (6, 12, 24)
SLOW = (48, 96, 168)
SLOTS = tuple((k, windows) for windows in (FAST, SLOW) for k in FACTORS)
CODE = re.compile(r"([TRPV])(6|12|24|48|96|168)([+-])([TRPV])(6|12|24|48|96|168)")
CRITIC = ("keep", "reduce", "replace")


def _menu(seed):
    randomizer = random.Random(seed)
    rows, reserves = [], []
    for leader, horizons in SLOTS:
        other = SLOW if horizons == FAST else FAST
        variants = [
            f"{leader}{a}{op}{second}{b}"
            for a in horizons
            for second in FACTORS
            if second != leader
            for op in "+-"
            for b in other
        ]
        picked = randomizer.sample(variants, 9)
        rows.append(picked[:8])
        reserves.append(picked[-1])
    return rows, reserves


def _ask(role, task, options, seed, complete, replay):
    menu = "\n".join(" ".join(row) for row in options)
    prompt = lm.chat(
        role
        + " лаборатории. Выбери ровно по одному коду из каждой строки сверху вниз. Верни коды через запятую без пробелов.",
        task + "\n" + menu,
    )
    rules = [
        f"s{i} ::= " + " | ".join(lm.literal(c) for c in row)
        for i, row in enumerate(options)
    ]
    root = ' "," '.join(f"s{i}" for i in range(len(options)))
    grammar = "root ::= " + root + "\n" + "\n".join(rules) + "\n"
    defaults = [row[0] for row in options]
    mode, choices = "fallback", defaults
    if replay is not None:
        mode, choices = replay["mode"], replay["choices"]
        if (
            mode not in ("model", "fallback")
            or type(choices) is not list
            or len(choices) != len(options)
            or any(c not in row for c, row in zip(choices, options))
            or (mode == "fallback" and choices != defaults)
        ):
            raise ValueError("LEAGUE_REPLAY")
    elif complete is not None:
        try:
            raw = complete(prompt, grammar, seed)
            if type(raw) is str and len(raw) <= 256:
                parts = raw.split(",")
                if len(parts) == len(options) and all(
                    c in row for c, row in zip(parts, options)
                ):
                    mode, choices = "model", parts
        except (ValueError, OSError, TimeoutError):
            pass
    return dict(
        role=role,
        seed=seed,
        mode=mode,
        choices=choices,
        promptHash=sha(compact([prompt, grammar, seed])),
    )


def _parse(code):
    match = CODE.fullmatch(code) if type(code) is str else None
    if not match:
        raise ValueError("LEAGUE_FORMULA")
    a, m, op, b, n = match.groups()
    if a == b or (int(m) in FAST) == (int(n) in FAST):
        raise ValueError("LEAGUE_FORMULA")
    return a, int(m), op, b, int(n)


def _formula(code, weight):
    if type(weight) is not int or weight not in (65, 80):
        raise ValueError("LEAGUE_WEIGHT")
    a, m, op, b, n = _parse(code)
    label = f"{weight}% {FACTORS[a]} ({m} ч) {op} {100 - weight}% {FACTORS[b]} ({n} ч)"
    return dict(code=code, weight=weight, label=label)


def propose(complete, seed, *, replay=None):
    """Two bounded decisions. Replay checks consistency without decoding."""
    if type(seed) is not int or not 0 <= seed < 2**31 - 1:
        raise ValueError("LEAGUE_SEED")
    if replay is not None:
        if (
            type(replay) is not dict
            or type(replay.get("log")) is not list
            or len(replay["log"]) != 2
            or any(
                type(item) is not dict or not {"mode", "choices"} <= item.keys()
                for item in replay["log"]
            )
        ):
            raise ValueError("LEAGUE_REPLAY")
        old = replay["log"]
    else:
        old = [None, None]
    menu, reserve = _menu(seed)
    guide = "T тренд, R возврат к среднему, P положение в канале, V импульс объёма. Числа означают часы. "
    author = _ask(
        "Автор",
        guide + "Составь разные формулы индикаторов с быстрым и медленным факторами.",
        menu,
        seed,
        complete,
        old[0],
    )
    pairs = "\n".join(f"{a} или {b}" for a, b in zip(author["choices"], reserve))
    critic = _ask(
        "Критик",
        guide
        + "При дублировании факторов ослабь второй (reduce) либо замени всю формулу резервной (replace), иначе оставь (keep). Формулы и резерв по порядку\n"
        + pairs
        + "\nДействия",
        [CRITIC] * len(SLOTS),
        seed + 1,
        complete,
        old[1],
    )
    formulas = [
        _formula(
            reserve[i] if action == "replace" else author["choices"][i],
            80 if action == "reduce" else 65,
        )
        for i, action in enumerate(critic["choices"])
    ]
    result = dict(formulas=formulas, log=[author, critic])
    if replay is not None and compact(replay) != compact(result):
        raise ValueError("LEAGUE_REPLAY")
    return result


def _scaled(numerator, denominator):
    return np.divide(
        numerator, denominator, out=np.zeros_like(numerator), where=denominator > 0
    )


def _features(bars, indices, horizon, requested):
    # Last selected hour is i-1. Even the volatility estimate is local.
    window = indices[:, None] - np.arange(horizon, 0, -1)
    c = bars["close"][window]
    last = c[:, -1]
    result = {}
    if {"T", "V"} & requested:
        delta = c - bars["close"][window - 1]
        for key in ("T", "V"):
            if key not in requested:
                continue
            step = delta if key == "T" else delta * bars["volume"][window]
            result[key] = np.tanh(
                _scaled(step.sum(axis=1), np.sqrt((step * step).sum(axis=1)))
            )
    if "R" in requested:
        # Center each row on the last price before calculating the moments.
        # A flat series remains exactly zero even for decimal quotes like 0.1.
        diff = c - last[:, None]
        result["R"] = np.tanh(_scaled(diff.mean(axis=1), diff.std(axis=1)))
    if "P" in requested:
        high = bars["high"][window].max(axis=1)
        low = bars["low"][window].min(axis=1)
        result["P"] = _scaled((last - low) - (high - last), high - low)
    return result


def signals(bars, indices, formulas):
    """Return [formula, slot] factors, including a single incumbent rule."""
    if type(formulas) not in (list, tuple) or not 1 <= len(formulas) <= len(SLOTS):
        raise ValueError("LEAGUE_FORMULAS")
    parsed = []
    needed = {}
    for f in formulas:
        if type(f) is not dict or f != _formula(f.get("code"), f.get("weight")):
            raise ValueError("LEAGUE_FORMULA")
        a, m, op, b, n = _parse(f["code"])
        needed.setdefault(m, set()).add(a)
        needed.setdefault(n, set()).add(b)
        parsed.append((a, m, op, b, n, f["weight"] / 100))
    series = {
        key: np.asarray(bars[key], dtype=float)
        for key in ("close", "high", "low", "volume")
    }
    size = series["close"].size
    ids = np.asarray(indices)
    if (
        any(column.shape != (size,) for column in series.values())
        or ids.ndim != 1
        or ids.dtype.kind not in "iu"
        or np.any(ids < 240)
        or np.any(ids > size)
    ):
        raise ValueError("LEAGUE_SLOTS")
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        factors = {
            h: _features(series, ids.astype(np.intp), h, keys)
            for h, keys in needed.items()
        }
        out = np.stack(
            [
                w * factors[m][a] + (1 - w) * (1 if op == "+" else -1) * factors[n][b]
                for a, m, op, b, n, w in parsed
            ]
        )
    if not np.isfinite(out).all() or np.any(np.abs(out) > 1.0000001):
        raise ValueError("LEAGUE_SIGNAL")
    return np.clip(out, -1.0, 1.0)
