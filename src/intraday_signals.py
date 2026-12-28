"""Per-fold signal cache and dual-cost screening on validated minute aggregates."""

from decimal import Context, Decimal, localcontext

import indicators
import strategy_catalog as catalog
from evolution import FEE, STRESS, WARMUP, inputs
from intraday_regimes import detect
from portfolio import INITIAL


GATES = {
    "all": None,
    "calm": {"up", "down", "range"},
    "no_down": {"up", "range"},
    "up": {"up"},
    "range": {"range"},
}


def ema(close, n):
    """Enclose the exact rational EMA with outward integer rounding.

    A new price lies above the updated EMA iff it exceeds the old one.
    Repeated prices preserve the sign. Resolve ambiguous boundaries exactly.
    """
    out = bytearray(len(close))
    if len(close) < n:
        return out
    unit = 10**15
    total = sum(close[:n])
    lo, hi = total * unit // n, (total * unit + n - 1) // n
    out[n - 1] = close[n - 1] * n > total
    for i in range(n, len(close)):
        price = close[i] * unit
        if price > hi:
            out[i] = 1
        elif price > lo:
            if close[i] == close[i - 1]:
                out[i] = out[i - 1]
            else:
                out[i] = catalog._ema(close[: i + 1], n)[-1]
        lo = ((n - 1) * lo + 2 * price) // (n + 1)
        hi = ((n - 1) * hi + 2 * price + n) // (n + 1)
    return out


class Signals:
    def __init__(self, bars):
        self.bars = bars
        self.prices, self.tradable = inputs(bars)
        self.states = detect(bars)
        self.close, self.high, self.low, self.volume = (
            catalog._ticks(bars, key) for key in ("close", "high", "low", "volume")
        )
        self.cache = {}

    def component(self, name, n):
        key = name, n
        if key not in self.cache:
            if name in indicators.SINGLE:
                raw = indicators._target(self.bars, self.prices, name, n)
            elif name == "volume":
                raw = catalog._volume(self.close, self.volume, n)
            elif name == "stochastic":
                raw = catalog._stochastic(self.close, self.high, self.low, n)
            elif name == "obv":
                raw = catalog._obv(self.close, self.volume, n)
            elif name == "reversion":
                raw = catalog._reversion(self.close, n)
            elif name == "ema":
                raw = ema(self.close, n)
            else:
                raise ValueError("INTRADAY_COMPONENT")
            self.cache[key] = bytes(raw)
        return self.cache[key]

    def target(self, family, n, gate):
        if (
            family not in catalog.FAMILIES
            or type(n) is not int
            or not 5 <= n <= 120
            or gate not in GATES
        ):
            raise ValueError("INTRADAY_GENE")
        first, _, second = family.partition("-and-")
        raw = self.component(first, n)
        if second:
            raw = bytes(
                a & b for a, b in zip(raw, self.component(second, n), strict=True)
            )
        allowed = GATES[gate]
        if allowed is None:
            return raw
        return bytes(x and s in allowed for x, s in zip(raw, self.states, strict=True))

    def score(self, *candidate):
        return screen(self.prices, self.tradable, self.target(*candidate))


def screen(prices, tradable, targets):
    """Carry two independent Decimal balances. Trading decisions are identical."""
    with localcontext(Context(prec=50)):
        fee, stress = Decimal(FEE) / 10000, Decimal(STRESS) / 10000
        base = high_cost = Decimal(str(INITIAL))
        peak = marked = INITIAL
        worst = 0.0
        invested = False
        cycles = 0
        last = len(prices) - 1
        for i in range(WARMUP, len(prices)):
            price = prices[i]
            desired = targets[i - 1]
            if i < last and tradable[i] and desired != invested:
                p = Decimal(str(price))
                if desired:
                    base = base / (1 + fee) / p
                    high_cost = high_cost / (1 + stress) / p
                else:
                    base *= p
                    high_cost *= p
                    base -= base * fee
                    high_cost -= high_cost * stress
                    cycles += 1
                invested = bool(desired)
                marked = float(base)
            equity = marked * price if invested else marked
            if equity > peak:
                peak = equity
            else:
                worst = max(worst, 1 - equity / peak)
        stressed = float(high_cost) * (prices[-1] if invested else 1)
        return dict(
            netPct=100 * (equity / INITIAL - 1),
            stressPct=100 * (stressed / INITIAL - 1),
            ddPct=100 * worst,
            cycles=cycles,
        )
