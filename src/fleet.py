"""Multimarket research. Public prices only. No broker or validation job access."""

import argparse
import calendar
import json
from math import isfinite
from pathlib import Path
import sys

import fleet_basket as basket
import fleet_budget as budget
import fleet_rules as rules
import intraday_market as market
from dataset import bounded_bytes, publish, require_id, _release_parents
from history import default_root
from intraday_regimes import LABELS
from language_lab import locked
from search_checkpoint import compact
from vision import replace, sha

ASSETS = tuple(symbol.split("/")[0] for symbol in market.SYMBOLS)
DEFAULT_ASSETS = ("BNB", "BTC", "DOGE", "ETH", "SOL", "XRP")
FRAMES = {k: v for k, v in market.FRAMES.items() if v < 1440}
MONTHS = tuple(f"2026-{m:02d}" for m in range(6, 12))
SCHEMA = "fleet-walk-v1"
LIMIT = 3 * 1024 * 1024
PINNED = (
    "fleet",
    "fleet_rules",
    "fleet_budget",
    "fleet_basket",
    "intraday_market",
    "intraday_regimes",
    "search_checkpoint",
    "vision",
    "dataset",
)
FEE = 10
SLIP = 5
INITIAL = 10000.0


def code_hash(module):
    return sha(
        Path(__file__).with_name(module + ".py").read_bytes().replace(b"\r\n", b"\n")
    )


def validate(assets, frame, seed, trials):
    if (
        type(assets) not in (list, tuple)
        or not 2 <= len(assets) <= len(ASSETS)
        or any(type(a) is not str or a not in ASSETS for a in assets)
        or len(set(assets)) != len(assets)
        or type(frame) is not str
        or frame not in FRAMES
        or type(seed) is not int
        or not 0 <= seed <= 2147483647
        or type(trials) is not int
        or not budget.MIN_TRIALS <= trials <= budget.MAX_TRIALS
    ):
        raise ValueError("FLEET_INPUT")
    return sorted(assets)


def plan(assets, frame, seed, trials, snapshots):
    names = validate(assets, frame, seed, trials)
    if not isinstance(snapshots, dict) or set(names) != set(snapshots):
        raise ValueError("FLEET_INPUT")
    return dict(
        schema=SCHEMA,
        assets=names,
        frame=frame,
        seed=seed,
        trials=trials,
        months=list(MONTHS),
        trainMonths=3,
        feeBps=FEE,
        slipBps=SLIP,
        initial=INITIAL,
        warmup=rules.WARMUP,
        snapshots={a: require_id(snapshots[a]) for a in names},
        code={name: code_hash(name) for name in PINNED},
    )


def series(bars):
    return [float(b["close"]) for b in bars], [b["tradable"] == "true" for b in bars]


def train(history, config, index):
    names = config["assets"]
    minutes = FRAMES[config["frame"]]
    features = {a: rules.Features(history[a]) for a in names}
    values = {a: series(history[a]) for a in names}

    def score(asset, gene):
        targets = features[asset].targets(gene, start=rules.WARMUP)
        normal, stress = (
            basket.screen(
                *values[asset],
                targets,
                rules.WARMUP + 1,
                minutes=minutes,
                fee=FEE * k,
                slip=SLIP * k,
            )
            for k in (1, 2)
        )
        return dict(
            netPct=normal["netPct"],
            stressPct=stress["netPct"],
            ddPct=normal["ddPct"],
            fills=normal["fills"],
            cycles=normal["cycles"],
        )

    result = budget.search(names, score, config["seed"] + index, config["trials"])
    merit = {}
    diagnostic = {}
    for asset, row in result["winners"].items():
        m = row["metrics"]
        merit[asset] = m["stressPct"] / (1 + m["ddPct"]) if row["eligible"] else 0.0
        row["rule"] = rules.describe(row["gene"])
    for asset, row in result["leaders"].items():
        m = row["metrics"]
        # Separate paper control. Observe even a rejected rule without ever
        # admitting it to the selected portfolio or giving it real money.
        diagnostic[asset] = min(4, m["cycles"]) / (
            1 + m["ddPct"] + max(0, -m["stressPct"])
        )
        row["rule"] = rules.describe(row["gene"])
    allocation = basket.allocate({a: values[a][0] for a in names}, merit)
    return dict(
        trainStart=MONTHS[index],
        trainEnd=MONTHS[index + 2],
        allocation=allocation,
        observation=basket.allocate({a: values[a][0] for a in names}, diagnostic),
        **result,
    )


