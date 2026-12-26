"""Read-only audit of a pinned walk-forward-v1 report and its validation snapshot."""

import argparse
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import json
import math
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import dataset  # noqa: E402
from contracts import unique_object  # noqa: E402
from vision import DAY, NUMBER, START, STOP, VALIDATION_END, DataError, encode  # noqa: E402

# Keep the reference independent of the producer's grid, signals, portfolio,
# sampling, classification and ranking code. Only share the snapshot reader.
PROTOCOL = "cc9cbb6783ede25ab3c12ed5a5a7ddab02c7d7ecd827031946ddad57ac753a49"
SPEC = dict(mode="validation", symbol="ALL", family="all", min=20, max=120, step=10)
FIRST = (STOP - START).days
DAYS = (VALIDATION_END - STOP).days
SCENARIOS = (("edge", "metrics", 10, 1), ("stress", "stress", 20, 1), ("late", "late", 10, 2))


def require(condition, code):
    if not condition:
        raise DataError(code)


def document(path, digest):
    dataset._release_parents(path)
    dataset._release_entry(path)
    return json.loads(dataset.verified(path, digest), object_pairs_hook=unique_object)


def check(value, expected, code):
    if type(expected) is int:
        require(type(value) is int and value == expected, code)
    elif expected is None:
        require(value is None, code)
    else:
        require(type(value) in (int, float) and math.isfinite(value)
                and math.isclose(value, expected, rel_tol=1e-11, abs_tol=1e-11), code)


def curve_matches(values, expected):
    return (type(values) is list and len(values) == len(expected)
            and all(type(x) in (int, float) and x == y for x, y in zip(values, expected)))


def rules(plan):
    result = {}
    for symbol in plan["instruments"]:
        for family, periods in plan["families"].items():
            for base in periods:
                for percent in plan["multipliers_pct"]:
                    n = int((Decimal(base * percent) / 100).to_integral_value(rounding=ROUND_HALF_UP))
                    key = f"{symbol[:3]}-{family}-{n}"
                    result[key] = (symbol, family, n, percent == 100)
    require(len(result) == plan["universe"] and sum(r[3] for r in result.values()) == plan["eligible"],
            "AUDIT_RULES")
    return result


def calendar(plan):
    def shift(start, months):
        year, month = divmod(start.month - 1 + months, 12)
        return date(start.year + year, month + 1, 1)

    begin = date.fromisoformat(plan["first_test"])
    require(begin == STOP and plan["holdout_enabled"] is False, "AUDIT_PROTOCOL")
    windows = []
    for _ in range(plan["folds"]):
        end = shift(begin, plan["test_months"])
        windows.append([str(shift(begin, -plan["train_months"])), str(begin), str(end - DAY)])
        begin = end
    require(begin == VALIDATION_END and str(begin) == plan["exclusive_end"], "AUDIT_PROTOCOL")
    return windows


def signals(closes, family, period):
    """Exact trailing decisions, including two warm-up days for the delayed fill."""
    # The longest window is shorter than each fold's training history.
    ticks = [int(Decimal(x).scaleb(12)) for x in closes]
    result = [False] * len(ticks)
    for i in range(FIRST - 2, len(ticks)):
        if family == "sma":
            result[i] = ticks[i] * period > sum(ticks[i + 1 - period:i + 1])
        else:
            result[i] = ticks[i] > ticks[i - period]
    return result


