"""Long-only spot execution for fractional targets at a one-close lag."""

from math import isclose, isfinite

INITIAL = 10_000.0
BPS = 10_000
EPS = 2e-15


def _validate(prices, tradable, targets, first, fee, slip):
    n = len(prices)
    if (
        type(first) is not int
        or not 1 <= first < n - 1
        or len(targets) != n
        or len(tradable) != n
    ):
        raise ValueError("CAPITAL_CALENDAR")
    if any(type(x) is not int or not 0 <= x < BPS for x in (fee, slip)):
        raise ValueError("CAPITAL_COST")
    if any(type(t) is not int or not 0 <= t <= BPS for t in targets):
        raise ValueError("CAPITAL_TARGET")
    if any(type(t) is not bool for t in tradable):
        raise ValueError("CAPITAL_TRADABLE")
    if any(type(p) not in (int, float) or not isfinite(p) or p <= 0 for p in prices):
        raise ValueError("CAPITAL_PRICE")


def simulate(prices, tradable, targets, first, fee=10, slip=5, *, audit=False):
    """Apply changed targets in basis points. Leave weights to drift between changes."""
    _validate(prices, tradable, targets, first, fee, slip)
    commission, impact = fee / BPS, slip / BPS
    buy = (1 + impact) * (1 + commission)
    sell = (1 - impact) * (1 - commission)
    cash = peak = INITIAL
    units = fees = slippage = turnover = exposure = worst = 0.0
    accepted = blocked = cycles = fills = 0
    last = len(prices) - 1
    ledger = []

    for i in range(first, last + 1):
        price, target = prices[i], targets[i - 1]
        value = units * price
        equity = cash + value
        action = "NONE"
        fill = notional = cost = loss = 0.0
        if i == last:
            action = "MARK"
        elif target != accepted:
            if not tradable[i]:
                blocked += 1
                action = "BLOCKED"
            else:
                accepted = target
                weight = target / BPS
                # The direction depends on the current mark, not the last order.
                gap = weight * cash - (1 - weight) * value
                if target in (0, BPS) or abs(weight - value / equity) > EPS:
                    buying = gap > 0
                    action = "BUY" if buying else "SELL"
                    scale = 1 + impact if buying else 1 - impact
                    fill = price * scale
                    factor = buy if buying else sell
                    # For signed mid-value change D, cash changes by -factor*D.
                    # Solve value + D = weight * (equity + (1-factor)*D).
                    divisor = (1 - weight) + weight * factor
                    traded = abs(gap) / divisor
                    notional = traded * scale
                    cost = notional * commission
                    loss = traded * impact
                    fees += cost
                    slippage += loss
                    turnover += notional / equity
                    fills += 1
                    cycles += int(target == 0)
                    # Avoid cancellation at the all-in / all-out boundaries.
                    equity = (cash + factor * value) / divisor
                    cash = (1 - weight) * equity
                    units = weight * equity / price
                    value = units * price
                    equity = cash + value
        if not isfinite(equity) or equity <= 0:
            raise ArithmeticError("CAPITAL_EQUITY")
        if i != last:
            exposure += value / equity
        if equity > peak:
            peak = equity
        drawdown = 1 - equity / peak
        if drawdown > worst:
            worst = drawdown
        if audit:
            ledger.append(
                dict(
                    targetBps=target,
                    action=action,
                    price=price,
                    fillPrice=fill,
                    notional=notional,
                    feePaid=cost,
                    slipPaid=loss,
                    quantity=units,
                    cash=cash,
                    equity=equity,
                    ddPct=100 * drawdown,
                )
            )

    metrics = dict(
        netPct=100 * (equity / INITIAL - 1),
        ddPct=100 * worst,
        cycles=cycles,
        fills=fills,
        feePaid=fees,
        slipPaid=slippage,
        turnoverPct=100 * turnover,
        exposurePct=100 * exposure / (last - first),
        blocked=blocked,
    )
    if not all(map(isfinite, metrics.values())):
        raise ArithmeticError("CAPITAL_METRICS")
    if audit:
        verify(prices, tradable, targets, first, fee, slip, metrics, ledger)
    return metrics, ledger


