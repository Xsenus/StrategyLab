"""Correlation-capped training budgets and a paper-only signed USDT ledger."""

from fractions import Fraction
from math import fsum, isfinite, sqrt

INITIAL = 10_000.0
BPS = 10_000
ASSET_CAP = 4_000
GROUP_CAP = 6_000
CORRELATION = 0.75
BORROW_BPS_DAY = 2
MARGIN_RESET = 0.9
EPS = 1e-13


def _assets(keys):
    if (
        not 1 <= len(keys) <= 12
        or any(type(a) is not str or not a for a in keys)
        or len(keys) != len(set(keys))
    ):
        raise ValueError("BASKET_ASSETS")
    return sorted(keys)


def _price(p):
    return type(p) in (float, int) and 1e-12 <= p <= 1e16


def _distribute(budget, scores, caps):
    """Proportional water filling with exact largest-remainder rounding."""
    weights = dict.fromkeys(scores, 0)
    active = [a for a in scores if scores[a] > 0 and caps[a]]
    while active and budget:
        total = sum(scores[a] for a in active)
        shares = {a: budget * scores[a] / total for a in active}
        limited = [a for a in active if shares[a] >= caps[a]]
        if limited:
            for a in limited:
                weights[a] = caps[a]
                budget -= weights[a]
                active.remove(a)
        else:
            for a in active:
                weights[a] = int(shares[a])
                budget -= weights[a]
            order = sorted(active, key=lambda a: (weights[a] - shares[a], a))
            for a in order[:budget]:
                weights[a] += 1
            break
    return weights


def _normalized(prices):
    changes = [b / a - 1 for a, b in zip(prices, prices[1:])]
    mean = fsum(changes) / len(changes)
    centered = [x - mean for x in changes]
    norm = sqrt(fsum(x * x for x in centered))
    if norm <= 1e-14:
        return None
    return [x / norm for x in centered]


def allocate(prices, merit):
    """Input columns must cover the same training closes and no test rows."""
    if (
        type(prices) is not dict
        or type(merit) is not dict
        or prices.keys() != merit.keys()
    ):
        raise ValueError("BASKET_KEYS")
    assets = _assets(prices)
    n = None
    vectors = {}
    scores = {}
    for a in assets:
        col = prices[a]
        if (
            not isinstance(col, (list, tuple))
            or len(col) < 3
            or n not in (None, len(col))
            or any(not _price(p) for p in col)
        ):
            raise ValueError("BASKET_HISTORY")
        n = len(col)
        score = merit[a]
        if not _valid(score):
            raise ValueError("BASKET_MERIT")
        vectors[a] = _normalized(col)
        scores[a] = Fraction(score) if score > 0 and vectors[a] else Fraction()
    matrix = {a: {a: 1.0} for a in assets}
    for i, a in enumerate(assets):
        for b in assets[:i]:
            u, v = vectors[a], vectors[b]
            rho = fsum(x * y for x, y in zip(u, v, strict=True)) if u and v else 0.0
            matrix[a][b] = matrix[b][a] = min(1.0, max(-1.0, rho))
    groups = []
    seen = set()
    for a in assets:
        if a in seen:
            continue
        group = [a]
        seen.add(a)
        for b in group:
            for c in assets:
                if c not in seen and abs(matrix[b][c]) >= CORRELATION:
                    seen.add(c)
                    group.append(c)
        groups.append(sorted(group))
    totals = {g[0]: sum(scores[a] for a in g) for g in groups}
    caps = {
        g[0]: min(GROUP_CAP, ASSET_CAP * sum(scores[a] > 0 for a in g)) for g in groups
    }
    pools = _distribute(BPS, totals, caps)
    weights = {}
    for g in groups:
        weights.update(
            _distribute(
                pools[g[0]], {a: scores[a] for a in g}, dict.fromkeys(g, ASSET_CAP)
            )
        )
    return dict(
        weightsBps=weights,
        cashBps=BPS - sum(weights.values()),
        correlations=matrix,
        groups=groups,
    )


def initial(assets):
    if not isinstance(assets, (list, tuple)):
        raise ValueError("BASKET_ASSETS")
    keys = _assets(assets)
    return dict(
        cash=INITIAL,
        equity=INITIAL,
        freeCash=INITIAL,
        positions=dict.fromkeys(keys, 0.0),
        accepted=dict.fromkeys(keys, 0),
        peak=INITIAL,
        ddPct=0.0,
        fills=0,
        cycles=0,
        feePaid=0.0,
        slipPaid=0.0,
        borrowPaid=0.0,
        shortNotional=0.0,
        gross=0.0,
        insolvent=False,
        deficit=0.0,
        marginCalls=0,
    )


