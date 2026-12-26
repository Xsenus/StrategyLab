"""Causal development rules. Each item is a decision at close, never a fill."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import math

from portfolio import signals

SINGLE = ("sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout")
COMBOS = tuple(
    f"{left}-and-{right}" for i, left in enumerate(SINGLE) for right in SINGLE[i + 1 :]
)
FAMILIES = SINGLE + COMBOS


def _smooth(values, period, alpha):
    """SMA seed, then exponential updates. First result maps to period - 1."""
    if len(values) < period:
        return []
    # Preserve constant decimal inputs exactly when seeding two different EMAs.
    current = values[0] + math.fsum(v - values[0] for v in values[:period]) / period
    out = [current]
    for value in values[period:]:
        current += alpha * (value - current)
        out.append(current)
    return out


def _rsi(close, n):
    changes = [b - a for a, b in zip(close, close[1:])]
    gains = _smooth([max(d, 0) for d in changes], n, 1 / n)
    losses = _smooth([max(-d, 0) for d in changes], n, 1 / n)
    return [
        100 * gain / (gain + loss) if gain + loss else 50
        for gain, loss in zip(gains, losses)
    ]


def _macd(close, n):
    fast = round(12 * n / 26)
    short = _smooth(close, fast, 2 / (fast + 1))
    long = _smooth(close, n, 2 / (n + 1))
    # Align rolling averages on the first bar with a full long window.
    line = [a - b for a, b in zip(short[n - fast :], long)]
    signal = _smooth(line, 9, 2 / 10)
    return [v - avg for v, avg in zip(line[8:], signal)]


def _atr(close, high, low, n):
    ranges = [
        max(hi, prev) - min(lo, prev)
        for hi, lo, prev in zip(high, low, close[:1] + close[:-1])
    ]
    return _smooth(ranges, n, 1 / n)


def _bollinger(window):
    n = len(window)
    center = math.fsum(window) / n
    sigma = math.sqrt(math.fsum((p - center) ** 2 for p in window) / n)
    return center, sigma


_band_cache = ContextVar("bollinger_windows", default=None)


@contextmanager
def replay_windows():
    """Share only exact window statistics across successive prefix checks."""
    # The development series has 861 bars. Keep the bound fixed for longer inputs.
    cache = lru_cache(maxsize=1024)(_bollinger)
    token = _band_cache.set(cache)
    try:
        yield
    finally:
        _band_cache.reset(token)
        cache.cache_clear()


def _target(bars, close, family, n):
    if family in ("sma", "momentum"):
        return signals([b["close"] for b in bars], family, n)
    result = [0] * len(close)
    if family == "rsi":
        for i, value in enumerate(_rsi(close, n), n):
            result[i] = int(value > 55 and not math.isclose(value, 55, rel_tol=1e-14))
        return result
    if family == "macd":
        for i, histogram in enumerate(_macd(close, n), n + 7):
            result[i] = int(histogram > 0)
        return result
    if family in ("atr", "breakout"):
        high = _prices(bars, "high")
        low = _prices(bars, "low")
        if any(not lo <= c <= hi for lo, c, hi in zip(low, close, high)):
            raise ValueError("OHLC_RANGE")
        if family == "atr":
            atr = _atr(close, high, low, n)
    bands = _band_cache.get() if family == "bollinger" else None
    # Thresholds for these three strategies exclude the decision bar.
    held = 0
    for i in range(n, len(close)):
        if family == "atr":
            threshold = atr[i - n]  # ATR of bar i - 1
            change = close[i] - close[i - 1]
            enter, exit_ = change > threshold, change < -threshold
        elif family == "bollinger":
            window = close[i - n : i]
            center, sigma = _bollinger(window) if bands is None else bands(tuple(window))
            enter, exit_ = close[i] > center + 2 * sigma, close[i] <= center
        elif family == "breakout":
            upper, lower = max(high[i - n : i]), min(low[i - n : i])
            enter, exit_ = close[i] > upper, close[i] <= (upper + lower) / 2
        else:
            raise ValueError("INVALID_FAMILY")
        if enter:
            held = 1
        elif exit_:
            held = 0
        result[i] = held
    return result


def _prices(bars, field):
    try:
        values = [float(bar[field]) for bar in bars]
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("INVALID_PRICE") from exc
    if any(not math.isfinite(p) or p <= 0 for p in values):
        raise ValueError("INVALID_PRICE")
    return values


def strategy(bars, family, period) -> list[int]:
    """Return one 0/1 target per validated daily bar, with zero before readiness."""
    if family not in FAMILIES:
        raise ValueError("INVALID_FAMILY")
    if type(period) is not int or not 5 <= period <= 120:
        raise ValueError("INVALID_PERIOD")
    close = _prices(bars, "close")
    left, _, right = family.partition("-and-")
    first = _target(bars, close, left, period)
    if not right:
        return first
    second = _target(bars, close, right, period)
    return [x & y for x, y in zip(first, second, strict=True)]
