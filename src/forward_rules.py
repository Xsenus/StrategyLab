"""Locked training universe, out-of-sample protocol and simulated admission rules."""

from datetime import date, timedelta
from importlib.metadata import version

import numpy as np
import forward_feed as feed
import forward_evolution as evolution
from forward_exits import simulate
from fleet import code_hash
from pm_stats import _indices, assess
from search_checkpoint import compact
from team_ml import predict
from vision import sha

START = date(2024, 1, 1)
CUT = date(2026, 12, 1)
FIRST_END = date(2026, 12, 28)
CONFIG = dict(
    start=START.isoformat(),
    until=CUT.isoformat(),
    firstEnd=FIRST_END.isoformat(),
    population=48,
    generations=6,
    seed=71231,
    minTrain=36,
    minTest=6,
    trainDD=15,
    testDD=6,
    alpha=0.05,
    block=4,
    samples=4096,
    inference="adaptive-maxT-v2",
    maxAssets=5,
    equity=10000,
    circuitDD=10,
)
MODULES = (
    "forward_rules",
    "forward_feed",
    "forward_exits",
    "forward_evolution",
    "team_ml",
    "pm_stats",
)


def versions():
    return dict(
        code={name: code_hash(name) for name in MODULES},
        packages={name: version(name) for name in ("numpy", "catboost", "lightgbm")},
    )


def seconds(day):
    return (day - date(1970, 1, 1)).days * 86400


def review_window(closed):
    """Use one non-overlapping December cohort, then fully closed calendar months."""
    if closed < FIRST_END:
        raise ValueError("FORWARD_EARLY")
    end = closed.replace(day=1)
    if end < date(2027, 2, 1):
        return CUT, FIRST_END, 1
    begin = (end - timedelta(days=1)).replace(day=1)
    number = (begin.year - 2027) * 12 + begin.month + 1
    return begin, end, number


def check_bars(bars, until):
    times = bars["time"]
    if not np.array_equal(times, np.arange(seconds(START), seconds(until), 3600)):
        raise ValueError("FORWARD_BOUNDARY")


def fingerprint(bars, until):
    n = (until - START).days * 24
    keys = ("time", "open", "high", "low", "close", "volume")
    if any(len(bars[k]) < n for k in keys):
        raise ValueError("FORWARD_PREFIX")
    return sha(b"".join(np.asarray(bars[k][:n], dtype="<f8").tobytes() for k in keys))


def fit(root, pins, progress=None):
    if set(pins) != set(feed.ASSETS) or len(feed.ASSETS) != 50:
        raise ValueError("FORWARD_UNIVERSE")
    dependencies = versions()
    rows = {}
    for offset, asset in enumerate(feed.ASSETS):
        bars = feed.load(root, asset, pins[asset])
        check_bars(bars, CUT)
        seed = CONFIG["seed"] + offset
        run = evolution.evolve(
            bars,
            simulate,
            predict,
            seed,
            population=CONFIG["population"],
            generations=CONFIG["generations"],
        )
        rows[asset] = dict(
            **run,
            seed=seed,
            training=pins[asset],
            prefix=fingerprint(bars, CUT),
            key=sha(compact([asset, run["winner"]])),
        )
        if progress:
            progress(asset)
    if dependencies != versions():
        raise ValueError("FORWARD_CHANGED")
    return dict(
        schema="forward-plan-v1", config=CONFIG, rows=rows, versions=dependencies
    )


def validate(plan):
    if (
        plan["schema"] != "forward-plan-v1"
        or plan["config"] != CONFIG
        or plan["versions"] != versions()
        or set(plan["rows"]) != set(feed.ASSETS)
    ):
        raise ValueError("FORWARD_VERSION")


def simulate_period(bars, item, begin, end):
    """Evaluate the frozen rule at every scheduled slot, including zero returns."""
    gene = item["winner"]
    signals = evolution.evaluate(bars, gene, simulate, predict, item["seed"])
    i = signals["indices"]
    ts = bars["time"][i]
    span = (ts >= seconds(begin)) & (ts < seconds(end))
    times = ts[span]
    if not np.array_equal(times, np.arange(seconds(begin), seconds(end), 43200)):
        raise ValueError("FORWARD_SLOTS")
    # An entry signal cannot be filled during a full hour without trades.
    executable = signals["mask"] & (bars["volume"][i] > 0)
    mask = executable[span]
    selected = span & executable
    args = (
        bars,
        i[selected],
        signals["atr"][selected],
        gene["side"],
        gene["stop"],
        gene["take"],
        gene["trail"],
        gene["hold"],
    )
    net, stress = np.zeros(len(times)), np.zeros(len(times))
    adverse, worst = net.copy(), net.copy()
    fills = {}
    if mask.any():
        normal, costly = (simulate(*args, cost=c) for c in (1, 2))
        net[mask], adverse[mask] = normal["net"], normal["adverse"]
        stress[mask], worst[mask] = costly["net"], costly["adverse"]
        for pos, slot in enumerate(np.flatnonzero(mask)):
            fills[int(times[slot])] = {
                k: normal[k][pos].item()
                for k in ("entry", "exit", "bars", "reason", "costs", "net")
            }
    total, dd = evolution._curve(net, adverse)
    stressed, stress_dd = evolution._curve(stress, worst)
    return (
        net,
        fills,
        dict(
            slots=len(times),
            trades=len(fills),
            wins=int((net > 0).sum()),
            netPct=total,
            stressPct=stressed,
            drawdownPct=dd,
            stressDrawdownPct=stress_dd,
            costsPct=float(
                100
                * np.cumprod(np.r_[1.0, 1 + net[:-1]])[mask]
                @ np.array([f["costs"] for f in fills.values()])
            ),
            exits={
                kind: sum(f["reason"] == kind for f in fills.values())
                for kind in ("stop", "take", "time", "trail")
            },
        ),
    )


