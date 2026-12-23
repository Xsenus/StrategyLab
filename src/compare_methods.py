"""Paired, exploratory development experiment. No scheduler, database or downloads."""

import argparse
import json
import multiprocessing
import platform
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from time import perf_counter_ns

import numpy as np
import pandas as pd

from dataset import ROOT, publish, read_dataset, require_id
from indicators import COMBOS, strategy
from research import (
    BUDGET, TRAIN_END, calibration, candidate, checked_replay, review, select_candidates,
)
from search import compact, replay
from vision import SYMBOLS, DataError, sha

PLAN = ROOT / "protocol/methods-v1.json"
PLAN_SHA = "6b461a08fbfa25582d9260c5336415f6cb6edcd0fa2c7e544c11d5a1baeadac2"
ARMS = ("researcher", "planned")


def protocol():
    raw = PLAN.read_bytes()
    if sha(raw) != PLAN_SHA:
        raise DataError("METHODS_PROTOCOL_CHANGED")
    plan = json.loads(raw)
    if plan["slotsPerArmPerSeed"] != BUDGET:
        raise DataError("METHODS_BUDGET_CHANGED")
    return plan


def environment():
    modules = (
        "compare_methods", "research", "agents_lab", "indicators", "lab",
        "portfolio", "verify_research", "search", "qt_reference", "lean_sma",
        "dataset", "vision",
    )
    return dict(
        python=platform.python_version(), numpy=np.__version__, pandas=pd.__version__,
        source={m: sha((ROOT / "src" / (m + ".py")).read_bytes()) for m in modules},
    )


def nominate(history, plan):
    """Freeze both lists before seeing any diagnostic bars. No feedback between arms."""
    if any(len(history[s]) != TRAIN_END for s in SYMBOLS):
        raise DataError("METHODS_TRAINING_WINDOW")
    pool = [candidate(s, f, n) for s in SYMBOLS for f in COMBOS for n in range(5, 121)]
    by_id = {p["id"]: p for p in pool}
    proposals = {arm: [] for arm in ARMS}
    costs = {arm: 0 for arm in ARMS}
    training_log, prior = [], set()
    for seed, grid in zip(plan["seeds"], plan["planned"], strict=True):
        started = perf_counter_ns()
        training = calibration(history, replay, seed, lambda _: None)
        excluded = {r["id"] for r in training}
        used = excluded | prior
        available = [p for p in pool if p["id"] not in used]
        picks, online = select_candidates(available, training, seed)
        if not online:
            raise DataError("METHODS_MODEL_UNAVAILABLE")
        model = [p for p in picks if p["arm"] == "researcher"]
        if len(model) != BUDGET or len(grid) != BUDGET:
            raise DataError("METHODS_UNBALANCED")
        for p in model:
            proposals["researcher"].append(dict(
                **by_id[p["id"]], seed=seed, prediction=p["prediction"],
            ))
            prior.add(p["id"])
        training_log.append(dict(
            seed=seed, rows=len(training), digest=sha(compact(training)),
            reserved=[p["id"] for p in picks if p["arm"] == "baseline"],
        ))
        costs["researcher"] += perf_counter_ns() - started

        started = perf_counter_ns()
        for key in grid:
            if key not in by_id or key in excluded:
                raise DataError("METHODS_GRID_INELIGIBLE")
            proposals["planned"].append(dict(**by_id[key], seed=seed, prediction=None))
        costs["planned"] += perf_counter_ns() - started
    return proposals, training_log, costs


def run_case(bars, targets, fee):
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]
    return checked_replay(replay, prices, targets, tradable, TRAIN_END, fee)


def evaluate(idea, bars, benchmarks):
    weights = strategy(bars, idea["family"], idea["period"])
    hold, costly = benchmarks
    base = run_case(bars, weights, 10)
    stress = run_case(bars, weights, 20)
    late = run_case(bars, [0] + weights[:-1], 10)
    metrics, ledger, _, daily = base
    delta = daily - hold[3]
    row = dict(
        **idea, edge=float(delta.mean() * 10000), net=metrics["net_pct"],
        dd=metrics["max_dd_pct"], cycles=metrics["cycles"], holdDD=hold[0]["max_dd_pct"],
        stress=float((stress[3] - costly[3]).mean() * 10000),
        late=float((late[3] - hold[3]).mean() * 10000),
    )
    audit = review(row, delta * 10000, idea["seed"])
    if audit.get("nDays") != 366:
        raise DataError("METHODS_CRITIC_UNAVAILABLE")
    actions = Counter(r["action"] for r in ledger)
    return dict(
        **row, critic=audit, buys=actions["BUY"], blocked=actions["BLOCKED"],
        executable=actions["BUY"] > 0 and not actions["BLOCKED"],
        # The final MARK never executes its target.
        targets=sha(bytes(r["signal"] for r in ledger[:-1])),
        ledgers=[sha(compact(r[1])) for r in (base, stress, late)],
    )


