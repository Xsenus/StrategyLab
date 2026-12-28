"""Walk-forward spot strategy portfolios with explicit sizing, fees and slippage."""

import argparse
import calendar
import json
from pathlib import Path
import sys

import intraday
from capital_execution import simulate
from capital_genes import NO_FILL_PENALTY, SPACE, optimize, size_targets, utility
from capital_mix import combine, fit
from dataset import bounded_bytes, publish, require_id, _release_parents
from evolution import DEFAULT_SEED, WARMUP
from history import default_root
from intraday_market import FRAMES, load, months, sync
from intraday_regimes import LABELS as REGIMES
from intraday_signals import Signals
from language_lab import locked
from portfolio import INITIAL
from search_checkpoint import compact
from strategy_catalog import LABELS
from vision import replace, sha

SCHEMA = "capital-regimes-v1"
SLIP = 5
LIMIT = 2 * 1024 * 1024
EXTRA = ("capital", "capital_genes", "capital_execution", "capital_mix")


def plan(
    symbol, frame, through, snapshot, seed, population, generations, islands, slip_bps
):
    if type(slip_bps) is not int or not 0 <= slip_bps <= 100:
        raise ValueError("CAPITAL_SLIP")
    config = intraday.plan(
        symbol, frame, through, snapshot, seed, population, generations, islands
    )
    config.update(
        schema=SCHEMA,
        slipBps=slip_bps,
        stressSlipBps=2 * slip_bps,
        noFillPenalty=NO_FILL_PENALTY,
        searchSpace=SPACE,
        shortlist=10,
        initial=INITIAL,
    )
    for name in EXTRA:
        config["code"][name] = sha(
            Path(__file__).with_name(name + ".py").read_bytes().replace(b"\r\n", b"\n")
        )
    return config


def sized(signals, candidate, start):
    raw = signals.target(*candidate[:3])
    return size_targets(
        signals.prices, signals.tradable, raw, *candidate[3:], start=start
    )


def simulate_costs(prices, tradable, targets, first, config, *, audit=False):
    base, rows = simulate(
        prices,
        tradable,
        targets,
        first,
        config["feeBps"],
        config["slipBps"],
        audit=audit,
    )
    stress, _ = simulate(
        prices,
        tradable,
        targets,
        first,
        config["stressBps"],
        config["stressSlipBps"],
        audit=audit,
    )
    return dict(**base, stressPct=stress["netPct"]), rows


def members(allocation):
    return list(
        dict.fromkeys(
            tuple(member["candidate"])
            for state in REGIMES
            for member in allocation[state]["members"]
        )
    )


def select(train, config, index):
    """Train every rule and every regime sleeve strictly before the test month."""
    signals = Signals(train)

    def score(targets, audit=False):
        result, _ = simulate_costs(
            signals.prices, signals.tradable, targets, WARMUP, config, audit=audit
        )
        return {
            k: result[k] for k in ("netPct", "stressPct", "cycles", "ddPct", "fills")
        }

    def evaluate(*candidate):
        return score(sized(signals, candidate, WARMUP - 1))

    choice = optimize(
        evaluate,
        config["seed"] + index,
        config["population"],
        config["generations"],
        config["islands"],
    )
    pool = choice.pop("candidates")
    choice["noFillCount"] = sum(r["metrics"]["fills"] == 0 for r in pool)
    choice["randomNoFillCount"] = sum(
        r["metrics"]["fills"] == 0 for r in choice["randomCandidates"]
    )
    # Only the shortlist needs cached sizing vectors. Cap memory independently
    # of the population size. The gates are applied to the decision at i.
    cache = {}

    def specialize(candidate, state):
        key = tuple(candidate)
        if key not in cache:
            cache[key] = sized(signals, key, WARMUP - 1)
        return [
            weight if label == state else 0
            for weight, label in zip(cache[key], signals.states, strict=True)
        ]

    allocation = fit(
        pool,
        lambda gene, state: score(specialize(gene, state)),
        limit=config["shortlist"],
    )
    for name, key in (("winner", "score"), ("randomWinner", "randomScore")):
        actual = score(sized(signals, choice[name], WARMUP - 1), audit=True)
        if abs(utility(actual) - choice[key]) > 1e-7:
            raise ArithmeticError("CAPITAL_SCORE_MISMATCH")
    for state, block in allocation.items():
        for member in block["members"]:
            actual = score(specialize(member["candidate"], state), audit=True)
            if actual != member["metrics"]:
                raise ArithmeticError("CAPITAL_MEMBER_MISMATCH")
    return choice, allocation, signals


def decisions(training, test, choice, allocation):
    # Indicators keep their training history. Exposure, trailing stops and cash
    # reset at the boundary. The first decision precedes the first test close.
    cut = len(training.bars)
    signals = Signals(training.bars + test)
    if signals.states[:cut] != training.states:
        raise ArithmeticError("CAPITAL_FUTURE_REGIME")
    targets = {}
    for gene in (choice["winner"], choice["randomWinner"], *members(allocation)):
        key = tuple(gene)
        if key in targets:
            continue
        if signals.target(*key[:3])[:cut] != training.target(*key[:3]):
            raise ArithmeticError("CAPITAL_FUTURE_SIGNAL")
        targets[key] = sized(signals, key, cut - 1)[cut - 1 :]
    states = signals.states[cut - 1 :]
    primary = tuple(choice["winner"])
    # Keep the same gap resets as the winner. Only disable risk controls.
    fixed = sized(signals, (*primary[:3], 10000, 0, 0), cut - 1)[cut - 1 :]
    arms = dict(
        portfolio=combine(allocation, states, targets),
        genetic=targets[primary],
        fixed=fixed,
        random=targets[tuple(choice["randomWinner"])],
        hold=[10000] * len(states),
    )
    return signals.prices[cut - 1 :], signals.tradable[cut - 1 :], states, arms


