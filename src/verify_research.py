"""Independent, offline reconciliation of a long-only research simulation."""

from decimal import Decimal, localcontext
from math import isclose, isfinite


def _check(record, field, expected, day=None):
    # The emitter uses binary floating point. Allow cancellation near zero for
    # percentages, but never accept a residual position or fee instead of zero.
    actual = record.get(field)
    tolerance = 1e-9 if field.endswith("_pct") else 0.0
    if (
        actual is None
        or not isfinite(actual)
        or not isclose(actual, float(expected), rel_tol=1e-10, abs_tol=tolerance)
    ):
        suffix = f"_{day}" if day is not None else ""
        raise ValueError(f"AUDIT_{field.upper()}{suffix}")


def verify(prices, weights, tradable, first, bps, metrics, ledger):
    """Verify a full run against the exact targets passed to the simulator.

    Raise ValueError at the first discrepancy. The optional trailing number in
    an error code is the zero-based bar index in the original price series.
    """
    try:
        with localcontext() as ctx:
            ctx.prec = 34
            _reconcile(prices, weights, tradable, first, bps, metrics, ledger)
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ValueError("AUDIT_FORMAT") from exc


def _reconcile(prices, weights, tradable, first, bps, metrics, ledger):
    n = len(prices)
    if (
        type(first) is not int
        or not 1 <= first < n - 1
        or len(weights) != n
        or len(tradable) != n
        or len(ledger) != n - first
    ):
        raise ValueError("AUDIT_CALENDAR")
    if (
        not isfinite(bps)
        or not 0 <= bps < 10_000
        or any(not isfinite(p) or p <= 0 for p in prices)
        or any(w not in (0, 1) for w in weights)
        or any(t not in (False, True) for t in tradable)
    ):
        raise ValueError("AUDIT_INPUT")

    # Start flat after warmup. Recover current wealth only from price ratios
    # and fill multipliers, without carrying over the simulator's cash or units.
    start = Decimal(10_000)
    rate = Decimal(str(bps)) / 10_000
    equity = high = start
    turnover = worst = Decimal(0)
    previous = Decimal(str(prices[first - 1]))
    position = buys = sells = 0
    for i, row in enumerate(ledger, first):
        price = Decimal(str(prices[i]))
        target = int(weights[i - 1])
        if row.get("signal") != target or row.get("held") != position:
            raise ValueError(f"AUDIT_TIMING_{i}")

        before = equity * price / previous if position else equity
        previous = price
        action = "NONE"
        notional = Decimal(0)
        if i == n - 1:
            action = "MARK"
        elif position != target:
            if not tradable[i]:
                action = "BLOCKED"
            elif target:
                action = "BUY"
                notional = before / (1 + rate)
                buys += 1
                position = 1
            else:
                action = "SELL"
                notional = before
                sells += 1
                position = 0
        if row.get("action") != action:
            raise ValueError(f"AUDIT_ACTION_{i}")

        fee = notional * rate
        equity = before - fee
        turnover += notional / before
        high = max(equity, high)
        drawdown = (high - equity) * 100 / high
        worst = max(worst, drawdown)
        _check(row, "notional", notional, i)
        _check(row, "cost", fee, i)
        _check(row, "quantity", equity / price if position else 0, i)
        _check(row, "cash", 0 if position else equity, i)
        _check(row, "equity", equity, i)
        _check(row, "drawdown_pct", drawdown, i)

    _check(metrics, "net_pct", (equity - start) * 100 / start)
    _check(metrics, "max_dd_pct", worst)
    _check(metrics, "turnover", turnover)
    if metrics.get("fills") != buys + sells or metrics.get("cycles") != sells:
        raise ValueError("AUDIT_COUNTS")
    if any(v is not None and not isfinite(v) for v in metrics.values()):
        raise ValueError("AUDIT_METRIC")
