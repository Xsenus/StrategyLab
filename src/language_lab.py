"""Separate, daily, development-only language experiment. Does not mutate the registry."""

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from dataset import bounded_bytes, latest, publish, read_dataset, require_id
from history import default_root
from language_model import (
    BUDGET,
    ENGINE,
    GGUF_SHA,
    MODEL,
    RISKS,
    STRESSES,
    ZIP_SHA,
    key,
    menu,
    offline,
    run_agent,
)
from overfit import diagnose
from search_checkpoint import compact, replay
from strategy_catalog import FAMILIES, LABELS, RULES, strategy
from verify_research import verify
from vision import SCORE, START, STOP, SYMBOLS, sha

FIRST = (SCORE - START).days
SPLIT = (date(2020, 1, 1) - START).days
ZONE = timezone(timedelta(hours=7))


def neighbors(n):
    step = max(1, round(n / 10))
    if n == 5:
        return [6, 7]
    if n == 120:
        return [n - 2 * step, n - step]
    return [max(5, n - step), min(120, n + step)]


def freeze(day, dataset, previous, complete):
    seed = date.fromisoformat(day).toordinal()
    groups = menu(seed, previous)
    prompts = []

    def record(text, grammar, seed):
        prompts.append(sha(compact([text, grammar, seed])))
        return complete(text, grammar, seed)

    ideas, risks = run_agent(groups, seed, record)
    picks = []
    for (symbol, _, control), (f, n, why), risk in zip(
        groups, ideas, risks, strict=True
    ):
        for arm, (family, period), text in (
            ("language", (f, n), why),
            ("control", control, None),
        ):
            picks.append(
                dict(
                    id=key(symbol, family, period),
                    symbol=symbol,
                    family=family,
                    period=period,
                    arm=arm,
                    why=text,
                    neighbors=neighbors(period),
                    challenge=risk,
                )
            )
    return dict(
        schema="language-plan-v1",
        day=day,
        dataset=require_id(dataset),
        seed=seed,
        promptHashes=prompts,
        model=MODEL,
        modelSha=GGUF_SHA,
        runtime=ENGINE,
        runtimeSha=ZIP_SHA,
        picks=picks,
        excluded=sorted(previous),
        paidCalls=0,
        source="StrategyLab · strategy_catalog.py",
        code={
            f: sha(Path(__file__).with_name(f + ".py").read_bytes())
            for f in (
                "language_lab",
                "language_model",
                "strategy_catalog",
                "overfit",
                "indicators",
                "portfolio",
                "search",
                "search_checkpoint",
                "verify_research",
            )
        },
    )


def validate_plan(plan, *, replay_existing=False):
    # Reconstruct both groups and the paired stress choices without inference.
    # Do not accept edits to the periods, controls or stress tests after freezing.
    picks = plan["picks"][::2]
    replies = iter(
        (
            [[p["family"], p["period"], p["why"]] for p in picks],
            [p["challenge"] for p in picks],
        )
    )
    expected = freeze(
        plan["day"],
        plan["dataset"],
        plan["excluded"],
        lambda *_: json.dumps(next(replies)),
    )
    if replay_existing:
        # The verified report already pins the complete original plan. A newer
        # decoder need not reproduce old prompt bytes to replay the trades.
        for field in ("code", "promptHashes"):
            expected[field] = plan[field]
    if compact(plan) != compact(expected):
        raise ValueError("PLAN_OR_CODE_CHANGED")


def simulate(bars, family, n, start, fee=10, delay=0):
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]
    weights = strategy(bars, family, n) if family else [1] * len(bars)
    if delay:
        weights = [0] * delay + weights[:-delay]
    metrics, ledger, _, daily = replay(prices, weights, tradable, start, fee)
    verify(prices, weights, tradable, start, fee, metrics, ledger)
    return metrics, daily


