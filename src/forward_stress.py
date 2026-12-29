"""Training-only sensitivity checks of the frozen Forward rules. No reselection."""

import argparse
from pathlib import Path
import sys

from dataset import publish
import forward
import forward_attempts as attempts
import forward_evolution as evolution
import forward_rules as rules
import forward_resume
from search_checkpoint import compact
from vision import sha

AXES = ("lookback", "threshold", "probability", "stop", "take", "trail", "hold")


def neighbors(gene):
    """One step on one ordered axis. Keep direction, style and predictor fixed."""
    for field in AXES:
        if field == "probability" and gene["model"] == "off":
            continue
        choices = evolution.SPACE[field]
        pos = choices.index(gene[field])
        for adjacent in (pos - 1, pos + 1):
            if 0 <= adjacent < len(choices):
                yield field, {**gene, field: choices[adjacent]}


def delayed(bars, data, gene):
    # Signals and ATR stay at the original instant. Only the execution moves.
    later = dict(data, indices=data["indices"] + 1)
    shortened = dict(gene, hold=min(gene["hold"], evolution.HOURS - 1))

    def execute(*args, cost):
        result = rules.simulate(*args, cost=cost)
        if (result["bars"] >= evolution.HOURS).any():
            # No delayed time exit at the next decision, even if it has liquidity.
            raise ValueError("FORWARD_LATE_OVERLAP")
        return result

    return evolution._assess(bars, later, shortened, execute)


def diagnose(asset, bars, item):
    gene = item["winner"]
    if not forward_resume._valid_row(item) or item["key"] != sha(
        compact([asset, gene])
    ):
        raise ValueError("FORWARD_STRESS_RULE")
    data = evolution._prepare(
        bars, rules.predict if gene["model"] != "off" else None, item["seed"]
    )
    base = evolution._assess(bars, data, gene, rules.simulate)
    if compact(base) != compact(item["train"]):
        raise ValueError("FORWARD_STRESS_BASE")
    late = delayed(bars, data, gene)
    nearby = []
    for axis, other in neighbors(gene):
        metrics = evolution._assess(bars, data, other, rules.simulate)
        nearby.append(
            dict(
                axis=axis,
                value=other[axis],
                key=sha(compact([asset, other])),
                metrics=metrics,
            )
        )
    results = [base, late, *(n["metrics"] for n in nearby)]
    return dict(
        key=item["key"],
        winner=gene,
        training=item["training"],
        baseline=base,
        delayed=late,
        neighbors=nearby,
        assessments=len(results),
        worstNetPct=min(m["netPct"] for m in results),
        worstStressPct=min(m["stressPct"] for m in results),
        worstDrawdownPct=max(
            max(m["drawdownPct"], m["stressDrawdownPct"]) for m in results
        ),
        empty=sum(m["trades"] == 0 for m in results),
    )


def report(root, digest):
    plan = attempts._plan(root, digest)
    attempts._training_only(root, plan["rows"])
    rows = {}
    code = forward.code_hash("forward_stress")
    for asset, item in sorted(plan["rows"].items()):
        bars = rules.feed.load(root, asset, item["training"])
        rules.check_bars(bars, rules.CUT)
        if rules.fingerprint(bars, rules.CUT) != item["prefix"]:
            raise ValueError("FORWARD_TRAINING_CHANGED")
        rows[asset] = diagnose(asset, bars, item)
    rules.validate(plan)
    if code != forward.code_hash("forward_stress"):
        raise ValueError("FORWARD_CHANGED")
    return dict(
        schema="forward-stress-v1",
        plan=digest,
        code=code,
        scope="TRAINING_ONLY",
        until=rules.CUT.isoformat(),
        selection=False,
        delayHours=1,
        costMultipliers=[1, 2],
        rows=rows,
        assessments=sum(r["assessments"] for r in rows.values()),
        neighbors=sum(len(r["neighbors"]) for r in rows.values()),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.destination.resolve().is_relative_to((args.root / "forward").resolve()):
            raise ValueError("FORWARD_STRESS_DESTINATION")
        result = report(args.root, args.plan)
        body = compact(result)
        pin = sha(body)
        publish(args.destination, {"report.json": body, "sha256": pin.encode()})
    except (
        OSError,
        ArithmeticError,
        RuntimeError,
        ValueError,
        ImportError,
        LookupError,
        TypeError,
    ) as exc:
        print("FORWARD_STRESS_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    print(
        compact(
            dict(
                status="FORWARD_STRESS_REPLAYED",
                sha256=pin,
                assessments=result["assessments"],
                neighbors=result["neighbors"],
            )
        ).decode()
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
