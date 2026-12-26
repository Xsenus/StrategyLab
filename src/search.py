"""Bounded grid search and preregistered chronological validation. No network."""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np

from contracts import unique_object
from dataset import ROOT, latest, read_dataset, require_id, sync
from search_checkpoint import Checkpoints, compact, verify_account
from search_storage import publish_report
from history import default_root
from indicators import COMBOS, FAMILIES, SINGLE, strategy
from portfolio import INITIAL, signals, simulate
from vision import (
    DAY,
    SCORE,
    START,
    STOP,
    SYMBOLS,
    VALIDATION_END,
    DataError,
    sha,
)

PLAN = ROOT / "protocol/search-v1.json"
PLAN_SHA = "cc9cbb6783ede25ab3c12ed5a5a7ddab02c7d7ecd827031946ddad57ac753a49"
FIXED = {
    "mode": "validation",
    "symbol": "ALL",
    "family": "all",
    "min": 20,
    "max": 120,
    "step": 10,
}


def protocol():
    body = PLAN.read_bytes()
    if sha(body) != PLAN_SHA:
        raise DataError("PROTOCOL_CHANGED")
    return json.loads(body)


def family_set(name):
    presets = {"all": SINGLE[:2], "single": SINGLE, "combined": COMBOS}
    if name in FAMILIES:
        return (name,)
    return presets.get(name, ()) if isinstance(name, str) else ()


