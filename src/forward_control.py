"""Compare evolution and its random initializer under equal training-only budgets."""

import argparse
import random
import sys
from pathlib import Path
from time import perf_counter_ns

import forward
import forward_attempts as attempts
import forward_evolution as ev
import forward_rules as rules
from dataset import publish
from search_checkpoint import compact
from vision import sha


def random_trials(asset, bars, seed):
    # Use exactly the same stratified initializer and the same first generation.
    # Later generations never inherit or mutate a selected parameter.
    rng = random.Random(seed)
    data = ev._prepare(bars, rules.predict, seed)
    rows, seen = [], {}
    for _ in range(rules.CONFIG["generations"]):
        for slot in range(rules.CONFIG["population"]):
            duplicates = []
            for _ in range(256):
                gene = ev._offspring(rng, [], slot)
                key = sha(compact([asset, gene]))
                if key not in seen:
                    break
                duplicates.append(seen[key])
            else:
                raise ValueError("EVOLUTION_DUPLICATES")
            seen[key] = len(rows) + 1
            rows.append(
                dict(
                    key=key,
                    gene=gene,
                    duplicateOf=duplicates,
                    train=ev._assess(bars, data, gene, rules.simulate),
                )
            )
    return rows


def metrics(rows):
    trials = rules.CONFIG["population"] * rules.CONFIG["generations"]
    if len(rows) != trials or len({r["key"] for r in rows}) != trials:
        raise ValueError("FORWARD_CONTROL_BUDGET")
    best = min(rows, key=attempts._rank)
    traded = sum(r["train"]["trades"] > 0 for r in rows)
    return dict(
        trials=trials,
        duplicates=sum(len(r["duplicateOf"]) for r in rows),
        executable=traded,
        executableShare=traded / trials,
        winner=best["key"],
        train=best["train"],
        trialsSha256=sha(compact(rows)),
    )


def compare_asset(root, asset, item, *, reverse):
    bars = rules.feed.load(root, asset, item["training"])
    rules.check_bars(bars, rules.CUT)
    if rules.fingerprint(bars, rules.CUT) != item["prefix"]:
        raise ValueError("FORWARD_TRAINING_CHANGED")
    seed = item["seed"]
    groups, times = {}, {}
    order = ("random", "evolution") if reverse else ("evolution", "random")
    for name in order:
        start = perf_counter_ns()
        if name == "evolution":
            context = sha(compact([asset, item["training"], seed]))
            leader, rows, _ = attempts._trials(asset, bars, seed, context)
            expected = dict(
                **leader, seed=seed, prefix=item["prefix"], training=item["training"]
            )
            if compact(expected) != compact(item):
                raise ValueError("FORWARD_CONTROL_PLAN")
            # Compare the same material for both arms, excluding L21-only bookkeeping.
            groups[name] = [
                {k: r[k] for k in ("key", "gene", "duplicateOf", "train")} for r in rows
            ]
        else:
            groups[name] = random_trials(asset, bars, seed)
        times[name] = perf_counter_ns() - start
    size = rules.CONFIG["population"]
    if compact(groups["evolution"][:size]) != compact(groups["random"][:size]):
        raise ValueError("FORWARD_CONTROL_INITIAL")
    common = {r["key"] for r in groups["evolution"]} & {
        r["key"] for r in groups["random"]
    }
    result = {name: metrics(rows) for name, rows in groups.items()}
    result.update(overlap=len(common), sharedStart=size)
    return result, times


def compare(root, digest):
    plan = attempts._plan(root, digest)
    attempts._training_only(root, plan["rows"])
    code = forward.code_hash("forward_control")
    assets = sorted(plan["rows"])
    rows, costs = {}, []
    for reverse in (False, True):
        timings = {}
        for asset in reversed(assets) if reverse else assets:
            item = plan["rows"][asset]
            result, timings[asset] = compare_asset(root, asset, item, reverse=reverse)
            if reverse and compact(rows[asset]) != compact(result):
                raise ValueError("FORWARD_CONTROL_REPEAT")
            rows[asset] = result
        costs.append(timings)
    rules.validate(plan)
    if forward.code_hash("forward_control") != code:
        raise ValueError("FORWARD_CHANGED")
    totals = {}
    for arm in ("evolution", "random"):
        stats = {
            k: sum(r[arm][k] for r in rows.values())
            for k in ("trials", "duplicates", "executable")
        }
        stats["executableShare"] = stats["executable"] / stats["trials"]
        totals[arm] = stats
    return dict(
        schema="forward-control-v1",
        scope="TRAINING_ONLY",
        plan=digest,
        code=code,
        selection=False,
        until=rules.CUT.isoformat(),
        totals=totals,
        reproduced=len(rows),
        rows=rows,
    ), costs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.destination.resolve().is_relative_to((args.root / "forward").resolve()):
            raise ValueError("FORWARD_CONTROL_DESTINATION")
        report, times = compare(args.root, args.plan)
        body = compact(report)
        pin = sha(body)
        publish(args.destination, {"report.json": body, "sha256": pin.encode()})
        print(
            compact(
                dict(
                    status="FORWARD_CONTROL_VERIFIED",
                    sha256=pin,
                    totals=report["totals"],
                    runsNs=[
                        {k: sum(v[k] for v in run.values()) for k in report["totals"]}
                        for run in times
                    ],
                )
            ).decode()
        )
    except (
        OSError,
        ArithmeticError,
        RuntimeError,
        ValueError,
        ImportError,
        LookupError,
        TypeError,
    ) as exc:
        print("FORWARD_CONTROL_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