def _rates(minutes, fee, slip):
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("BASKET_TIME")
    if any(type(x) is not int or not 0 <= x <= 1000 for x in (fee, slip)):
        raise ValueError("BASKET_COSTS")
    rate = fee / BPS
    impact = slip / BPS
    return (
        BORROW_BPS_DAY * minutes / (1440 * BPS),
        impact + (1 + impact) * rate,
        impact + (1 - impact) * rate,
    )


def _single(before, old, target, buy, sell, forced):
    """Solve target value = w * (equity - cost) for a single moving leg."""
    w = target / BPS
    if forced:
        w = -MARGIN_RESET if old < 0 else MARGIN_RESET
    gap = w * before - old
    if w and abs(gap) <= EPS * before:
        return old
    k = buy if gap > 0 else -sell
    return w * max(0.0, (before + k * old) / (1 + w * k))


def _batch(before, values, orders, accepted, tradable, buy, sell, margin):
    moving = [
        a
        for a in values
        if tradable[a] and (orders[a] != accepted[a] or (margin and values[a]))
    ]
    if not moving:
        return {}
    if len(values) == 1:
        a = moving[0]
        return {
            a: _single(
                before, values[a], orders[a], buy, sell, orders[a] == accepted[a]
            )
        }

    # Frozen positions, including blocked exits, reserve their full marked
    # notional. Fit all remaining orders simultaneously, without asset priority.
    gross = fsum(map(abs, values.values()))
    reserved = fsum(abs(v) for a, v in values.items() if a not in moving)
    weights = {
        a: orders[a] / BPS
        if orders[a] != accepted[a]
        else MARGIN_RESET * values[a] / gross
        for a in moving
    }
    size = fsum(map(abs, weights.values()))
    if not size:
        return dict.fromkeys(moving, 0.0)

    def scale(nav):
        return min(nav, max(0.0, nav - reserved) / size)

    # The cost slope is bounded by max(buy,sell) < 1. The lower bracket
    # never spends funds needed to pay for trades or cover frozen notional.
    lo, hi = 0.0, before
    for _ in range(55):
        nav = (lo + hi) * 0.5
        factor = scale(nav)
        cost = 0.0
        for a, w in weights.items():
            diff = w * factor - values[a]
            cost += diff * buy if diff > 0 else -diff * sell
        if nav + cost <= before:
            lo = nav
        else:
            hi = nav
    factor = scale(lo)
    desired = {a: w * factor for a, w in weights.items()}
    return {
        a: values[a] if v and abs(v - values[a]) <= EPS * before else v
        for a, v in desired.items()
    }


def _valid(x):
    return type(x) in (float, int) and -1e300 <= x <= 1e300


def _check(account, prices, tradable, orders, mark_only):
    if type(account) is not dict or type(account.get("positions")) is not dict:
        raise ValueError("BASKET_ACCOUNT")
    positions = account["positions"]
    assets = _assets(positions)
    if any(
        type(row) is not dict or row.keys() != positions.keys()
        for row in (prices, tradable, orders, account.get("accepted"))
    ):
        raise ValueError("BASKET_KEYS")
    if (
        type(mark_only) is not bool
        or any(type(v) is not bool for v in tradable.values())
        or any(not _price(p) for p in prices.values())
    ):
        raise ValueError("BASKET_BAR")
    if (
        any(type(x) is not int or not -BPS <= x <= BPS for x in orders.values())
        or sum(map(abs, orders.values())) > BPS
    ):
        raise ValueError("BASKET_BUDGET")
    if (
        any(not _valid(v) for v in positions.values())
        or any(
            type(x) is not int or not -BPS <= x <= BPS
            for x in account["accepted"].values()
        )
        or type(account.get("insolvent")) is not bool
        or any(
            not _valid(account.get(k)) or account[k] < 0
            for k in (
                "equity",
                "peak",
                "shortNotional",
                "ddPct",
                "feePaid",
                "slipPaid",
                "borrowPaid",
            )
        )
        or not _valid(account.get("cash"))
        or any(
            type(account.get(k)) is not int or account[k] < 0
            for k in ("fills", "cycles", "marginCalls")
        )
        or account["peak"] < INITIAL
    ):
        raise ValueError("BASKET_ACCOUNT")
    return assets