def evaluate(plan, series):
    if getattr(series, "demo", False):
        raise ValueError("DEMO_SNAPSHOT")
    benchmarks = {}
    cases, rows = [], []
    for p in plan["picks"]:
        symbol, family, n = p["symbol"], p["family"], p["period"]
        bars = series[symbol]
        if len(bars) != (STOP - START).days or bars[-1]["day_utc"] != "2020-12-31":
            raise ValueError("DEVELOPMENT_ONLY")

        def excess(window, start=SPLIT, fee=10, delay=0):
            data = bars[:SPLIT] if start == FIRST else bars
            k = (symbol, start, fee)
            if k not in benchmarks:
                benchmarks[k] = simulate(data, None, None, start, fee)
            values, path = simulate(data, family, window, start, fee, delay)
            return values, ((path - benchmarks[k][1]) * 10000).tolist()

        train = excess(n, FIRST)[1]
        metrics, test = excess(n)
        nearby = [excess(v)[1] for v in p["neighbors"]]
        cases.append(
            dict(
                id=p["id"],
                train=train,
                test=test,
                neighbors=nearby,
                cycles=metrics["cycles"],
            )
        )
        stresses = {}
        for risk, (fee, delay) in STRESSES.items():
            delta = excess(n, fee=fee, delay=delay)[1]
            stresses[risk] = sum(delta) / len(delta)
        codes = family.split("-and-")
        rows.append(
            dict(
                **p,
                label=" + ".join(LABELS[c] for c in codes),
                rules=[RULES[c] for c in codes],
                risk=RISKS[p["challenge"]],
                stresses=stresses,
                net=metrics["net_pct"],
                dd=metrics["max_dd_pct"],
                cycles=metrics["cycles"],
                hold=benchmarks[(symbol, SPLIT, 10)][0]["net_pct"],
            )
        )
    audits = diagnose(cases, plan["seed"])
    for row in rows:
        row["audit"] = audits[row["id"]]
        row["review"] = (
            row["audit"]["verdict"] == "PASS" and min(row["stresses"].values()) > 0
        )
    return dict(
        schema="language-study-v1",
        day=plan["day"],
        dataset=plan["dataset"],
        planHash=sha(compact(plan)),
        model=plan["model"],
        runtime=plan["runtime"],
        paidCalls=0,
        rows=rows,
    )


