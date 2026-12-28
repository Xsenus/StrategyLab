"""Genetic search on completed USD-M hours. The caller owns the data cutoff."""

import random

import numpy as np

HOURS = 12
FIRST = 180
BLOCK = 360
SPACE = {
    "side": (-1, 1),
    "style": ("trend", "bounce"),
    "lookback": (12, 24, 48, 96, 168),
    "threshold": (0.2, 0.45, 0.7, 1.0, 1.3),
    "model": ("cat", "light", "mean", "off"),
    "probability": (0.48, 0.50, 0.52, 0.55, 0.60),
    "stop": (1.0, 1.5, 2.0, 3.0, 4.0),
    "take": (1.5, 2.0, 3.0, 4.0, 6.0, 8.0),
    "trail": (0.0, 1.5, 2.0, 3.0, 4.0),
    "hold": tuple(range(1, HOURS + 1)),
}


def _series(bars):
    keys = ("time", "open", "high", "low", "close", "volume")
    t, *prices = (np.asarray(bars[k]) for k in keys)
    if (
        t.ndim != 1
        or t.dtype.kind not in "iu"
        or t.size == 0
        or t[0] % 3600
        or not np.all(np.diff(t) == 3600)
        or any(
            x.shape != t.shape or x.dtype.kind not in "iuf" or not np.isfinite(x).all()
            for x in prices
        )
    ):
        raise ValueError("EVOLUTION_HOURS")
    o, h, low, c, v = (x.astype(float, copy=False) for x in prices)
    if (
        (low <= 0).any()
        or (v < 0).any()
        or (low > np.minimum(o, c)).any()
        or (h < np.maximum(o, c)).any()
    ):
        raise ValueError("EVOLUTION_BARS")
    indices = np.flatnonzero(t % (3600 * HOURS) == 0).astype(np.int64)
    i = indices[(indices >= max(SPACE["lookback"])) & (indices + HOURS <= t.size)]
    if len(i) <= FIRST:
        raise ValueError("EVOLUTION_WARMUP")
    return i, o, h, low, c, v


def _prepare(bars, predict, seed):
    if type(seed) is not int or seed < 0:
        raise ValueError("EVOLUTION_SEED")
    i, o, h, low, c, v = _series(bars)
    # Every feature ends at i-1, before the open at which the simulator enters.
    prev = i[:, None] - np.arange(24, 0, -1)
    tr = np.maximum(h[prev], c[prev - 1]) - np.minimum(low[prev], c[prev - 1])
    atr = tr.mean(axis=1)
    traded = (atr > 0) & (v[i - 1] > 0)
    last = c[i - 1]
    atr = np.maximum(atr, 1e-8 * last)
    momentum = {n: (last - o[i - n]) / (atr * np.sqrt(n)) for n in SPACE["lookback"]}
    recent = (last - o[i - 3]) / atr
    activity = v[prev[:, -6:]].sum(axis=1) / np.maximum(v[prev].sum(axis=1), 1e-12)
    x = np.column_stack(
        [*momentum.values(), recent, atr / last, activity, tr[:, -1] / atr]
    )
    if not np.isfinite(x).all():
        raise ValueError("EVOLUTION_FEATURE")
    span = slice(FIRST, None)
    forecasts = {}
    folds = []
    if predict is not None:
        # Non-overlapping direction labels, purged expanding fits and calibration
        # in team_ml. The same probability stream serves the whole population.
        y = (c[i + HOURS - 1] > o[i]).astype(np.int32)
        result = predict(x, y, first=FIRST, block=BLOCK, seed=seed % (2**31))
        folds = result.get("folds", [])
        for model in ("cat", "light", "mean"):
            p = np.asarray(result[model], dtype=float)
            if p.shape != y.shape or not np.all((p[span] >= 0) & (p[span] <= 1)):
                raise ValueError("EVOLUTION_FORECAST")
            forecasts[model] = p[span]
    return dict(
        indices=i[span],
        atr=atr[span],
        recent=recent[span],
        momentum={n: a[span] for n, a in momentum.items()},
        traded=traded[span],
        forecasts=forecasts,
        folds=len(folds),
        fitted=sum(f["mode"] == "models" for f in folds),
    )


def _signals(data, gene):
    side = gene["side"]
    strength = side * data["momentum"][gene["lookback"]]
    if gene["style"] == "trend":
        mask = strength >= gene["threshold"]
    else:
        mask = (strength <= -gene["threshold"]) & (side * data["recent"] > 0)
    if gene["model"] == "off":
        p = np.ones(len(mask))
    else:
        up = data["forecasts"][gene["model"]]
        p = up if side == 1 else 1 - up
    return dict(
        indices=data["indices"],
        mask=mask & data["traded"] & (p >= gene["probability"]),
        atr=data["atr"],
        probability=p,
    )