def equal_weights(assets):
    return {a: 10000 // len(assets) for a in assets}


def signals(history, model, start):
    """Reset positions after warm-up. Compute only from past and current closes."""
    orders, observation, states = {}, {}, {}
    for a in sorted(history):
        features = rules.Features(history[a])
        row = model["winners"][a]
        bps = model["allocation"]["weightsBps"][a]
        if (
            type(bps) is not int
            or not 0 <= bps <= 10000
            or (bps and not row["eligible"])
        ):
            raise ValueError("FLEET_WEIGHT")
        raw = features.targets(row["gene"], start=start)
        orders[a] = [(1 if t >= 0 else -1) * (abs(t) * bps // 10000) for t in raw]
        watch = model["observation"]["weightsBps"][a]
        leader = model["leaders"][a]
        unfiltered = features.targets(leader["gene"], start=start)
        observation[a] = [
            (1 if t >= 0 else -1) * (abs(t) * watch // 10000) for t in unfiltered
        ]
        states[a] = features.states
    return orders, observation, states


def pick(mapping, index):
    return {a: values[index] for a, values in mapping.items()}


def closes(history, index):
    return (
        {a: float(rows[index]["close"]) for a, rows in history.items()},
        {a: rows[index]["tradable"] == "true" for a, rows in history.items()},
    )


def measure(account):
    net = 100 * (account["equity"] / INITIAL - 1)
    if not isfinite(net):
        raise ArithmeticError("FLEET_EQUITY")
    return dict(
        netPct=net,
        **{
            k: account[k]
            for k in (
                "ddPct",
                "fills",
                "cycles",
                "feePaid",
                "slipPaid",
                "borrowPaid",
                "insolvent",
            )
        },
    )


def assess(history, cut, model, config):
    names = config["assets"]
    minutes = FRAMES[config["frame"]]
    orders, observe, states = signals(history, model, cut - 1)
    # Recompute the boundary without access to a single test observation.
    frozen, watch, _ = signals(
        {a: rows[:cut] for a, rows in history.items()}, model, cut - 1
    )
    if pick(frozen, -1) != pick(orders, cut - 1) or pick(watch, -1) != pick(
        observe, cut - 1
    ):
        raise ArithmeticError("FLEET_FUTURE")
    accounts = {
        arm: basket.initial(names)
        for arm in ("portfolio", "stress", "observation", "equal")
    }
    benchmarks = equal_weights(names)
    daily = {arm: [0.0] for arm in accounts}
    last = len(history[names[0]]) - 1
    short_bars = {a: 0 for a in accounts}
    for i in range(cut, last + 1):
        prices, live = closes(history, i)
        decision = pick(orders, i - 1)
        for name, account in accounts.items():
            multiple = 2 if name == "stress" else 1
            basket.step(
                account,
                prices,
                live,
                benchmarks
                if name == "equal"
                else pick(observe, i - 1)
                if name == "observation"
                else decision,
                minutes=minutes,
                fee=FEE * multiple,
                slip=SLIP * multiple,
                mark_only=i == last,
            )
            if (i - cut + 1) % (1440 // minutes) == 0:
                daily[name].append(100 * (account["equity"] / INITIAL - 1))
            if i != last and any(q < 0 for q in account["positions"].values()):
                short_bars[name] += 1
    return dict(
        results={
            a: dict(**measure(account), dailyPct=daily[a], shortBars=short_bars[a])
            for a, account in accounts.items()
        },
        bars=last - cut + 1,
        lastStates=pick(states, -1),
    )


def walk(data, config):
    names = config["assets"]
    offsets = [0]
    for month in MONTHS:
        n = calendar.monthrange(*map(int, month.split("-")))[1]
        offsets.append(offsets[-1] + n * 1440 // FRAMES[config["frame"]])
    # Source loader validates the full regular grid; compare all assets before slicing.
    grid = [b["time_utc"] for b in data[names[0]]]
    if (
        len(grid) != offsets[-1]
        or any(
            grid[i] != m + "-01T00:00:00Z"
            for i, m in zip(offsets[:-1], MONTHS, strict=True)
        )
        or any([b["time_utc"] for b in data[a]] != grid for a in names[1:])
    ):
        raise ValueError("FLEET_GRID")
    folds = []
    for i in range(4):
        first, cut = offsets[i], offsets[i + 3]
        training = {a: data[a][first:cut] for a in names}
        model = train(training, config, i)
        if i == 3:
            # This separate refit has no historical test result. It is for paper only.
            return dict(
                plan=config,
                labels=rules.LABELS,
                regimes=LABELS,
                folds=folds,
                model=model,
            )
        history = {a: data[a][first : offsets[i + 4]] for a in names}
        folds.append(
            dict(
                month=MONTHS[i + 3],
                model=model,
                **assess(history, cut - first, model, config),
            )
        )


def evaluate(root, config):
    data = {
        a: market.load(root, a + "/USDT", config["snapshots"][a], config["frame"])
        for a in config["assets"]
    }
    return walk(data, config)


def run(root, assets=DEFAULT_ASSETS, frame="5m", seed=7321, trials=24):
    names = validate(assets, frame, seed, trials)
    folder = root / "fleet"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        snapshots = {}
        for a in names:
            lock = root / "intraday" / "locks" / a
            _release_parents(lock / "writer.lock", create=True)
            with locked(lock):
                snapshots[a] = market.sync(root, a + "/USDT", MONTHS[0], MONTHS[-1])
        config = plan(names, frame, seed, trials, snapshots)
        raw = compact(config)
        publish(folder / "plans" / sha(raw), {"plan.json": raw})
        report = evaluate(root, config)
        body = compact(report)
        if len(body) > LIMIT:
            raise ValueError("FLEET_SIZE")
        digest = sha(body)
        publish(folder / "studies" / digest, {"report.json": body})
        path = folder / "latest" / "-".join([*names, frame])
        _release_parents(path, create=True)
        replace(path, digest.encode("ascii"))
        return digest, report


def read(root, digest):
    folder = root / "fleet"
    raw = bounded_bytes(
        folder / "studies" / require_id(digest) / "report.json", LIMIT, "FLEET_SIZE"
    )
    if sha(raw) != digest:
        raise ValueError("FLEET_DIGEST")
    report = json.loads(raw)
    saved = report["plan"]
    conf = plan(*(saved[k] for k in ("assets", "frame", "seed", "trials", "snapshots")))
    body = compact(conf)
    if (
        body != compact(saved)
        or bounded_bytes(folder / "plans" / sha(body) / "plan.json", 8192, "FLEET_PLAN")
        != body
    ):
        raise ValueError("FLEET_VERSION")
    return report


def replay(root, digest):
    result = evaluate(root, read(root, digest)["plan"])
    if sha(compact(result)) != digest:
        raise ValueError("FLEET_REPLAY")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="mode", required=True)
    parser = modes.add_parser("run", allow_abbrev=False)
    parser.add_argument("--assets", default=",".join(DEFAULT_ASSETS))
    parser.add_argument("--frame", choices=FRAMES, default="5m")
    parser.add_argument("--seed", type=int, default=7321)
    parser.add_argument("--trials", type=int, default=24)
    modes.add_parser("verify").add_argument("digest")
    args = cli.parse_args(argv)
    try:
        root = args.root or default_root()
        if args.mode == "verify":
            replay(root, args.digest)
            print("FLEET_VERIFIED", args.digest)
        else:
            digest, report = run(
                root, args.assets.split(","), args.frame, args.seed, args.trials
            )
            print(
                json.dumps(
                    dict(
                        digest=digest,
                        weights=report["model"]["allocation"]["weightsBps"],
                    )
                )
            )
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RecursionError,
    ) as exc:
        print("FLEET_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
