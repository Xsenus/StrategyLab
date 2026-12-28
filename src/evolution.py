"""Rolling development study. No broker or access to the registered holdout."""

import argparse
from decimal import Context, Decimal, localcontext
from functools import partial
import json
from pathlib import Path
import sys

from dataset import bounded_bytes, publish, require_id, _release_parents
from evolution_folds import walk
from evolution_genes import optimize
from evolution_market import FRAMES, SYMBOLS, load, sync
from history import default_root
from language_lab import locked
from portfolio import INITIAL, simulate
from search_checkpoint import compact
from strategy_catalog import LABELS, strategy
from verify_research import verify
from vision import replace, sha

ASSETS = tuple(pair.split("/")[0] for pair in SYMBOLS)
SCHEMA = "evolution-walk-v1"
WARMUP = 130
FEE = 10
STRESS = 20
LIMIT = 1024 * 1024
DEFAULT_SEED = 7321
MODULES = (
    "evolution",
    "evolution_folds",
    "evolution_genes",
    "evolution_market",
    "indicators",
    "strategy_catalog",
    "portfolio",
    "lab",
    "qt_reference",
    "verify_research",
    "search_checkpoint",
)


def fitness(net, dd, cycles):
    # Percentage points, all candidates scored over the same trailing calendar.
    return round(net - 0.5 * dd - 5 * max(0, 4 - cycles), 8)


def training_score(prices, tradable, targets):
    """Fast screening only. Both winners must reconcile with the real ledger."""
    # Keep the unrounded cash or units between fills, just like portfolio.
    # Convert only the published balance to float. Reinvesting a float mark
    # compounds small differences over thousands of intraday trades.
    with localcontext(Context(prec=50)):
        fee = Decimal(str(FEE)) / 10_000
        balance = Decimal(str(INITIAL))
        peak = marked = INITIAL
        invested = False
        cycles = 0
        worst = 0.0
        for i in range(WARMUP, len(prices)):
            price = prices[i]
            desired = targets[i - 1]
            if i < len(prices) - 1 and tradable[i] and desired != invested:
                if desired:
                    balance = balance / (1 + fee) / Decimal(str(price))
                else:
                    notional = balance * Decimal(str(price))
                    balance = notional - notional * fee
                    cycles += 1
                invested = bool(desired)
                marked = float(balance)
            equity = marked * price if invested else marked
            peak = max(peak, equity)
            worst = max(worst, 1 - equity / peak)
    return fitness(100 * (equity / INITIAL - 1), 100 * worst, cycles)


def inputs(bars):
    return [float(b["close"]) for b in bars], [b["tradable"] == "true" for b in bars]


def audited(prices, tradable, targets, first, fee):
    metrics, rows = simulate(prices, targets, tradable, first, fee)
    verify(prices, targets, tradable, first, fee, metrics, rows)
    return metrics


def select(train, index, *, seed, population, generations):
    prices, tradable = inputs(train)

    def score(family, period):
        return training_score(prices, tradable, strategy(train, family, period))

    result = optimize(score, seed + index, population, generations)
    for key, score_name in (("winner", "score"), ("randomWinner", "randomScore")):
        weights = strategy(train, *result[key])
        m = audited(prices, tradable, weights, WARMUP, FEE)
        actual = fitness(m["net_pct"], m["max_dd_pct"], m["cycles"])
        if abs(actual - result[score_name]) > 1e-7:
            raise ArithmeticError("EVOLUTION_SCORE_MISMATCH")
    return result


def assess(train, test, selection):
    # Recreate indicator state from exactly the training slice. The decision
    # on its final bar may first execute at the first TEST close.
    bars = train + test
    cut = len(train)
    prices, tradable = inputs(bars[cut - 1 :])
    result = {}
    for arm, key in (("genetic", "winner"), ("random", "randomWinner"), ("hold", None)):
        if key:
            weights = strategy(bars, *selection[key])
            if weights[:cut] != strategy(train, *selection[key]):
                raise ValueError("EVOLUTION_FUTURE_SIGNAL")
            weights = weights[cut - 1 :]
        else:
            weights = [1] * len(prices)
        base = audited(prices, tradable, weights, 1, FEE)
        stress = audited(prices, tradable, weights, 1, STRESS)
        result[arm] = dict(
            netPct=base["net_pct"],
            ddPct=base["max_dd_pct"],
            cycles=base["cycles"],
            stressPct=stress["net_pct"],
            fills=base["fills"],
        )
    return result