def step(
    account, prices, tradable, orders, *, minutes, fee=10, slip=5, mark_only=False
):
    """Consume prior-close targets. The caller owns clock, lag and persistence."""
    borrow, buy, sell = _rates(minutes, fee, slip)
    assets = _check(account, prices, tradable, orders, mark_only)
    if account["insolvent"]:
        return []
    units = account["positions"].copy()
    accepted = account["accepted"].copy()
    borrowed = account["shortNotional"] * borrow
    cash = account["cash"] - borrowed
    values = {a: units[a] * prices[a] for a in assets}
    before = cash + fsum(values.values())
    gross = fsum(map(abs, values.values()))
    if not isfinite(before) or not isfinite(gross):
        raise ArithmeticError("BASKET_MARK")
    margin = gross > before * (1 + EPS)
    desired = (
        {}
        if mark_only or before <= 0
        else _batch(before, values, orders, accepted, tradable, buy, sell, margin)
    )
    fills = []
    cycles = 0
    for a, new in desired.items():
        old = values[a]
        accepted[a] = orders[a] if new else 0
        delta = new - old
        if not delta:
            continue
        side = 1 if delta > 0 else -1
        units[a] = new / prices[a]
        price = prices[a] * (1 + side * slip / BPS)
        cost = abs(delta) * (1 + side * slip / BPS) * (fee / BPS)
        loss = abs(delta) * (slip / BPS)
        cash -= delta + abs(delta) * (buy if side > 0 else sell)
        cycles += int(old != 0 and old * new <= 0)
        fills.append(
            dict(
                asset=a,
                action="BUY" if side > 0 else "SELL",
                price=price,
                quantity=abs(delta) / prices[a],
                fee=cost,
                slip=loss,
            )
        )
    if -EPS * max(1.0, abs(before)) <= cash < 0:
        cash = 0.0
    values = {a: units[a] * prices[a] for a in assets}
    nav = cash + fsum(values.values())
    if not isfinite(nav) or not all(map(isfinite, units.values())):
        raise ArithmeticError("BASKET_MARK")
    # Limited-liability simulation. Freeze forever, keep the uncovered deficit
    # explicit and never inject funds or synthesize a favorable exit quote.
    insolvent = nav <= 0
    deficit = max(0.0, -nav)
    if insolvent:
        units = dict.fromkeys(assets, 0.0)
        accepted = dict.fromkeys(assets, 0)
        cash = nav = 0.0
        values = units
    peak = max(account["peak"], nav)
    gross = fsum(map(abs, values.values()))
    account.update(
        positions=units,
        accepted=accepted,
        cash=cash,
        equity=nav,
        peak=peak,
        freeCash=max(0.0, nav - gross),
        ddPct=max(account["ddPct"], 100 * (1 - nav / peak)),
        gross=gross,
        shortNotional=fsum(-v for v in values.values() if v < 0),
        fills=account["fills"] + len(fills),
        cycles=account["cycles"] + cycles,
        feePaid=account["feePaid"] + fsum(row["fee"] for row in fills),
        slipPaid=account["slipPaid"] + fsum(row["slip"] for row in fills),
        borrowPaid=account["borrowPaid"] + borrowed,
        insolvent=insolvent,
        deficit=deficit,
        marginCalls=account["marginCalls"] + int(margin and not mark_only),
    )
    return fills


def screen(prices, tradable, targets, first, *, minutes, fee=10, slip=5):
    """Fast one-market specialization of step. The last bar only marks."""
    borrow, buy, sell = _rates(minutes, fee, slip)
    n = len(prices)
    if (
        type(first) is not int
        or not 1 <= first < n - 1
        or len(targets) != n
        or len(tradable) != n
        or any(not _price(x) for x in prices)
        or any(type(x) is not bool for x in tradable)
        or any(type(x) is not int or not -BPS <= x <= BPS for x in targets)
    ):
        raise ValueError("BASKET_SERIES")
    cash = peak = nav = INITIAL
    quantity = short = worst = 0.0
    fills = cycles = accepted = 0
    for i in range(first, n):
        target = targets[i - 1]
        if not target and not quantity:
            continue
        price = prices[i]
        cash -= short * borrow
        value = quantity * price
        nav = cash + value
        if nav <= 0:
            nav = 0.0
            worst = 100.0
            break
        if (
            i < n - 1
            and tradable[i]
            and (target != accepted or abs(value) > nav * (1 + EPS))
        ):
            new = _single(nav, value, target, buy, sell, target == accepted)
            accepted = target if new else 0
            delta = new - value
            if delta:
                fills += 1
                cycles += int(value != 0 and value * new <= 0)
                cash -= delta + abs(delta) * (buy if delta > 0 else sell)
                if -EPS * max(1.0, nav) <= cash < 0:
                    cash = 0.0
                quantity = new / price
                value = quantity * price
                nav = cash + value
                if nav <= 0:
                    nav = 0.0
                    worst = 100.0
                    break
        if not isfinite(nav):
            raise ArithmeticError("BASKET_MARK")
        short = -value if value < 0 else 0.0
        if nav > peak:
            peak = nav
        else:
            worst = max(worst, 100 * (1 - nav / peak))
    return dict(
        netPct=100 * (nav / INITIAL - 1), ddPct=worst, cycles=cycles, fills=fills
    )