def reasons(train, test, mc, limit):
    """Every condition is mandatory. No choice is made using diagnostic rankings."""
    rules = {
        "train_count": train["trades"] >= CONFIG["minTrain"],
        "train_return": train["netPct"] > 0 and train["stressPct"] > 0,
        "train_stability": sum(n > 0 for n in train["periodsPct"]) >= 2,
        "train_risk": max(train["drawdownPct"], train["stressDrawdownPct"])
        <= CONFIG["trainDD"],
        "test_count": test["trades"] >= CONFIG["minTest"],
        "test_return": test["netPct"] > 0,
        "test_stress": test["stressPct"] > 0,
        "test_risk": max(test["drawdownPct"], test["stressDrawdownPct"])
        <= CONFIG["testDD"],
        "confidence": mc["cashValid"] and mc["pCashAdj"] <= limit,
    }
    return [name for name, ok in rules.items() if not ok]


def budget(number):
    # The smallest achievable p is 1/(n+1). Keep at least two attainable
    # levels at or below the cutoff, even as monthly alpha is spent.
    if type(number) is not int or number < 1:
        raise ValueError("FORWARD_REVIEW")
    limit = CONFIG["alpha"] / (number * (number + 1))
    return limit, max(CONFIG["samples"], int(np.ceil(2 / limit)))


def streamed_tests(net, seed, samples, block):
    """Same cash maxT as pm_stats, using two deterministic, bounded passes.

    Only the tails require higher resolution. Keep the fixed-size bootstrap
    for descriptive wealth quantiles. Never average separately corrected p's.
    """
    n, slots = net.shape
    batch = max(1, 1_000_000 // net.size)
    actual = net.mean(axis=1)

    def batches():
        rng = np.random.Generator(np.random.PCG64(seed))
        for start in range(0, samples, batch):
            ids = _indices(rng, min(batch, samples - start), slots, block)
            yield np.take(net, ids, axis=1).mean(axis=2) - actual[:, None]

    # Merge within-batch variances to avoid cancellation on nearly flat paths.
    mean, m2 = np.zeros(n), np.zeros(n)
    done = 0
    for values in batches():
        count = values.shape[1]
        delta = values.mean(axis=1) - mean
        m2 += values.var(axis=1) * count + delta**2 * done * count / (done + count)
        mean += delta * count / (done + count)
        done += count
    scale = np.sqrt(m2 / (samples - 1))
    valid = scale > 1e-14 * np.maximum(1.0, np.abs(actual))
    raw, adjusted = np.ones(n), np.ones(n)
    if valid.any():
        threshold = (actual[valid] / scale[valid] - 1e-10)[:, None]
        for values in batches():
            null = values[valid] / scale[valid, None]
            raw[valid] += (null >= threshold).sum(axis=1)
            adjusted[valid] += (null.max(axis=0) >= threshold).sum(axis=1)
        raw[valid] /= samples + 1
        adjusted[valid] /= samples + 1
    return raw, adjusted, valid


def admit(rows, number):
    limit, _ = budget(number)
    ordered = sorted(rows, key=lambda a: (-rows[a]["train"]["score"], a))
    chosen = []
    for asset in ordered:
        r = rows[asset]
        failures = reasons(r["train"], r["test"], r["statistics"], limit)
        if not failures:
            if len(chosen) < CONFIG["maxAssets"]:
                chosen.append(asset)
            else:
                failures.append("capacity")
        r["blocked"] = failures
    return chosen, limit


def review(plan, begin, end, number, load):
    rows = {}
    paths = []
    for asset in sorted(plan["rows"]):
        item = plan["rows"][asset]
        net, _, metrics = simulate_period(load(asset), item, begin, end)
        rows[asset] = dict(**item, test=metrics)
        paths.append(net)
    # Reference is idle USDT. Only the comparison to cash is used.
    net = np.stack(paths)
    _, samples = budget(number)
    stats = assess(
        net,
        np.zeros_like(paths[0]),
        seed=CONFIG["seed"] + number,
        samples=CONFIG["samples"],
        block=CONFIG["block"],
    )
    if samples > CONFIG["samples"]:
        raw, adjusted, valid = streamed_tests(
            net, stats["seed"], samples, stats["block"]
        )
        for i, row in enumerate(stats["rows"]):
            row.update(
                pCash=float(raw[i]),
                pCashAdj=float(adjusted[i]),
                cashValid=bool(valid[i]),
            )
    for asset, result in zip(rows, stats["rows"], strict=True):
        rows[asset]["statistics"] = {
            k: result[k]
            for k in (
                "pCash",
                "pCashAdj",
                "cashValid",
                "p05Pct",
                "medianPct",
                "p95Pct",
                "lossProb",
            )
        }
    assets, limit = admit(rows, number)
    return dict(
        first=begin.isoformat(),
        until=end.isoformat(),
        number=number,
        approved=assets,
        rows=rows,
        limit=limit,
        method=stats["method"],
        samples=samples,
    )
