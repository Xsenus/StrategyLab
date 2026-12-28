"""Reproducible regime-aware rolling research. Independent of registered validation."""

import argparse
import calendar
import json
from collections import Counter
from pathlib import Path
import sys

from dataset import bounded_bytes, publish, require_id, _release_parents
from evolution import DEFAULT_SEED, FEE, STRESS, WARMUP, MODULES, inputs, audited
from history import default_root
from intraday_genes import optimize, utility
from intraday_market import FRAMES, SYMBOLS, load, months, sync
from intraday_regimes import LABELS as REGIMES
from intraday_signals import Signals
from language_lab import locked
from portfolio import INITIAL, simulate
from search_checkpoint import compact
from strategy_catalog import LABELS
from verify_research import verify
from vision import replace, sha

ASSETS = tuple(pair.split("/")[0] for pair in SYMBOLS)
SCHEMA = "intraday-islands-v1"
LIMIT = 1024 * 1024
FOLDS = 3
PINNED = MODULES + (
    "intraday",
    "intraday_genes",
    "intraday_market",
    "intraday_regimes",
    "intraday_signals",
    "vision",
    "dataset",
)


def shift(month, offset):
    year, m = map(int, month.split("-"))
    year, m = divmod(year * 12 + m - 1 + offset, 12)
    return f"{year:04d}-{m + 1:02d}"


def plan(symbol, frame, through, snapshot, seed, population, generations, islands):
    if (
        frame not in FRAMES
        or any(type(x) is not int for x in (seed, population, generations, islands))
        or not 0 <= seed <= 2147483647
        or not 4 <= population <= 8
        or not 2 <= generations <= 6
        or not 2 <= islands <= 3
    ):
        raise ValueError("INTRADAY_SETTINGS")
    months(symbol, through, through)
    train = 8 if frame == "1d" else 3
    start = shift(through, 1 - FOLDS - train)
    months(symbol, start, through)
    return dict(
        schema=SCHEMA,
        symbol=symbol,
        frame=frame,
        start=start,
        through=through,
        trainMonths=train,
        testMonths=FOLDS,
        snapshot=require_id(snapshot),
        seed=seed,
        population=population,
        generations=generations,
        islands=islands,
        warmup=WARMUP,
        feeBps=FEE,
        stressBps=STRESS,
        code={
            name: sha(
                Path(__file__)
                .with_name(name + ".py")
                .read_bytes()
                .replace(b"\r\n", b"\n")
            )
            for name in PINNED
        },
    )


def select(train, config, index):
    signals = Signals(train)
    choice = optimize(
        signals.score,
        config["seed"] + index,
        config["population"],
        config["generations"],
        config["islands"],
    )
    # Reconcile both selected candidates at both cost levels with the independent ledger.
    for name, key in (("winner", "score"), ("randomWinner", "randomScore")):
        weights = signals.target(*choice[name])
        base, stress = (
            audited(signals.prices, signals.tradable, weights, WARMUP, fee)
            for fee in (FEE, STRESS)
        )
        actual = utility(
            dict(
                netPct=base["net_pct"],
                stressPct=stress["net_pct"],
                ddPct=base["max_dd_pct"],
                cycles=base["cycles"],
            )
        )
        if abs(actual - choice[key]) > 1e-7:
            raise ArithmeticError("INTRADAY_SCORE_MISMATCH")
    return choice, signals


def summarize_states(states, ledger):
    counts = Counter(states)
    previous = INITIAL
    contribution = dict.fromkeys(REGIMES, 0.0)
    for state, row in zip(states, ledger, strict=True):
        contribution[state] += 100 * (row["equity"] - previous) / INITIAL
        previous = row["equity"]
    return {s: dict(bars=counts[s], contributionPp=contribution[s]) for s in REGIMES}


def assess(train_signals, test, selection):
    cut = len(train_signals.bars)
    signals = Signals(train_signals.bars + test)
    if signals.states[:cut] != train_signals.states:
        raise ArithmeticError("INTRADAY_FUTURE_STATE")
    # Mark interval i-1 -> i with information available at close i-1.
    states = signals.states[cut - 1 : -1]
    prices, tradable = inputs(signals.bars[cut - 1 :])
    arms = {}
    winner = selection["winner"]
    for name, gene in (
        ("genetic", winner),
        ("unfiltered", [*winner[:2], "all"]),
        ("random", selection["randomWinner"]),
        ("hold", None),
    ):
        if gene:
            weights = signals.target(*gene)
            if weights[:cut] != train_signals.target(*gene):
                raise ArithmeticError("INTRADAY_FUTURE_SIGNAL")
            weights = weights[cut - 1 :]
        else:
            weights = [1] * len(prices)
        base, ledger = simulate(prices, weights, tradable, 1, FEE)
        verify(prices, weights, tradable, 1, FEE, base, ledger)
        stress = audited(prices, tradable, weights, 1, STRESS)
        arms[name] = dict(
            netPct=base["net_pct"],
            stressPct=stress["net_pct"],
            ddPct=base["max_dd_pct"],
            cycles=base["cycles"],
            fills=base["fills"],
            byRegime=summarize_states(states, ledger),
        )
    # Compact lossless timeline, one key per test interval, in UTC order.
    return dict(
        results=arms,
        lastState=signals.states[-1],
        timeline="".join(str(list(REGIMES).index(s)) for s in states),
        switches=sum(a != b for a, b in zip(states, states[1:])),
    )