def trial(root, version, reverse):
    plan = protocol()
    runtime = environment()
    series = read_dataset(root, version, validation=False)
    history = {s: series[s][:TRAIN_END] for s in SYMBOLS}
    proposals, training, selection_ns = nominate(history, plan)

    started = perf_counter_ns()
    hold = {
        s: [run_case(bars, [1] * len(bars), fee) for fee in (10, 20)]
        for s, bars in series.items()
    }
    benchmark_ns = perf_counter_ns() - started
    evidence = dict(
        environment=runtime, dataset=version, protocol=PLAN_SHA, training=training,
        benchmarks={s: [sha(compact(v[1])) for v in group] for s, group in hold.items()},
    )
    checks_ns = {}
    for arm in ARMS[::-1] if reverse else ARMS:
        started = perf_counter_ns()
        order = proposals[arm][::-1] if reverse else proposals[arm]
        rows = [evaluate(p, series[p["symbol"]], hold[p["symbol"]]) for p in order]
        evidence[arm] = rows[::-1] if reverse else rows
        checks_ns[arm] = perf_counter_ns() - started
    return evidence, dict(selectionNs=selection_ns, benchmarkNs=benchmark_ns, checksNs=checks_ns)


def meaning(row):
    return row["symbol"], tuple(sorted(row["family"].split("-and-"))), row["period"]


def summarize(rows, repeat, slots):
    if len(rows) != slots or len(repeat) != slots:
        raise DataError("METHODS_UNBALANCED")
    keys = set()
    executable_keys = set()
    signals = set()
    for r in rows:
        key = meaning(r)
        keys.add(key)
        if r["executable"]:
            executable_keys.add(key)
        signals.add((r["symbol"], r["targets"]))
    reproducible = sum(compact(a) == compact(b) for a, b in zip(rows, repeat, strict=True))
    executable = sum(r["executable"] for r in rows)
    return dict(
        slots=slots, checks=slots * 3, duplicates=slots - len(keys),
        repeatedSignals=slots - len(signals), noBuys=sum(r["buys"] == 0 for r in rows),
        blockedIdeas=sum(r["blocked"] > 0 for r in rows),
        executable=executable, executableShare=executable / slots,
        uniqueExecutable=len(executable_keys),
        reproducible=reproducible, reproducibleShare=reproducible / slots,
        verdicts=dict(Counter(r["critic"]["verdict"] for r in rows)),
    )


def compare(first, repeat):
    plan = protocol()
    slots = BUDGET * len(plan["seeds"])
    summary = {a: summarize(first[a], repeat[a], slots) for a in ARMS}
    overlap = set.intersection(*({meaning(r) for r in first[a]} for a in ARMS))
    matches = compact(first) == compact(repeat)
    return dict(
        schema="methods-result-v1", scope=plan["scope"], paidCalls=0,
        status="REPRODUCED" if matches else "BLOCKED",
        overlap=len(overlap), arms=summary,
        primarySha256=sha(compact(first)), repeatSha256=sha(compact(repeat)),
    )


def experiment(root, version, output):
    # Independent interpreters avoid carrying models, caches or bars into the repeat.
    trials, clocks = [], []
    for reverse in (False, True):
        with ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")
        ) as worker:
            evidence, timings = worker.submit(trial, root, version, reverse).result()
        trials.append(evidence)
        clocks.append(timings)
    result = compare(*trials)
    report = compact(dict(**result, timings=clocks, dataset=version, protocol=PLAN_SHA))
    directory = output / sha(report)
    publish(directory, {
        "summary.json": report, "primary.json": compact(trials[0]),
        "repeat.json": compact(trials[1]),
    })
    return result, directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--dataset", required=True, help="Pinned development SHA-256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result, directory = experiment(args.root, require_id(args.dataset), args.output)
    except (ValueError, KeyError, OSError, ImportError, ArithmeticError, RuntimeError) as error:
        print("BLOCKED", error, file=sys.stderr)
        return 2
    print(result["status"], directory)
    return 0 if result["status"] == "REPRODUCED" else 2


if __name__ == "__main__":
    sys.exit(main())