def grid(spec):
    # Equality alone treats 20.0 and 20 as the same protocol parameter.
    if (not isinstance(spec, dict) or spec.keys() != FIXED.keys()
            or not all(type(spec[k]) is int for k in ("min", "max", "step"))):
        raise DataError("INVALID_GRID")
    if spec == FIXED:
        p = protocol()
        rows = [
            (s, f, (n * pct + 50) // 100, pct == 100)
            for s in p["instruments"]
            for f, periods in p["families"].items()
            for n in periods
            for pct in p["multipliers_pct"]
        ]
        if len(set(r[:3] for r in rows)) != p["universe"]:
            raise DataError("INVALID_GRID")
        return rows
    if (
        spec["mode"] != "explore"
        or spec["symbol"] not in ("BTC", "ETH", "ALL")
        or not family_set(spec["family"])
        or not 5 <= spec["min"] <= spec["max"] <= 120
        or not 1 <= spec["step"] <= 115
    ):
        raise DataError("INVALID_GRID")
    rows = [
        (s, f, n, True)
        for s in SYMBOLS
        if spec["symbol"] in ("ALL", s[:3])
        for f in family_set(spec["family"])
        for n in range(spec["min"], spec["max"] + 1, spec["step"])
    ]
    if not 1 <= len(rows) <= 160:
        raise DataError("BUDGET")
    return rows


# The full exclusion list (2 pairs × 21 combinations × 116 periods)
# fits comfortably in this envelope, including JSON separators.
MAX_JOB_BYTES = 256 * 1024


def read_worker_request(stream):
    """Validate before opening snapshots or creating an isolated runtime."""
    try:
        raw = getattr(stream, "buffer", stream).read(MAX_JOB_BYTES + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if len(raw) > MAX_JOB_BYTES:
            raise ValueError()
        job = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise DataError("INVALID_JOB") from exc
    if (not isinstance(job, dict) or set(job) not in ({"spec", "dataset"}, {"spec", "dataset", "previous"})
            or not isinstance(job["spec"], dict)):
        raise DataError("INVALID_JOB")
    require_id(job["dataset"])
    spec, previous = job["spec"], job.get("previous", [])
    if (not isinstance(previous, list) or not all(isinstance(key, str) for key in previous)
            or len(set(previous)) != len(previous)):
        raise DataError("INVALID_PREVIOUS")
    if spec.get("mode") != "research":
        if previous:
            raise DataError("INVALID_PREVIOUS")
        grid(spec)
        return job

    from research import NIGHT, candidate_pool
    day = spec.get("day")
    if (not isinstance(day, str) or spec != dict(NIGHT, day=day)
            or not all(type(spec[k]) is int for k in ("min", "max", "step"))):
        raise DataError("RESEARCH_SPEC")
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError()
    except ValueError as exc:
        raise DataError("RESEARCH_DATE") from exc
    if previous and not set(previous) <= {item["id"] for item in candidate_pool()}:
        raise DataError("INVALID_PREVIOUS")
    return job


def folds():
    edges = [date(2021 + k // 2, 1 + 6 * (k % 2), 1) for k in range(7)]
    return [(t.replace(year=t.year - 2), t, end) for t, end in zip(edges, edges[1:])]


def decisions(prices, family, period, validation):
    if not validation:
        return signals(prices, family, period)
    # Each pass sees two preceding years and the new half-year. No learned
    # state or parameter choice is carried from a later fold into an earlier one.
    result = [0] * len(prices)
    for train, begin, end in folds():
        a, b, c = [(t - START).days for t in (train, begin, end)]
        if len(prices) < c:
            raise DataError("INSUFFICIENT")
        part = signals(prices[a:c], family, period)
        if part[: b - a] != signals(prices[a:b], family, period):
            raise DataError("LOOKAHEAD")
        start = b - 2 if begin == STOP else b
        result[start:c] = part[start - a :]
    return result


def maxima(delta, length, samples, seed):
    """Moving circular blocks. Reuse the very same sampled days for all columns."""
    n = len(delta)
    if n < length or not np.isfinite(delta).all():
        raise DataError("INVALID_SAMPLE")
    centered = delta - delta.mean(axis=0)
    extended = np.concatenate((centered, centered[:length]))
    prefix = np.vstack([np.zeros(delta.shape[1]), extended.cumsum(axis=0)])
    blocks = prefix[length : n + length] - prefix[:n]
    random = np.random.Generator(np.random.PCG64(seed + length))
    full, tail = divmod(n, length)
    out = []
    for offset in range(0, samples, 64):
        indices = random.integers(
            n, size=(min(samples - offset, 64), full + int(tail > 0))
        )
        sums = blocks[indices[:, :full]].sum(axis=1)
        if tail:
            last = indices[:, -1]
            sums += prefix[last + tail] - prefix[last]
        out.extend((sums.max(axis=1) / n).tolist())
    return np.asarray(out)


def valid_decision(row, plan):
    def finite(value):
        return type(value) in (float, int) and abs(value) <= sys.float_info.max

    if not isinstance(row, dict) or type(row.get("core")) is not bool:
        return False
    if not all(finite(row.get(k)) for k in ("edge", "stress", "dd", "holdDD")):
        return False
    if not (0 <= row["dd"] <= 100 and 0 <= row["holdDD"] <= 100):
        return False
    # Positions alternate BUY/SELL. The last close is mark-only.
    execution_days = (VALIDATION_END - STOP).days - 1
    if (type(row.get("cycles")) is not int or not 0 <= row["cycles"] <= execution_days // 2
            or type(row.get("wins")) is not int or not 0 <= row["wins"] <= plan["folds"]):
        return False
    if "fills" in row and (type(row["fills"]) is not int or not 0 <= row["fills"] <= execution_days
                           or row["fills"] // 2 != row["cycles"]):
        return False
    p = row.get("p")
    bootstrap = plan["bootstrap"]
    allowed = {str(n) for n in bootstrap["block_days"]}
    if not isinstance(p, dict) or "14" not in p or not set(p) <= allowed:
        return False
    # Recreate the published ratio, avoiding an exact-integer check on x*n:
    # even a valid ratio can have a non-integral product in binary arithmetic.
    n = bootstrap["resamples"] + 1
    if not all(finite(x) and 1 / n <= x <= 1 and round(x * n) / n == x for x in p.values()):
        return False
    if "windows" in row:
        windows = row["windows"]
        if (not isinstance(windows, list) or len(windows) > plan["folds"]
                or not all(finite(x) for x in windows)
                or row["wins"] != sum(x > 0 for x in windows)):
            return False
    return True


def classify(row):
    plan = protocol()
    if not valid_decision(row, plan):
        return "INVALID", ["Нарушена целостность показателей проверки"]
    if "windows" in row and len(row["windows"]) < plan["folds"]:
        return "INSUFFICIENT", ["Нет результатов всех проверочных полугодий"]
    if not row["core"]:
        return "NEIGHBOR", ["Окно для проверки чувствительности"]
    rules = plan["criteria"]
    reasons = []
    if row["cycles"] < rules["min_cycles"]:
        reasons.append("Меньше 30 полных циклов")
    insufficient = bool(reasons)
    if row["edge"] <= 0:
        reasons.append("Нет преимущества над удержанием")
    if row["wins"] < rules["min_positive_folds"]:
        reasons.append("Преимущество менее чем в 4 полугодиях")
    if row["stress"] <= 0:
        reasons.append("Нет преимущества при двойных издержках")
    if row["dd"] > row["holdDD"]:
        reasons.append("Просадка глубже удержания")
    if row["p"]["14"] > rules["max_adjusted_p"]:
        reasons.append("Поправка на перебор выше 0,05")
    return (
        "INSUFFICIENT" if insufficient else "REJECTED" if reasons else "REVIEW"
    ), reasons


def replay(prices, weights, tradable, first, fee):
    metrics, ledger = simulate(prices, weights, tradable, first, fee)
    equity = np.array([r["equity"] for r in ledger])
    returns = equity / np.r_[INITIAL, equity[:-1]] - 1
    return metrics, ledger, equity, returns


def calculation_key(spec, version, previous=(), extra_sources=()):
    sources = [
        "search",
        "search_checkpoint",
        "portfolio",
        "dataset",
        "vision",
        "lab",
        "lean_sma",
        "qt_reference",
        "indicators",
    ]
    return sha(
        compact(
            dict(
                spec=spec,
                previous=sorted(set(previous)),
                version=version,
                protocol=PLAN_SHA,
                code={
                    n: sha((ROOT / "src" / (n + ".py")).read_bytes()) for n in (*sources, *extra_sources)
                },
                numpy=np.__version__,
                python=sys.version.split()[0],
            )
        )
    )


def data_credit(demo):
    return "DEMO · Синтетические свечи StrategyLab" if demo else "Binance Vision · CC BY-NC-SA 4.0"


def report_header(spec, version, spec_hash, begin, end, windows, *, demo=False):
    return dict(
        spec=spec,
        dataset=version,
        protocol=PLAN_SHA,
        fingerprint=spec_hash,
        first=str(begin),
        last=str(end - DAY),
        capital=INITIAL,
        days=(end - begin).days,
        windows=[[str(a), str(b), str(c - DAY)] for a, b, c in windows],
        source=data_credit(demo),
        rows=[],
    )


def research_sources(enabled, queued):
    names = ["research", "verify_research", "idea_catalog", "night_verifier"]
    if enabled:
        names.append("agents_lab")
        if queued:
            names.extend(["model_windows", "worker_windows"])
    return names


def search(root, spec, version, progress=lambda n: None, previous=(), *,
           resume=False, sink=None, research_task=None):
    night = spec.get("mode") == "research"
    choices = [] if night else grid(spec)
    validation = spec["mode"] == "validation"
    model_factory = None
    if research_task is not None:
        if not night or sink is not None or resume or root is not None:
            raise DataError("AUDIT_RESEARCH_REQUEST")
        series = research_task.series
        model_factory = research_task.model
    else:
        data = root / "validation" if validation else root
        series = read_dataset(data, version, validation=validation)
    begin, end = (STOP, VALIDATION_END) if validation else (SCORE, STOP)
    demo = getattr(series, "demo", False)
    extra_sources = []
    if night:
        from research import (
            TEST, TRAIN_END, checked_replay, plan_night, review, compare_arms, leakage_note, queued_model,
        )
        from night_verifier import check_before_publish, freeze

        begin = TEST
        request = freeze(series, spec, previous, version)
        history = {s: rows[:TRAIN_END] for s, rows in series.items()}
        choices, book, study = plan_night(
            history, spec, previous, replay, progress, dataset=version, model_factory=model_factory, demo=demo
        )
        extra_sources = research_sources(study["model"], queued_model())
    first = (begin - START).days
    windows = folds() if validation else []
    # Only the trusted host has the model files and can calculate their fingerprint.
    spec_hash = None if research_task is not None else calculation_key(
        spec, version, previous if night else (), extra_sources
    )
    output = report_header(spec, version, spec_hash, begin, end, windows, demo=demo)

    def calculate(*args):
        return checked_replay(replay, *args) if night else replay(*args)

    details, deltas, benchmarks = {}, [], {}
    # Independent reruns must calculate every variant. Night research also
    # replays the critic and both arms from the beginning on every attempt.
    if sink is not None:
        if night or not resume or (sink.fingerprint, sink.choices, sink.days) != (spec_hash, choices, output["days"]):
            raise DataError("AUDIT_GRID_REQUEST")
        cache = sink
    else:
        cache = Checkpoints(root / "search", spec_hash, choices, output["days"]) if resume and not night else None
    saved = cache.load() if cache else {}
    for index, (symbol, family, n, core) in enumerate(choices):
        if index in saved:
            row, body, delta = saved.pop(index)
            verify_account(row, json.loads(body), begin, output["days"], bars=series[symbol],
                           delta=delta, windows=windows)
            details[row["id"] + ".json"] = body.encode()
            deltas.append(np.asarray(delta, dtype=float))
            output["rows"].append(row)
            progress(3 + int(85 * (index + 1) / len(choices)))
            continue
        bars = series[symbol]
        prices = [float(r["close"]) for r in bars]
        tradable = [r["tradable"] == "true" for r in bars]
        if symbol not in benchmarks:
            benchmarks[symbol] = [
                calculate(prices, [1] * len(prices), tradable, first, b)
                for b in (10, 20)
            ]
        hold, costly = benchmarks[symbol]
        weights = (
            decisions([r["close"] for r in bars], family, n, True)
            if validation
            else strategy(bars, family, n)
        )
        metrics, ledger, equity, net = calculate(prices, weights, tradable, first, 10)
        stress = calculate(prices, weights, tradable, first, 20)
        late = calculate(prices, [0] + weights[:-1], tradable, first, 10)
        delta = net - hold[3]
        deltas.append(delta)
        edges = [
            float(delta[(b - begin).days : (c - begin).days].mean() * 10000)
            for _, b, c in windows
        ]
        key = f"{symbol[:3]}-{family}-{n}"
        trades = [
            dict(
                day=bars[i]["day_utc"],
                signal=bars[i - 1]["day_utc"],
                close=prices[i],
                action=r["action"],
                fee=r["cost"],
                cash=r["cash"],
                quantity=r["quantity"],
                equity=r["equity"],
            )
            for i, r in enumerate(ledger, first)
            if r["action"] in ("BUY", "SELL", "BLOCKED")
        ]
        body = compact(
            dict(
                id=key,
                metrics=metrics,
                curve=equity.round(4).tolist(),
                hold=hold[2].round(4).tolist(),
                trades=trades,
                prices=prices[first:],
                stress=stress[0],
                late=late[0],
            )
        )
        details[key + ".json"] = body
        output["rows"].append(
            dict(
                id=key,
                symbol=symbol,
                family=family,
                period=n,
                core=core,
                edge=float(delta.mean() * 10000),
                net=metrics["net_pct"],
                dd=metrics["max_dd_pct"],
                hold=hold[0]["net_pct"],
                holdDD=hold[0]["max_dd_pct"],
                cycles=metrics["cycles"],
                fills=metrics["fills"],
                turnover=metrics["turnover"],
                sharpe=metrics["sharpe"],
                windows=edges,
                wins=sum(d > 0 for d in edges),
                hash=sha(body),
                stress=float((stress[3] - costly[3]).mean() * 10000),
                late=float((late[3] - hold[3]).mean() * 10000),
                status="EXPLORE",
                reasons=[],
                spark=equity[np.linspace(0, len(equity) - 1, 45, dtype=int)]
                .round(2)
                .tolist(),
            )
        )
        if night:
            row = output["rows"][-1]
            audit = review(row, delta * 10000, study["seed"], model_factory=model_factory)
            audit["leakage"] = leakage_note()
            row.update(
                proposal=book[key],
                critic=audit,
                status=audit["verdict"],
                reasons=audit["reasons"],
            )
            progress(68 + int(25 * (index + 1) / len(choices)))
        else:
            if sink is None:
                verify_account(output["rows"][-1], json.loads(body), begin, output["days"],
                               bars=bars, delta=delta.tolist(), windows=windows, code="AUDIT_ACCOUNT")
            if cache:
                cache.add(index, output["rows"][-1], body, delta)
            progress(3 + int(85 * (index + 1) / len(choices)))
    if night:
        study["arms"] = compare_arms(output["rows"])
        output["research"] = study
    if validation:
        plan = protocol()["bootstrap"]
        matrix = np.column_stack(deltas)
        tests = {
            str(k): maxima(matrix, k, plan["resamples"], plan["seed"])
            for k in plan["block_days"]
        }
        details["bootstrap.json"] = compact({k: v.tolist() for k, v in tests.items()})
        output["bootstrap"] = sha(details["bootstrap.json"])
        for row, d in zip(output["rows"], deltas):
            row["p"] = {
                k: float((1 + np.count_nonzero(v >= d.mean())) / (len(v) + 1))
                for k, v in tests.items()
            }
            row["status"], row["reasons"] = classify(row)
            if row["status"] == "INVALID":
                raise DataError("AUDIT_INVALID_DECISION")
    output["rows"].sort(
        key=lambda r: (not r["core"], -r["edge"], r["turnover"], r["id"])
    )
    progress(95)
    if research_task is not None:
        # This interpreter cannot publish. A separate profile rebuilds the
        # receipt from the original frozen input before the host may write.
        del output["fingerprint"]
        research_task.finish(output, details)
        return
    summary = compact(output)
    if night:
        check_before_publish(request, spec_hash, summary, details)
    digest = sha(summary)
    if sink is not None:
        sink.finish(summary, details.get("bootstrap.json"))
    else:
        publish_report(root / "search" / digest, {**details, "summary.json": summary},
                       blocks=cache.blocks if cache else None)
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "worker", "validate"])
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    root = args.root or default_root()
    try:
        protocol()
        if args.action == "prepare":
            print(sync(root / "validation", validation=True))
            return 0
        if args.action == "worker":
            job = read_worker_request(sys.stdin)
        else:
            job = {"spec": FIXED, "dataset": latest(root / "validation")}
        digest = search(
            root,
            job["spec"],
            job["dataset"],
            lambda n: print(n, flush=True),
            job.get("previous", []),
            resume=True,
        )
        print(digest)
        return 0
    except (OSError, ValueError, KeyError, ArithmeticError) as err:
        print(str(err), file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