def walk(bars, config):
    grid = months(config["symbol"], config["start"], config["through"])
    offsets = [0]
    for month in grid:
        days = calendar.monthrange(*map(int, month.split("-")))[1]
        offsets.append(offsets[-1] + days * 1440 // FRAMES[config["frame"]])
    if len(bars) != offsets[-1] or any(
        bars[i]["time_utc"] != m + "-01T00:00:00Z"
        for i, m in zip(offsets[:-1], grid, strict=True)
    ):
        raise ValueError("INTRADAY_GRID")
    folds = []
    for i in range(FOLDS):
        j = i + config["trainMonths"]
        train = bars[offsets[i] : offsets[j]]
        choice, signals = select(train, config, i)
        test = bars[offsets[j] : offsets[j + 1]]
        folds.append(
            dict(
                trainStart=grid[i],
                month=grid[j],
                trainBars=len(train),
                testBars=len(test),
                blockedBars=sum(b["tradable"] != "true" for b in test),
                selection=choice,
                **assess(signals, test, choice),
            )
        )
    return folds


def evaluate(root, config):
    bars = load(root, config["symbol"], config["snapshot"], config["frame"])
    folds = walk(bars, config)
    summary = {}
    for name in folds[0]["results"]:
        results = [f["results"][name] for f in folds]
        summary[name] = dict(
            meanPct=sum(m["netPct"] for m in results) / FOLDS,
            stressMeanPct=sum(m["stressPct"] for m in results) / FOLDS,
            worstDdPct=max(m["ddPct"] for m in results),
            winsVsHold=sum(
                f["results"][name]["netPct"] > f["results"]["hold"]["netPct"]
                for f in folds
            ),
            cycles=sum(m["cycles"] for m in results),
        )
    return dict(
        plan=config,
        labels=LABELS,
        regimes=REGIMES,
        timelineKeys=list(REGIMES),
        folds=folds,
        summary=summary,
        calendar=dict(
            bars=len(bars),
            missingMinutes=sum(b["missing_minutes"] for b in bars),
            irregularMinutes=sum(b["irregular_minutes"] for b in bars),
            inactiveMinutes=sum(b["inactive_minutes"] for b in bars),
            blockedBars=sum(b["tradable"] != "true" for b in bars),
        ),
    )


def run(
    root,
    symbol,
    frame,
    through="2026-11",
    seed=DEFAULT_SEED,
    population=5,
    generations=3,
    islands=2,
    *,
    refresh=False,
):
    config = plan(
        symbol, frame, through, "0" * 64, seed, population, generations, islands
    )
    folder = root / "intraday"
    asset = symbol.split("/")[0]
    lock = folder / "locks" / asset
    _release_parents(lock / "writer.lock", create=True)
    with locked(lock):
        config["snapshot"] = sync(
            root, symbol, config["start"], through, refresh=refresh
        )
        raw = compact(config)
        publish(folder / "plans" / sha(raw), {"plan.json": raw})
        report = evaluate(root, config)
        data = compact(report)
        if len(data) > LIMIT:
            raise ValueError("INTRADAY_REPORT_SIZE")
        digest = sha(data)
        publish(folder / "studies" / digest, {"report.json": data})
        pointer = folder / "latest" / f"{asset}-{frame}-{through}"
        _release_parents(pointer, create=True)
        replace(pointer, digest.encode("ascii"))
        return digest, report


def replay(root, digest):
    folder = root / "intraday"
    data = bounded_bytes(
        folder / "studies" / require_id(digest) / "report.json",
        LIMIT,
        "INTRADAY_REPORT_SIZE",
    )
    if sha(data) != digest:
        raise ValueError("INTRADAY_DIGEST")
    saved = json.loads(data)["plan"]
    config = plan(
        *(
            saved[k]
            for k in (
                "symbol",
                "frame",
                "through",
                "snapshot",
                "seed",
                "population",
                "generations",
                "islands",
            )
        )
    )
    raw = compact(config)
    if raw != compact(saved) or raw != bounded_bytes(
        folder / "plans" / sha(raw) / "plan.json", 4096, "INTRADAY_PLAN_SIZE"
    ):
        raise ValueError("INTRADAY_PLAN_MISMATCH")
    result = evaluate(root, config)
    if compact(result) != data:
        raise ValueError("INTRADAY_REPLAY")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="mode", required=True)
    parser = modes.add_parser("run", allow_abbrev=False)
    parser.add_argument("--asset", choices=ASSETS, required=True)
    parser.add_argument("--frame", choices=FRAMES, required=True)
    parser.add_argument("--through", default="2026-11")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--population", type=int, default=5)
    parser.add_argument("--generations", type=int, default=3)
    parser.add_argument("--islands", type=int, default=2)
    parser.add_argument("--refresh", action="store_true")
    modes.add_parser("verify").add_argument("sha256")
    args = cli.parse_args(argv)
    try:
        root = args.root or default_root()
        if args.mode == "verify":
            replay(root, args.sha256)
            print("INTRADAY_VERIFIED", args.sha256)
        else:
            digest, report = run(
                root,
                args.asset + "/USDT",
                args.frame,
                args.through,
                args.seed,
                args.population,
                args.generations,
                args.islands,
                refresh=args.refresh,
            )
            print(json.dumps(dict(digest=digest, summary=report["summary"])))
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RecursionError,
    ) as exc:
        print("INTRADAY_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