def account(bars, targets, capital, fee, lag):
    """Apply fills to one continuous account. No resets on half-year boundaries."""
    rate = Decimal(fee) / 10_000
    cash, units = Decimal(capital), Decimal(0)
    peak, drawdown, turnover, gross = float(capital), 0., 0., 1.
    invested = longest = underwater = fills = sells = 0
    curve, events = [float(capital)], []
    for i in range(FIRST, len(bars)):
        close = float(bars[i]["close"])
        price = Decimal(str(close))
        held = units > 0
        invested += held
        if held:
            gross *= close / float(bars[i - 1]["close"])
        if i < len(bars) - 1 and targets[i - lag] != held:
            notional, action = Decimal(0), "BLOCKED"
            if bars[i]["tradable"] == "true":
                fills += 1
                if held:
                    notional, action = units * price, "SELL"
                    cash, units = notional - notional * rate, Decimal(0)
                    sells += 1
                else:
                    notional, action = cash / (1 + rate), "BUY"
                    cash, units = Decimal(0), notional / price
            balance = float(cash) + close * float(units)
            charge = float(notional * rate)
            turnover += float(notional) / (balance + charge)
            events.append(dict(day=bars[i]["day_utc"], signal=bars[i - lag]["day_utc"], action=action,
                               close=close, fee=charge, cash=float(cash), quantity=float(units), equity=balance))
        equity = float(cash) + close * float(units)
        curve.append(equity)
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        underwater = underwater + 1 if equity < peak else 0
        longest = max(longest, underwater)
    equity = np.asarray(curve)
    returns = equity[1:] / equity[:-1] - 1
    marked = curve[-1] / capital
    liquidation = marked * (1 - float(rate) if units else 1)
    vol = float(np.std(returns, ddof=1)) if np.ptp(returns) else 0.
    mean = math.fsum(returns) / len(returns)
    metrics = dict(fills=fills, cycles=sells, turnover=turnover, net_pct=100 * (marked - 1),
                   gross_pct=100 * (gross - 1), cagr_pct=100 * (marked ** (365 / (DAYS - 1)) - 1),
                   liquidated_pct=100 * (liquidation - 1) if not units or bars[-1]["tradable"] == "true" else None,
                   volatility_pct=100 * vol * math.sqrt(365), sharpe=mean / vol * math.sqrt(365) if vol else None,
                   max_dd_pct=100 * drawdown, invested_pct=100 * invested / (DAYS - 1),
                   longest_underwater_days=longest)
    return metrics, returns, events, equity[1:]


def check_trades(actual, events):
    require(type(actual) is list and len(actual) == len(events), "AUDIT_TRADES")
    for saved, event in zip(actual, events, strict=True):
        require(saved.keys() == event.keys(), "AUDIT_TRADES")
        for key, value in event.items():
            if isinstance(value, str):
                require(saved[key] == value, "AUDIT_TRADES")
            else:
                check(saved[key], value, "AUDIT_TRADES")


def check_rule(row, detail, bars, targets, benchmarks, capital):
    require(detail["id"] == row["id"] and curve_matches(detail["prices"], [float(b["close"]) for b in bars[FIRST:]]),
            "AUDIT_PRICES")
    # Rank and classify with the recomputed values, even when a published
    # number is within tolerance but lies on the other side of zero.
    score = dict(id=row["id"], core=row["core"])
    for metric, name, fee, lag in SCENARIOS:
        stats, returns, events, curve = account(bars, targets, capital, fee, lag)
        hold, baseline, _, reference = benchmarks[fee]
        excess = returns - baseline
        if metric == "edge":
            primary = excess
            base_returns = returns
            score.update(cycles=stats["cycles"], turnover=stats["turnover"],
                         dd=stats["max_dd_pct"], holdDD=hold["max_dd_pct"])
            check_trades(detail["trades"], events)
            spark = curve[np.linspace(0, DAYS - 1, 45, dtype=int)].round(2)
            require(curve_matches(detail["curve"], curve.round(4))
                    and curve_matches(detail["hold"], reference.round(4)) and curve_matches(row["spark"], spark),
                    "AUDIT_CURVE")
            for key in ("cycles", "fills", "turnover", "sharpe"):
                check(row[key], stats[key], "AUDIT_ACCOUNT")
            for actual, expected in (("net", stats["net_pct"]), ("dd", stats["max_dd_pct"]),
                                     ("hold", hold["net_pct"]), ("holdDD", hold["max_dd_pct"])):
                check(row[actual], expected, "AUDIT_ACCOUNT")
        code = "AUDIT_" + metric.upper()
        score[metric] = float(excess.mean() * 10_000)
        check(row[metric], score[metric], code)
        require(detail[name].keys() == stats.keys(), code)
        for key, value in stats.items():
            check(detail[name][key], value, code)
    return primary, score, base_returns


