"""Closed catalog for language proposals. No change to the registered study."""

import re
from itertools import combinations

import indicators

SINGLE = indicators.SINGLE + ("reversion", "volume", "stochastic", "ema", "obv")
COMBOS = tuple(f"{a}-and-{b}" for a, b in combinations(SINGLE, 2))
FAMILIES = SINGLE + COMBOS

LABELS = {
    "sma": "SMA",
    "momentum": "Импульс",
    "rsi": "RSI",
    "macd": "MACD",
    "bollinger": "Боллинджер",
    "atr": "ATR",
    "breakout": "Пробой",
    "reversion": "Возврат к среднему",
    "volume": "Рост на объёме",
    "stochastic": "Стохастик",
    "ema": "EMA",
    "obv": "Баланс объёма",
}
RULES = {
    "sma": "Закрытие выше простой средней за окно.",
    "momentum": "Закрытие выше цены N дней назад.",
    "rsi": "RSI Уайлдера выше 55.",
    "macd": "Линия MACD выше сигнальной EMA за 9 дней.",
    "bollinger": "Вход выше верхней полосы за прошлое окно. Выход на средней или ниже.",
    "atr": "Вход при росте больше вчерашнего ATR. Выход при таком же превышении вниз.",
    "breakout": "Вход выше максимума прошлого окна. Выход на середине диапазона или ниже.",
    "reversion": "Вход ниже нижней полосы за прошлое окно (2σ). Выход на средней или выше.",
    "volume": "Закрытие выросло за день и объём превысил средний за предыдущие N дней.",
    "stochastic": "Вход при пересечении %K уровня 20 снизу. Выход при %K от 80 или нулевом диапазоне.",
    "ema": "Закрытие выше экспоненциальной средней за N дней.",
    "obv": "За N дней объём на росте превысил объём на падении.",
}

_NUMBER = re.compile(r"[0-9]{1,16}(?:\.[0-9]{1,12})?")


def _ticks(bars, field):
    """Represent daily-v1 values exactly, including tiny signed-volume differences."""
    out = []
    error = "INVALID_VOLUME" if field == "volume" else "INVALID_PRICE"
    for bar in bars:
        value = bar.get(field)
        if type(value) not in (str, int, float) or not _NUMBER.fullmatch(str(value)):
            raise ValueError(error)
        whole, _, fraction = str(value).partition(".")
        units = int(whole + fraction.ljust(12, "0"))
        if not units and field != "volume":
            raise ValueError(error)
        out.append(units)
    return out


def _reversion(close, n):
    target = [0] * len(close)
    held = 0
    total = sum(close[:n])
    squares = sum(v * v for v in close[:n])
    for i in range(n, len(close)):
        # Compare against mean - 2 sigma without rounding either threshold.
        gap = total - n * close[i]
        dispersion = n * squares - total * total
        if gap <= 0:
            held = 0
        elif gap * gap > 4 * dispersion:
            held = 1
        target[i] = held
        total += close[i] - close[i - n]
        squares += close[i] ** 2 - close[i - n] ** 2
    return target


def _stochastic(close, high, low, n):
    target = [0] * len(close)
    was_low = False
    held = 0
    for i in range(n - 1, len(close)):
        floor = min(low[i - n + 1 : i + 1])
        width = max(high[i - n + 1 : i + 1]) - floor
        # 5 * (C - L) / (H - L) is %K / 20. Flat windows reset both states.
        scaled = 5 * (close[i] - floor)
        if width == 0 or scaled >= 4 * width:
            held = 0
        elif was_low and scaled > width:
            held = 1
        was_low = width > 0 and scaled <= width
        target[i] = held
    return target


def _ema(close, n):
    target = [0] * len(close)
    # Exact rational recurrence over the bounded development history.
    numerator, denominator = sum(close[:n]), n
    for i in range(n - 1, len(close)):
        if i >= n:
            numerator = (n - 1) * numerator + 2 * close[i] * denominator
            denominator *= n + 1
        target[i] = int(close[i] * denominator > numerator)
    return target


def _volume(close, volume, n):
    target = [0] * len(close)
    total = sum(volume[:n])
    for i in range(n, len(close)):
        target[i] = int(close[i] > close[i - 1] and n * volume[i] > total)
        total += volume[i] - volume[i - n]
    return target


def _obv(close, volume, n):
    signed = [0] * len(close)
    target = [0] * len(close)
    balance = 0
    for i in range(1, len(close)):
        direction = (close[i] > close[i - 1]) - (close[i] < close[i - 1])
        signed[i] = direction * volume[i]
        balance += signed[i]
        if i >= n:
            balance -= signed[i - n]
            target[i] = int(balance > 0)
    return target


def strategy(bars, family, period) -> list[int]:
    """Emit a binary target at each close from a validated series in date order."""
    if type(family) is not str or family not in FAMILIES:
        raise ValueError("INVALID_FAMILY")
    if type(period) is not int or not 5 <= period <= 120:
        raise ValueError("INVALID_PERIOD")
    if not isinstance(bars, (list, tuple)) or any(
        not isinstance(b, dict) for b in bars
    ):
        raise ValueError("INVALID_BARS")
    names = family.split("-and-")
    close = _ticks(bars, "close")
    if any(k in ("stochastic", "atr", "breakout") for k in names):
        high, low = _ticks(bars, "high"), _ticks(bars, "low")
        if any(not lo <= c <= hi for lo, c, hi in zip(low, close, high, strict=True)):
            raise ValueError("OHLC_RANGE")
    if any(k in ("volume", "obv") for k in names):
        volume = _ticks(bars, "volume")

    def component(name):
        if name in indicators.SINGLE:
            return indicators.strategy(bars, name, period)
        if name == "reversion":
            return _reversion(close, period)
        if name == "stochastic":
            return _stochastic(close, high, low, period)
        if name == "ema":
            return _ema(close, period)
        if name == "volume":
            return _volume(close, volume, period)
        if name == "obv":
            return _obv(close, volume, period)
        raise ValueError("INVALID_FAMILY")

    first = component(names[0])
    if len(names) == 1:
        return first
    second = component(names[1])
    return [a & b for a, b in zip(first, second, strict=True)]