def _check(record, key, expected, tolerance=0.0):
    actual = record.get(key)
    if (
        type(actual) not in (int, float)
        or not isfinite(actual)
        or not isclose(actual, expected, rel_tol=1e-11, abs_tol=tolerance)
    ):
        raise ValueError("CAPITAL_AUDIT_" + key.upper())


def verify(prices, tradable, targets, first, fee, slip, metrics, ledger):
    """Reconstruct cash flows from successive quantities, without the sizing formula."""
    _validate(prices, tradable, targets, first, fee, slip)
    if len(ledger) != len(prices) - first:
        raise ValueError("CAPITAL_AUDIT_LENGTH")
    balance = peak = INITIAL
    quantity = charges = losses = volume = invested = worst = 0.0
    orders = exits = misses = previous = 0
    last = len(prices) - 1
    for i, row in enumerate(ledger, first):
        price, goal = prices[i], targets[i - 1]
        _check(row, "price", price)
        if row.get("targetBps") != goal:
            raise ValueError("CAPITAL_AUDIT_TARGET")
        for field in ("quantity", "cash", "notional", "feePaid", "slipPaid"):
            x = row.get(field)
            if type(x) not in (float, int) or not isfinite(x) or x < 0:
                raise ValueError("CAPITAL_AUDIT_BALANCE")
        before = balance + quantity * price
        action = "NONE"
        if i == last:
            action = "MARK"
        elif goal != previous:
            if not tradable[i]:
                action = "BLOCKED"
                misses += 1
            else:
                previous = goal
                delta = goal / BPS - quantity * price / before
                if goal in (0, BPS) or abs(delta) > EPS:
                    action = "BUY" if goal == BPS or delta > 0 else "SELL"
        if row.get("action") != action:
            raise ValueError("CAPITAL_AUDIT_ACTION")

        changed = row["quantity"] - quantity
        if action in ("BUY", "SELL"):
            direction = 1 if action == "BUY" else -1
            if direction * changed <= 0:
                raise ValueError("CAPITAL_AUDIT_DIRECTION")
            execution = price * (BPS + direction * slip) / BPS
            trade = abs(changed) * execution
            charge = trade * fee / BPS
            lost = abs(changed) * price * slip / BPS
            expected_cash = balance - direction * trade - charge
            # Cancellation is possible when differencing two large holdings.
            tolerance = 1e-12 * before
            _check(row, "fillPrice", execution)
            _check(row, "notional", trade, tolerance)
            _check(row, "feePaid", charge, tolerance if fee else 0)
            _check(row, "slipPaid", lost, tolerance if slip else 0)
            _check(row, "cash", expected_cash, tolerance)
            if (goal == BPS and row["cash"] != 0) or (
                goal == 0 and row["quantity"] != 0
            ):
                raise ValueError("CAPITAL_AUDIT_RESIDUAL")
            _check(row, "equity", before - charge - lost, tolerance)
            _check(row, "quantity", row["equity"] * goal / BPS / price)
            orders += 1
            exits += int(not row["quantity"])
            charges += charge
            losses += lost
            volume += trade / before
        else:
            if changed or balance != row["cash"]:
                raise ValueError("CAPITAL_AUDIT_MOVEMENT")
            for field in ("fillPrice", "notional", "feePaid", "slipPaid"):
                _check(row, field, 0)
        balance, quantity = row["cash"], row["quantity"]
        wealth = balance + quantity * price
        _check(row, "equity", wealth)
        if i != last:
            invested += quantity * price / wealth
        peak = max(peak, wealth)
        decline = 100 * (peak - wealth) / peak
        _check(row, "ddPct", decline, 1e-10)
        worst = max(worst, decline)

    if any(
        type(metrics.get(k)) is not int or metrics[k] != count
        for k, count in (("fills", orders), ("cycles", exits), ("blocked", misses))
    ):
        raise ValueError("CAPITAL_AUDIT_COUNTS")
    _check(metrics, "netPct", 100 * (wealth - INITIAL) / INITIAL, 1e-9)
    _check(metrics, "ddPct", worst, 1e-9)
    _check(metrics, "turnoverPct", 100 * volume, 1e-9)
    _check(metrics, "exposurePct", 100 * invested / (last - first), 1e-9)
    _check(metrics, "feePaid", charges, 1e-9)
    _check(metrics, "slipPaid", losses, 1e-9)
