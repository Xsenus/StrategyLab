"""Daily development windows for independent multi-asset hypotheses."""

from statistics import mean
import director_nsga as nsga
import director_rules as rules
from fleet_basket import initial, step
from search_checkpoint import compact
from vision import sha

WINDOWS = (
    ("early", "2018-07-01", "2020-01-01", "2020-07-01"),
    ("early", "2019-01-01", "2020-07-01", "2021-01-01"),
    ("recent", "2026-01-01", "2026-09-01", "2026-12-01"),
    ("recent", "2026-01-01", "2026-12-01", None),
)
ASSETS = sorted("BTC ETH BNB LTC XRP ADA TRX".split())


def identity(gene):
    return sha(compact(gene))


def day(bar):
    return bar["time_utc"][:10]


def tape(history):
    assets = sorted(history)
    dates = [row["time_utc"] for row in history[assets[0]]]
    if not dates or any(
        [r["time_utc"] for r in rows] != dates for rows in history.values()
    ):
        raise ValueError("DIRECTOR_GRID")
    return [
        (
            {a: float(history[a][i]["close"]) for a in assets},
            {a: history[a][i]["tradable"] == "true" for a in assets},
        )
        for i in range(len(dates))
    ]


def test_path(prices, start, orders, cost=1):
    """Mark final inventory. No purchase or sale on the final close."""
    account = initial(sorted(orders))
    nav = [account["equity"]]
    for i in range(start, len(prices)):
        step(
            account,
            *prices[i],
            {a: path[i - 1] for a, path in orders.items()},
            minutes=1440,
            fee=10 * cost,
            slip=5 * cost,
            mark_only=i == len(prices) - 1,
        )
        nav.append(account["equity"])
    # Four consecutive, roughly equal holding periods. The worst one is the
    # stability objective. Empty accounts cannot outrank two completed cycles.
    edges = [(len(nav) - 1) * k // 4 for k in range(5)]
    returns = [
        100 * (nav[j] / nav[i] - 1) if nav[i] else -100.0
        for i, j in zip(edges, edges[1:])
    ]
    return dict(
        netPct=100 * (nav[-1] / nav[0] - 1),
        ddPct=account["ddPct"],
        stability=min(returns),
        cycles=account["cycles"],
        fills=account["fills"],
        fees=account["feePaid"],
        slip=account["slipPaid"],
        borrow=account["borrowPaid"],
        insolvent=account["insolvent"],
    )


def evaluate(history, prices, start, gene):
    orders = rules.targets(history, gene, start=start - 1)
    stats = test_path(prices, start, orders)
    stats["stressPct"] = test_path(prices, start, orders, 2)["netPct"]
    return stats


def benchmark(history, prices, start):
    size = 10000 // len(history)
    return test_path(prices, start, {a: [size] * len(prices) for a in history})


def annual(rows):
    """Independent BTC/USD control, never pooled with Binance USDT accounts."""
    output = []
    for year in sorted({day(b)[:4] for b in rows}):
        start = max(60, next(i for i, b in enumerate(rows) if day(b).startswith(year)))
        last = max(i for i, b in enumerate(rows) if day(b).startswith(year))
        if start + 4 > last:
            continue
        data = {"BTC": rows[start - 60 : last + 1]}
        prices = tape(data)
        closes = [p["BTC"] for p, _ in prices]
        targets = [
            10000 if i >= 59 and x > mean(closes[i - 59 : i + 1]) else 0
            for i, x in enumerate(closes)
        ]
        output.append(
            dict(
                first=day(rows[start]),
                last=day(rows[last]),
                year=year,
                trend=test_path(prices, 60, dict(BTC=targets)),
                hold=benchmark(data, prices, 60),
            )
        )
    return output


def eligible(metrics):
    return (
        metrics["cycles"] >= 2
        and metrics["ddPct"] <= 30
        and min(metrics["stressPct"], metrics["netPct"]) > 0
    )


def priority(row, objective):
    m = row["metrics"]
    quality = {
        "costs": m["stressPct"],
        "stability": m["stability"],
        "risk": -m["ddPct"],
    }
    return (eligible(m), quality[objective], m["stressPct"], m["netPct"], -row["id"])


def candidates(result, objective):
    ids = set(result["front"])
    front = sorted(
        [r for r in result["trials"] if r["id"] in ids],
        key=lambda r: priority(r, objective),
        reverse=True,
    )
    return [
        dict(
            **r,
            name=rules.describe(r["gene"]),
            key=identity(r["gene"]),
            eligible=eligible(r["metrics"]),
        )
        for r in front
    ]


def window(segments, config, index):
    group, begin, split, end = WINDOWS[index]
    history = {
        a: [
            row
            for row in segments[group][a]
            if day(row) >= begin and (not end or day(row) < end)
        ]
        for a in ASSETS
    }
    train = {a: [b for b in rows if day(b) < split] for a, rows in history.items()}
    cut = len(train["BTC"])
    if (
        cut <= rules.WARMUP + 5
        or day(train["BTC"][0]) != begin
        or (end and (len(history["BTC"]) <= cut or day(history["BTC"][cut]) != split))
    ):
        raise ValueError("DIRECTOR_WINDOW")
    prices = tape(train)

    def measure(gene):
        return evaluate(train, prices, rules.WARMUP + 1, gene)

    result = nsga.search(
        ASSETS,
        measure,
        config["seed"] + index,
        config["population"],
        config["generations"],
    )
    front = candidates(result, config["objective"])
    winner = next((r for r in front if r["eligible"]), None)
    test = None
    if end:
        # The test rows only enter after selection, with an empty account.
        full = tape(history)
        metrics = evaluate(history, full, cut, winner["gene"]) if winner else None
        test = dict(
            first=split,
            last=day(history["BTC"][-1]),
            strategy=metrics,
            equal=benchmark(history, full, cut),
        )
    output = dict(
        first=begin,
        last=day(train["BTC"][-1]),
        result=result,
        front=front,
        winner=winner,
        test=test,
    )
    return output


def study(data, config):
    windows = [window(data, config, i) for i in range(len(WINDOWS))]
    tests = [w["test"] for w in windows if w["test"]]
    traded = [t["strategy"] for t in tests if t["strategy"] and t["strategy"]["fills"]]
    trials = [t for w in windows for t in w["result"]["trials"]]
    summary = dict(
        trials=len(trials),
        front=len(windows[-1]["front"]),
        passed=sum(r["eligible"] for r in windows[-1]["front"]),
        active=len(traded),
        profitable=sum(m["netPct"] > 0 for m in traded),
        robust=sum(m["stressPct"] > 0 for m in traded),
        idle=sum(t["metrics"]["cycles"] < 2 for t in trials),
        fragile=sum(
            t["metrics"]["netPct"] > 0 and t["metrics"]["stressPct"] <= 0
            for t in trials
        ),
        losses=sum(t["metrics"]["netPct"] <= 0 for t in trials),
        highRisk=sum(t["metrics"]["ddPct"] > 30 for t in trials),
    )
    coverage = {
        k: dict(
            assets=sorted(seg),
            first=day(next(iter(seg.values()))[0]),
            last=day(next(iter(seg.values()))[-1]),
            bars=sum(len(rows) for rows in seg.values()),
        )
        for k, seg in data.items()
    }
    return dict(
        summary=summary,
        coverage=coverage,
        cycles=annual(data["cycles"]["BTC"]),
        windows=windows,
    )