def plan(symbol, frame, snapshot, seed, population, generations):
    if (
        symbol not in SYMBOLS
        or frame not in FRAMES
        or type(seed) is not int
        or not 0 <= seed <= 2147483647
        or type(population) is not int
        or not 4 <= population <= 16
        or type(generations) is not int
        or not 2 <= generations <= 6
    ):
        raise ValueError("EVOLUTION_SETTINGS")
    return dict(
        schema=SCHEMA,
        symbol=symbol,
        frame=frame,
        snapshot=require_id(snapshot),
        seed=seed,
        population=population,
        generations=generations,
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
            for name in MODULES
        },
    )


def evaluate(root, config):
    bars = load(root, config["symbol"], config["snapshot"], config["frame"])
    selector = partial(
        select,
        seed=config["seed"],
        population=config["population"],
        generations=config["generations"],
    )
    results = walk(bars, config["frame"], selector, assess)
    return dict(
        plan=config,
        labels=LABELS,
        calendar=dict(
            bars=len(bars),
            missingHours=sum(b["missing_hours"] for b in bars),
            blockedBars=sum(b["tradable"] != "true" for b in bars),
        ),
        **results,
    )


def run(
    root,
    symbol,
    frame,
    seed=DEFAULT_SEED,
    population=8,
    generations=3,
    *,
    refresh=False,
):
    plan(symbol, frame, "0" * 64, seed, population, generations)
    folder = root / "evolution"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        version = sync(root, symbol, refresh=refresh)
        config = plan(symbol, frame, version, seed, population, generations)
        # Pin the entire search including its RNG schedule before scoring.
        raw = compact(config)
        publish(folder / "plans" / sha(raw), {"plan.json": raw})
        report = evaluate(root, config)
        data = compact(report)
        if len(data) > LIMIT:
            raise ValueError("EVOLUTION_REPORT_SIZE")
        digest = sha(data)
        publish(folder / "studies" / digest, {"report.json": data})
        pointer = folder / "latest" / (symbol.split("/")[0] + "-" + frame)
        _release_parents(pointer, create=True)
        replace(pointer, digest.encode("ascii"))
        return digest, report


def replay(root, digest):
    """The caller supplies the expected digest. Never fall back to latest or fetch."""
    folder = root / "evolution"
    path = folder / "studies" / require_id(digest) / "report.json"
    data = bounded_bytes(path, LIMIT, "EVOLUTION_REPORT_SIZE")
    if sha(data) != digest:
        raise ValueError("EVOLUTION_DIGEST")
    saved = json.loads(data)["plan"]
    config = plan(
        *(
            saved[k]
            for k in (
                "symbol",
                "frame",
                "snapshot",
                "seed",
                "population",
                "generations",
            )
        )
    )
    raw = compact(config)
    if compact(saved) != raw:
        raise ValueError("EVOLUTION_VERSION")
    if (
        bounded_bytes(
            folder / "plans" / sha(raw) / "plan.json", 4096, "EVOLUTION_PLAN_SIZE"
        )
        != raw
    ):
        raise ValueError("EVOLUTION_PLAN_MISMATCH")
    result = evaluate(root, config)
    if compact(result) != data:
        raise ValueError("EVOLUTION_REPLAY")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="mode", required=True)
    for name in ("run", "matrix"):
        parser = modes.add_parser(name, allow_abbrev=False)
        if name == "run":
            parser.add_argument("--asset", choices=ASSETS, required=True)
            parser.add_argument("--frame", choices=FRAMES, required=True)
        parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
        parser.add_argument("--population", type=int, default=8)
        parser.add_argument("--generations", type=int, default=3)
        parser.add_argument("--refresh", action="store_true")
    modes.add_parser("verify").add_argument("sha256")
    args = cli.parse_args(argv)
    try:
        root = args.root or default_root()
        if args.mode == "verify":
            replay(root, args.sha256)
            print("EVOLUTION_VERIFIED", args.sha256)
            return 0
        symbols = SYMBOLS if args.mode == "matrix" else (args.asset + "/USDT",)
        frames = tuple(FRAMES) if args.mode == "matrix" else (args.frame,)
        for symbol in symbols:
            for i, frame in enumerate(frames):
                digest, report = run(
                    root,
                    symbol,
                    frame,
                    args.seed,
                    args.population,
                    args.generations,
                    refresh=args.refresh and not i,
                )
                print(
                    json.dumps(
                        dict(
                            symbol=symbol,
                            frame=frame,
                            digest=digest,
                            summary=report["summary"],
                        )
                    ),
                    flush=True,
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
        print("EVOLUTION_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