def direct_maxima(delta, block, samples, seed):
    """Index sampled rows directly, without prefix sums or precomputed block sums."""
    n = len(delta)
    rng = np.random.Generator(np.random.PCG64(seed + block))
    starts = rng.integers(n, size=(samples, math.ceil(n / block)))
    centered = delta - delta.mean(axis=0)
    maxima = np.empty(samples)
    for i in range(0, samples, 32):
        batch = starts[i:i + 32]
        days = (batch[:, :, None] + np.arange(block)).reshape(len(batch), -1)[:, :n] % n
        maxima[i:i + len(batch)] = centered[days].mean(axis=1).max(axis=1)
    return maxima


def statistics(rows, excess, samples, config):
    blocks = config["block_days"]
    expected = {str(n) for n in blocks}
    require(samples.keys() == expected and all(row["p"].keys() == expected for row in rows), "AUDIT_BLOCKS")
    matrix = np.column_stack(excess)
    count = config["resamples"]
    maximum_error, adjusted = 0., []
    for block in blocks:
        key = str(block)
        values = samples[key]
        require(type(values) is list and len(values) == count
                and all(type(x) in (float, int) and math.isfinite(x) for x in values), "AUDIT_BOOTSTRAP")
        calculated = direct_maxima(matrix, block, count, config["seed"])
        require(np.allclose(values, calculated, atol=1e-13, rtol=1e-10), "AUDIT_BOOTSTRAP")
        maximum_error = max(maximum_error, float(np.max(np.abs(values - calculated))))
        # Count on the published, now verified maxima. A different summation
        # order can otherwise move an exact tie across the >= boundary.
        for row, series in zip(rows, excess, strict=True):
            threshold = float(series.mean())
            hits = sum(x >= threshold for x in values)
            p = row["p"][key]
            ratio = (1 + hits) / (count + 1)
            require(type(p) in (int, float) and math.isclose(p, ratio, rel_tol=1e-15), "AUDIT_P")
            if block == 14:
                adjusted.append(ratio)
    return maximum_error, adjusted


def classify(row, limits):
    if not row["core"]:
        return "NEIGHBOR"
    if row["cycles"] < limits["min_cycles"]:
        return "INSUFFICIENT"
    passes = (row["edge"] > 0 and row["stress"] > 0 and row["dd"] <= row["holdDD"]
              and row["wins"] >= limits["min_positive_folds"] and row["adjusted"] <= limits["max_adjusted_p"])
    return "REVIEW" if passes else "REJECTED"


def demo_label(text):
    require(isinstance(text, str), "AUDIT_SCOPE")
    label = text.strip().upper()
    return label.startswith("DEMO") or "(DEMO)" in label


def check_origin(release):
    """A portable release can lose the root marker. Its own labels must still agree."""
    demo = release.get("demo", False)
    require(type(demo) is bool, "AUDIT_SCOPE")
    if (demo_label(release.get("usage", ""))
            or release.get("available_utc") == "Artificial daily candles for offline exercises only"):
        require(demo, "AUDIT_SCOPE")
    for entry in release["series"].values():
        pages = entry.get("pages", [])
        require(entry.get("demo", demo) is demo and isinstance(pages, list)
                and all(isinstance(p, dict) and p.get("demo", demo) is demo for p in pages),
                "AUDIT_SCOPE")


def inputs(root, version):
    source = root / "validation"
    folder = source / "versions" / dataset.require_id(version)
    dataset._check_release(folder, {"manifest.json", "quality.json"})
    release = document(folder / "manifest.json", version)
    check_origin(release)
    for item in release["series"].values():
        snapshot = source / "snapshots" / dataset.require_id(item["id"])
        dataset._check_release(snapshot, {"manifest.json", "source.csv", "bars.csv"})
    return dataset.read_dataset(source, version, validation=True)


def audit(root, digest):
    return audit_with_returns(root, digest)[0]