@contextmanager
def locked(folder):
    """One writer across the launcher and the web process. OS releases on exit."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "writer.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def package(directory, name, value, *, manual=False):
    body = compact(value)
    if len(body) > size_limit(name, manual=manual):
        raise ValueError("LANGUAGE_PACKAGE_LIMIT")
    publish(directory, {name: body, "sha256": sha(body).encode()})


def size_limit(name, *, manual=False):
    # A plan may eventually refer to every one of the 18,096 catalog IDs.
    # Manual batches contain up to 160 rows. The web API only serves the
    # six-row daily summaries, which retain their smaller bound.
    return 1024 * 1024 if name == "plan.json" or manual else 128 * 1024


def checked(directory, name, *, manual=False):
    body = bounded_bytes(
        directory / name, size_limit(name, manual=manual), "DAMAGED_REPORT"
    )
    if sha(body).encode() != bounded_bytes(directory / "sha256", 64, "DAMAGED_REPORT"):
        raise ValueError("DAMAGED_REPORT")
    return json.loads(body)


class PlanHistoryError(ValueError):
    """The saved studies no longer account for the full selection history."""

    def __init__(self, day):
        super().__init__("PLAN_HISTORY")
        self.day = day


def study_days(directory):
    # Don't silently turn a failed directory listing into an empty history.
    try:
        names = {p.name for p in directory.iterdir() if p.match("????-??-??")}
    except FileNotFoundError:
        return set()
    for name in names:
        if date.fromisoformat(name).isoformat() != name:
            raise ValueError("INVALID_DAY")
    return names


def extend_history(lab, name, published, used):
    plan = checked(lab / "plans" / name, "plan.json")
    if (
        plan["day"] != name or plan["schema"] != "language-plan-v1"
        or plan["excluded"] != sorted(used)
        or len(plan["picks"]) != 2 * BUDGET
    ):
        raise PlanHistoryError(name)

    # An interrupted study reserves its picks even before the report exists.
    if published:
        saved = checked(lab / "reports" / name, "summary.json")
        if (
            saved["planHash"] != sha(compact(plan)) or saved["day"] != name
            or saved["dataset"] != plan["dataset"] or saved["schema"] != "language-study-v1"
        ):
            raise PlanHistoryError(name)
    for pick in plan["picks"]:
        symbol, family, n = pick["symbol"], pick["family"], pick["period"]
        if (
            symbol not in SYMBOLS or family not in FAMILIES
            or type(n) is not int or not 5 <= n <= 120
            or pick["id"] != key(symbol, family, n) or pick["id"] in used
        ):
            raise PlanHistoryError(name)
        used.add(pick["id"])


def reserved_picks(lab, new_day=None):
    plans = study_days(lab / "plans")
    reports = study_days(lab / "reports")
    if new_day is not None and any(d >= new_day for d in plans):
        raise ValueError("PLAN_ORDER")
    used = set()
    for name in sorted(plans | reports):
        if name not in plans:
            raise PlanHistoryError(name)
        try:
            extend_history(lab, name, name in reports, used)
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as err:
            raise PlanHistoryError(name) from err
    return used


def run(root, day, *, verify_only=False, inference=offline):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("INVALID_DAY")
    lab = root / "language"
    result = lab / "reports" / day
    if verify_only and not result.is_dir():
        raise ValueError("NO_REPORT")
    with locked(lab):
        frozen = lab / "plans" / day
        resume = frozen.exists()
        if not resume:
            if result.exists() or verify_only:
                raise ValueError("NO_PLAN")
            version = latest(root)
            previous = reserved_picks(lab, new_day=day)
            with inference(root / "language-assets") as complete:
                plan = freeze(day, version, previous, complete)
            package(frozen, "plan.json", plan)
        plan = checked(frozen, "plan.json")
        if plan["day"] != day or plan["schema"] != "language-plan-v1":
            raise ValueError("PLAN_DATE")
        if verify_only or result.exists():
            existing = checked(result, "summary.json")
            if existing["planHash"] != sha(compact(plan)):
                raise ValueError("PLAN_CHANGED")
            if not verify_only:
                return existing
        elif resume:
            # Later reservations may also depend on this unfinished plan.
            reserved_picks(lab)
        # Data are opened only after both model contexts have been destroyed.
        validate_plan(plan, replay_existing=verify_only)
        series = read_dataset(root, plan["dataset"], validation=False)
        summary = evaluate(plan, series)
        if verify_only:
            if compact(summary) != compact(existing):
                raise ValueError("REPLAY_MISMATCH")
        else:
            package(result, "summary.json", summary)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="append", metavar="YYYY-MM-DD")
    mode.add_argument("--check-history", action="store_true", help="Audit saved reservations without inference")
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    verify_only = args.verify is not None
    if verify_only and (len(args.verify) != 1 or not args.verify[0]):
        parser.error("--verify requires one non-empty date")
    try:
        root = args.root or default_root()
        if args.check_history:
            used = reserved_picks(root / "language")
            if not used:
                print("LANGUAGE_FAILED NO_HISTORY", file=sys.stderr)
                return 3
            print(json.dumps(dict(status="HISTORY_CONSISTENT", plans=len(used) // (2 * BUDGET),
                                  reservedIds=len(used)), sort_keys=True))
            return 0
        day = args.verify[0] if verify_only else datetime.now(ZONE).date().isoformat()
        report = run(root, day, verify_only=verify_only)
        print(day, sha(compact(report)), "verified" if verify_only else "completed")
        return 0
    except PlanHistoryError as err:
        print("LANGUAGE_FAILED PLAN_HISTORY", err.day, file=sys.stderr)
        return 3
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as err:
        print("LANGUAGE_FAILED", type(err).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
