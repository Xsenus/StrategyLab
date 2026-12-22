"""Development-only spot portfolio. Signals are calculated by the existing lab."""

import math
from statistics import mean, stdev

from lab import compare, signals

INITIAL = 10_000.0
WINDOWS = {"sma": [20, 50, 100], "momentum": [20, 60, 120], "hold": [0], "cash": [0]}
COSTS = [10, 20]


def simulate(prices, targets, tradable, first, bps):
    """Execute a previous-close decision. Never backfill a missed trade."""
    if not (
        1 <= first < len(prices) - 1 and len(prices) == len(targets) == len(tradable)
    ):
        raise ValueError("Portfolio calendar")
    fee = bps / 10_000
    cash = peak = last = INITIAL
    units = 0.0
    ledger, returns = [], []
    gross = 1.0
    changes = cycles = invested = underwater = longest = 0
    turnover = worst = 0.0

    # Build effective weights for the independent qtlib replay. A blocked fill
    # carries the old position. The final bar only marks the position to market.
    effective = [0] * len(targets)
    for t in range(first - 1, len(prices) - 2):
        effective[t] = targets[t] if tradable[t + 1] else effective[t - 1]
    reference = compare(prices, effective, bps)
    check = INITIAL
    for i in range(first, len(prices)):
        price, desired = prices[i], targets[i - 1]
        held = int(units > 0)
        invested += held
        net, turn, weight = reference[i]
        factor = 1 + net + turn * fee  # remove qtlib's delayed linear charge
        gross *= factor
        check *= factor

        action, charge, traded = "NONE", 0.0, 0.0
        if i == len(prices) - 1:
            action = "MARK"
        elif desired != held:
            if not tradable[i]:
                action = "BLOCKED"
            elif desired:
                action = "BUY"
                traded = cash / (1 + fee)
                charge = traded * fee
                units, cash = traded / price, 0.0
            else:
                action = "SELL"
                traded = units * price
                charge = traded * fee
                cash, units = traded - charge, 0.0
                cycles += 1

        if i < len(prices) - 1:
            next_weight = reference[i + 1][2]
            if next_weight != weight:
                check *= 1 / (1 + fee) if next_weight else 1 - fee
            if next_weight != int(units > 0):
                raise ArithmeticError(f"Position mismatch on bar {i}")
        equity = cash + units * price
        if weight != held or not math.isclose(check, equity, rel_tol=1e-10):
            raise ArithmeticError(f"Equity mismatch on bar {i}")
        peak = max(peak, equity)
        drawdown = 1 - equity / peak
        worst = max(worst, drawdown)
        underwater = underwater + 1 if drawdown > 0 else 0
        longest = max(longest, underwater)
        changes += int(traded > 0)
        turnover += traded / (equity + charge)
        returns.append(equity / last - 1)
        last = equity
        ledger.append(
            dict(
                signal=desired,
                held=held,
                action=action,
                quantity=units,
                notional=traded,
                cost=charge,
                cash=cash,
                equity=equity,
                drawdown_pct=100 * drawdown,
            )
        )
    marked = equity / INITIAL
    liquidation = marked * (1 - fee if units else 1)
    vol = stdev(returns)
    metrics = dict(
        gross_pct=100 * (gross - 1),
        net_pct=100 * (marked - 1),
        liquidated_pct=100 * (liquidation - 1) if tradable[-1] or not units else None,
        max_dd_pct=100 * worst,
        longest_underwater_days=longest,
        cagr_pct=100 * (marked ** (365 / (len(ledger) - 1)) - 1)
        if len(ledger) > 365
        else None,
        volatility_pct=100 * vol * math.sqrt(365),
        sharpe=mean(returns) / vol * math.sqrt(365) if vol else None,
        fills=changes,
        cycles=cycles,
        turnover=turnover,
        invested_pct=100 * invested / (len(ledger) - 1),
    )
    return metrics, ledger


def evaluate(series, first):
    summary, trace = [], []
    for symbol, bars in series.items():
        prices = [float(row["close"]) for row in bars]
        tradable = [row["tradable"] == "true" for row in bars]
        for family, windows in WINDOWS.items():
            for n in windows:
                weights = signals(prices, family, n)
                cut = (len(prices) + first) // 2
                if signals(prices[:cut], family, n) != weights[:cut]:
                    raise ArithmeticError("Future dependence")
                previous = None
                for bps in COSTS:
                    key = dict(symbol=symbol, rule=family, lookback=n, cost_bps=bps)
                    metrics, ledger = simulate(prices, weights, tradable, first, bps)
                    if previous and any(
                        a["equity"] + 1e-8 < b["equity"]
                        for a, b in zip(previous, ledger)
                    ):
                        raise ArithmeticError("Cost monotonicity")
                    previous = ledger
                    summary.append({**key, **metrics})
                    for i, row in enumerate(ledger, first):
                        trace.append(
                            dict(
                                **key,
                                signal_day=bars[i - 1]["day_utc"],
                                day_utc=bars[i]["day_utc"],
                                close=prices[i],
                                **row,
                            )
                        )
    hold = {
        (r["symbol"], r["cost_bps"]): r["net_pct"]
        for r in summary
        if r["rule"] == "hold"
    }
    for r in summary:
        r["vs_hold_pp"] = r["net_pct"] - hold[r["symbol"], r["cost_bps"]]
    return summary, trace