def audit_with_returns(root, digest):
    """Only release full-precision base returns after all checks including selection."""
    plan = document(dataset.ROOT / "protocol/search-v1.json", PROTOCOL)
    windows = calendar(plan)
    folder = root / "search" / dataset.require_id(digest)
    summary = document(folder / "summary.json", digest)
    require(summary["protocol"] == PROTOCOL and encode(summary["spec"]) == encode(SPEC)
            and summary["first"] == str(STOP) and summary["last"] == str(VALIDATION_END - DAY)
            and summary["days"] == DAYS and summary["capital"] == plan["capital"]
            and summary["windows"] == windows, "AUDIT_HEADER")
    choices = rules(plan)
    rows = {row["id"]: row for row in summary["rows"]}
    require(rows.keys() == choices.keys() and len(rows) == len(summary["rows"]), "AUDIT_RULES")
    samples = document(folder / "bootstrap.json", summary["bootstrap"])
    series = inputs(root, summary["dataset"])
    labelled = demo_label(summary["source"])
    require(summary.get("demo", labelled) is labelled and (not series.demo or labelled), "AUDIT_SCOPE")
    demo = any((labelled, dataset._marked(root), dataset._marked(root / "validation")))
    capital = plan["capital"]
    excess, scores, benchmarks, daily = [], [], {}, {}
    with localcontext(Context(prec=50)):
        for key, (symbol, family, period, core) in choices.items():
            row = rows[key]
            require(row["symbol"] == symbol and row["family"] == family and row["core"] is core
                    and type(row["period"]) is int and row["period"] == period, "AUDIT_RULES")
            bars = series[symbol]
            if symbol not in benchmarks:
                require(all(NUMBER.fullmatch(bar["close"]) and Decimal(bar["close"]) > 0
                            and NUMBER.fullmatch(bar["volume"]) for bar in bars), "AUDIT_PRICES")
                benchmarks[symbol] = {fee: account(bars, [True] * len(bars), capital, fee, 1)
                                      for fee in plan["cost_bps"]}
            targets = signals([bar["close"] for bar in bars], family, period)
            detail = document(folder / (key + ".json"), row["hash"])
            delta, score, daily[key] = check_rule(row, detail, bars, targets, benchmarks[symbol], capital)
            excess.append(delta)
            require(type(row["windows"]) is list and len(row["windows"]) == len(windows), "AUDIT_WINDOWS")
            score["wins"] = 0
            for value, (_, first, last) in zip(row["windows"], windows, strict=True):
                a, b = (date.fromisoformat(t) - STOP for t in (first, last))
                edge = float(delta[a.days:b.days + 1].mean() * 10_000)
                check(value, edge, "AUDIT_WINDOWS")
                score["wins"] += edge > 0
            check(row["wins"], score["wins"], "AUDIT_WINDOWS")
            scores.append(score)
    ordered = [rows[key] for key in choices]
    error, adjusted = statistics(ordered, excess, samples, plan["bootstrap"])
    passing = []
    for score, p in zip(scores, adjusted, strict=True):
        score["adjusted"] = p
        status = classify(score, plan["criteria"])
        require(rows[score["id"]]["status"] == status, "AUDIT_DECISION")
        if status == "REVIEW":
            passing.append(score)
    passing.sort(key=lambda r: (-r["edge"], r["turnover"], r["id"]))
    result = dict(status="VALIDATION_AUDITED", scope="demo" if demo else "validation",
                  digest=digest, dataset=summary["dataset"], protocol=PROTOCOL, days=DAYS,
                  variants=len(rows), eligible=plan["eligible"], neighbours=len(rows) - plan["eligible"],
                  windows=len(windows), scenarios=len(SCENARIOS) * len(rows),
                  samples={k: len(v) for k, v in samples.items()}, adjusted=len(samples) * len(rows),
                  maxAbsoluteError=error, selected=passing[0]["id"] if passing else None,
                  decision="PENDING_REVIEW" if passing else "NO_CANDIDATE", disclosureAuthorized=False)
    return result, daily


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", required=True, type=Path)
    cli.add_argument("--digest", required=True, help="Independently saved summary SHA-256")
    args = cli.parse_args(argv)
    try:
        result = audit(args.root, args.digest)
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError) as error:
        code = str(error).split()[0] if isinstance(error, DataError) else "AUDIT_INVALID"
        print(json.dumps(dict(error=code)), file=sys.stderr)
        return 3
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
