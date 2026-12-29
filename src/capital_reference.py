"""Decimal reference for the two ledgers of a capital trace, independent of the simulator."""

from decimal import Decimal as D
from math import isfinite


INITIAL = D(10000)
BPS = D(10000)
EPS = D("2e-15")
RETURN_LIMIT = D("1e-10")  # Absolute difference of returns, in fractions, not percent.
ZERO = D(0)


class Difference(ValueError):
    """Diagnostics contain only fixed labels and calculated timestamps."""


def check(ok, *where):
    if not ok:
        raise Difference(*where)


def number(value, *where):
    check(type(value) in (float, int) and isfinite(value), *where)
    return D(str(value))


def compare(record, field, expected, *where, scale=1):
    """For quantities, compare their marked values in quote currency."""
    actual = number(record[field], *where, field)
    gap = abs(actual - expected)
    if field in ("feePaid", "slipPaid", "quantity", "cash", "equity", "fillPrice"):
        check(actual >= 0 and (expected != 0 or actual == 0), *where, field)
    if field in ("netPct", "basePct", "scenarioPct", "stressPct", "meanDeltaPp", "deltaPp"):
        check(gap / 100 < RETURN_LIMIT, *where, field)
    elif field == "fillPrice":
        check(gap <= abs(expected) * D("1e-11"), *where, field)
    else:
        check(gap * scale <= D("1e-8") + abs(expected) * scale * D("1e-11"), *where, field)
    return gap


def trade_value(cash, value, weight, multiplier):
    """Bisect signed mid-price volume until the post-cost risky share reaches weight."""
    if not weight:
        return -value
    if weight == 1:
        return cash / multiplier
    low, high = (-value, ZERO) if value > weight * (cash + value) else (ZERO, cash / multiplier)
    for _ in range(128):
        middle = (low + high) / 2
        held = value + middle
        remaining = cash - middle * multiplier
        if held < weight * (remaining + held):
            low = middle
        else:
            high = middle
    return (low + high) / 2


class Account:
    """Start each test month with cash. Never update from the reported balances."""

    def __init__(self, spec):
        self.fee = D(spec["feeBps"]) / BPS
        self.slip = D(spec["slipBps"]) / BPS
        self.cash = self.equity = self.peak = INITIAL
        self.units = self.worst = self.exposure = self.turnover = ZERO
        self.fees = self.slippage = ZERO
        self.fills = self.cycles = self.blocked = self.accepted = 0

    def step(self, price, tradable, target, last):
        value = self.units * price
        before = self.cash + value
        action = "MARK" if last else "NONE"
        fill = change = charge = loss = ZERO
        if not last and self.accepted != target:
            if not tradable:
                self.blocked += 1
                action = "BLOCKED"
            else:
                self.accepted = target
                weight = D(target) / BPS
                diff = weight - value / before
                if target in (0, 10000) or abs(diff) > EPS:
                    direction = 1 if diff > 0 else -1
                    action = "BUY" if direction > 0 else "SELL"
                    fill = price * (1 + direction * self.slip)
                    factor = fill / price * (1 + direction * self.fee)
                    amount = trade_value(self.cash, value, weight, factor)
                    change = amount / price
                    paid = change * fill
                    charge = abs(paid) * self.fee
                    loss = abs(amount) * self.slip
                    self.units = ZERO if target == 0 else self.units + change
                    self.cash = ZERO if target == 10000 else self.cash - paid - charge
                    self.fills += 1
                    self.cycles += int(target == 0)
                    self.turnover += abs(paid) / before
                    self.fees += charge
                    self.slippage += loss

        self.equity = self.cash + self.units * price
        if not last:
            self.exposure += self.units * price / self.equity
        self.peak = max(self.peak, self.equity)
        self.worst = max(self.worst, 1 - self.equity / self.peak)
        return dict(action=action, fillPrice=fill, quantityChange=change, quantity=self.units,
                    feePaid=charge, slipPaid=loss, cash=self.cash, equity=self.equity)

    def verify(self, metrics, count, *where):
        for key in ("fills", "cycles", "blocked"):
            check(type(metrics[key]) is int and metrics[key] == getattr(self, key), *where, key)
        net = (self.equity / INITIAL - 1) * 100
        gap = compare(metrics, "netPct", net, *where) / 100
        for key, value in dict(ddPct=self.worst*100, feePaid=self.fees, slipPaid=self.slippage,
                               turnoverPct=self.turnover*100, exposurePct=self.exposure*100/(count-1)).items():
            compare(metrics, key, value, *where)
        return net, gap