def evaluate(bars, gene, simulate, predict, seed):
    """Rebuild all signals for one frozen gene without running any executions."""
    if not isinstance(gene, dict) or gene.keys() != SPACE.keys():
        raise ValueError("EVOLUTION_GENE")
    for k, options in SPACE.items():
        if k == "probability" and gene["model"] == "off":
            options = (0.0,)
        if type(gene[k]) is not type(options[0]) or gene[k] not in options:
            raise ValueError("EVOLUTION_GENE")
    if gene["model"] != "off" and predict is None:
        raise ValueError("EVOLUTION_MODEL")
    return _signals(
        _prepare(bars, None if gene["model"] == "off" else predict, seed), gene
    )


def _curve(net, adverse):
    if not (
        np.isfinite(net).all()
        and (net >= -1).all()
        and ((adverse >= 0) & (adverse <= 1)).all()
    ):
        raise ValueError("EVOLUTION_RETURN")
    equity = np.cumprod(1 + net)
    before = np.r_[1.0, equity[:-1]]
    trough = np.minimum(equity, before * (1 - adverse))
    peak = np.maximum.accumulate(before)
    return float((equity[-1] - 1) * 100), float((1 - trough / peak).max() * 100)


def _assess(bars, data, gene, simulate):
    mask = _signals(data, gene)["mask"]
    # Ex post execution check only. Entry-hour volume is unknown at signal time.
    mask &= np.asarray(bars["volume"])[data["indices"]] > 0
    count = int(mask.sum())
    args = (
        bars,
        data["indices"][mask],
        data["atr"][mask],
        gene["side"],
        gene["stop"],
        gene["take"],
        gene["trail"],
        gene["hold"],
    )

    def scenario(cost):
        net = np.zeros(len(mask))
        adverse = np.zeros(len(mask))
        if count:
            values = simulate(*args, cost=cost)
            for key, out in (("net", net), ("adverse", adverse)):
                if np.shape(values[key]) != (count,):
                    raise ValueError("EVOLUTION_COUNT")
                out[mask] = values[key]
        return net, *_curve(net, adverse)

    net, total, dd = scenario(1)
    _, stress, stress_dd = scenario(2)
    thirds = [float((np.prod(1 + p) - 1) * 100) for p in np.array_split(net, 3)]
    shortage = max(0, max(12, (len(mask) + 59) // 60) - count)
    decay = max(0, thirds[0] - thirds[-1])
    score = (
        0.35 * total
        + 0.65 * stress
        + 0.4 * min(thirds)
        - 0.5 * dd
        - 0.35 * stress_dd
        - 0.5 * decay
        - 1.5 * shortage
    )
    if not np.isfinite(score):
        raise ValueError("EVOLUTION_SCORE")
    return dict(
        score=float(score),
        trades=count,
        wins=int((net > 0).sum()),
        netPct=total,
        drawdownPct=dd,
        stressPct=stress,
        stressDrawdownPct=stress_dd,
        periodsPct=thirds,
    )


def _offspring(rng, elites, j):
    if not elites or j % 8 == 0:
        gene = {k: rng.choice(opts) for k, opts in SPACE.items()}
        if not elites:
            # Start with both sides and both styles for each probability source.
            gene["model"] = SPACE["model"][j % 4]
            gene["side"] = SPACE["side"][(j // 4) % 2]
            gene["style"] = SPACE["style"][(j // 8) % 2]
    else:
        parents = rng.sample(elites, 2)
        gene = {k: rng.choice(parents)[k] for k in SPACE}
        for k in rng.sample(list(SPACE), rng.randint(1, 3)):
            gene[k] = rng.choice([v for v in SPACE[k] if v != gene[k]])
    if gene["model"] == "off":
        gene["probability"] = 0.0
    elif gene["probability"] == 0:
        gene["probability"] = rng.choice(SPACE["probability"])
    return gene


def evolve(bars, simulate, predict, seed, *, population=32, generations=4):
    """Return a training candidate, even if none of the genes is profitable."""
    if (
        type(population) is not int
        or not 4 <= population <= 512
        or type(generations) is not int
        or not 1 <= generations <= 32
        or predict is None
    ):
        raise ValueError("EVOLUTION_CONFIG")
    data = _prepare(bars, predict, seed)
    rng = random.Random(seed)
    elites, history, ranked = [], [], []
    seen = set()
    for generation in range(1, generations + 1):
        for j in range(population):
            for _ in range(256):
                gene = _offspring(rng, elites, j)
                key = tuple(gene.values())
                if key not in seen:
                    break
            else:
                raise ValueError("EVOLUTION_DUPLICATES")
            seen.add(key)
            ranked.append((gene, _assess(bars, data, gene, simulate)))
        ranked.sort(key=lambda r: (-r[1]["score"], tuple(r[0].values())))
        elites = [g for g, _ in ranked[: max(2, population // 4)]]
        winner, train = ranked[0]
        history.append(
            dict(
                generation=generation,
                trials=len(seen),
                side=winner["side"],
                model=winner["model"],
                **{
                    k: train[k]
                    for k in ("score", "trades", "netPct", "drawdownPct", "stressPct")
                },
            )
        )
    return dict(
        winner=winner,
        trials=len(seen),
        history=history,
        train=train,
        folds=data["folds"],
        fitted=data["fitted"],
    )