def assess(training, test, choice, allocation, config):
    prices, tradable, states, arms = decisions(training, test, choice, allocation)
    results = {}
    day = 1440 // FRAMES[config["frame"]]
    for name, weights in arms.items():
        m, rows = simulate_costs(prices, tradable, weights, 1, config, audit=True)
        clean, _ = simulate(
            prices, tradable, weights, 1, config["feeBps"], 0, audit=True
        )
        m.update(
            noSlipPct=clean["netPct"],
            byRegime=intraday.summarize_states(states[:-1], rows),
            dailyPct=[0.0]
            + [100 * (row["equity"] / INITIAL - 1) for row in rows[day - 1 :: day]],
        )
        if (
            abs(sum(x["contributionPp"] for x in m["byRegime"].values()) - m["netPct"])
            > 1e-7
        ):
            raise ArithmeticError("CAPITAL_ATTRIBUTION")
        results[name] = m
    return dict(
        results=results,
        lastState=states[-1],
        noAllocation=not members(allocation),
        switches=sum(a != b for a, b in zip(states[:-1], states[1:-1])),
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
        raise ValueError("CAPITAL_GRID")
    folds = []
    for i in range(config["testMonths"]):
        j = i + config["trainMonths"]
        train = bars[offsets[i] : offsets[j]]
        choice, allocation, signals = select(train, config, i)
        test = bars[offsets[j] : offsets[j + 1]]
        folds.append(
            dict(
                trainStart=grid[i],
                month=grid[j],
                trainBars=len(train),
                testBars=len(test),
                blockedBars=sum(b["tradable"] != "true" for b in test),
                selection=choice,
                allocation=allocation,
                **assess(signals, test, choice, allocation, config),
            )
        )
    return folds


def evaluate(root, config):
    bars = load(root, config["symbol"], config["snapshot"], config["frame"])
    folds = walk(bars, config)
    summary = {}
    for name in folds[0]["results"]:
        rows = [f["results"][name] for f in folds]
        summary[name] = dict(
            meanPct=sum(m["netPct"] for m in rows) / len(rows),
            stressMeanPct=sum(m["stressPct"] for m in rows) / len(rows),
            noSlipMeanPct=sum(m["noSlipPct"] for m in rows) / len(rows),
            worstDdPct=max(m["ddPct"] for m in rows),
            idleMonths=sum(m["fills"] == 0 for m in rows),
            fills=sum(m["fills"] for m in rows),
            cycles=sum(m["cycles"] for m in rows),
            feePaid=sum(m["feePaid"] for m in rows),
            slipPaid=sum(m["slipPaid"] for m in rows),
        )
    return dict(
        plan=config,
        labels=LABELS,
        regimes=REGIMES,
        folds=folds,
        summary=summary,
        calendar=dict(
            bars=len(bars), blockedBars=sum(b["tradable"] != "true" for b in bars)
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
    slip_bps=SLIP,
    refresh=False,
):
    config = plan(
        symbol,
        frame,
        through,
        "0" * 64,
        seed,
        population,
        generations,
        islands,
        slip_bps,
    )
    folder = root / "capital"
    asset = symbol.split("/")[0]
    lock = root / "intraday" / "locks" / asset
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
            raise ValueError("CAPITAL_REPORT_SIZE")
        digest = sha(data)
        publish(folder / "studies" / digest, {"report.json": data})
        pointer = folder / "latest" / f"{asset}-{frame}-{through}-s{slip_bps}"
        _release_parents(pointer, create=True)
        replace(pointer, digest.encode("ascii"))
        return digest, report


def replay(root, digest):
    folder = root / "capital"
    data = bounded_bytes(
        folder / "studies" / require_id(digest) / "report.json",
        LIMIT,
        "CAPITAL_REPORT_SIZE",
    )
    if sha(data) != digest:
        raise ValueError("CAPITAL_DIGEST")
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
                "slipBps",
            )
        )
    )
    raw = compact(config)
    if raw != compact(saved) or raw != bounded_bytes(
        folder / "plans" / sha(raw) / "plan.json", 4096, "CAPITAL_PLAN_SIZE"
    ):
        raise ValueError("CAPITAL_PLAN_MISMATCH")
    result = evaluate(root, config)
    if compact(result) != data:
        raise ValueError("CAPITAL_REPLAY")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="mode", required=True)
    parser = modes.add_parser("run", allow_abbrev=False)
    parser.add_argument("--asset", choices=intraday.ASSETS, required=True)
    parser.add_argument("--frame", choices=FRAMES, required=True)
    parser.add_argument("--through", default="2026-11")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--population", type=int, default=5)
    parser.add_argument("--generations", type=int, default=3)
    parser.add_argument("--islands", type=int, default=2)
    parser.add_argument("--slip-bps", type=int, default=SLIP)
    parser.add_argument("--refresh", action="store_true")
    modes.add_parser("verify").add_argument("sha256")
    args = cli.parse_args(argv)
    try:
        root = args.root or default_root()
        if args.mode == "verify":
            replay(root, args.sha256)
            print("CAPITAL_VERIFIED", args.sha256)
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
                slip_bps=args.slip_bps,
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
        print("CAPITAL_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
