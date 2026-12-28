"""Hourly USD-M simulation. One independent position per decision slot."""

from numbers import Integral, Real

import numpy as np


WEIGHT = 0.25
FEE = 0.001
SLIP = 0.0005
RESERVE = 0.0003
MAX_HOLD = 12


def _prices(bars, indices):
    """The feed owns the calendar. Validate only the requested execution windows."""
    data = []
    length = None
    for field in ("open", "high", "low", "close"):
        column = np.asarray(bars[field])
        if column.ndim != 1 or column.dtype.kind not in "fiu":
            raise ValueError("FORWARD_OHLC")
        if length is None:
            length = len(column)
            if indices.size and indices[-1, -1] >= length:
                raise ValueError("FORWARD_WINDOW")
        if length != len(column):
            raise ValueError("FORWARD_OHLC")
        values = column[indices].astype(np.float64, copy=False)
        if not np.isfinite(values).all() or (values <= 0).any():
            raise ValueError("FORWARD_OHLC")
        data.append(values)
    opened, high, low, close = data
    if (np.minimum(opened, close) < low).any() or (
        np.maximum(opened, close) > high
    ).any():
        raise ValueError("FORWARD_OHLC")
    return data


def simulate(bars, entries, atr, side, stop, take, trail, hold, cost=1):
    """Enter on open[entries]. ATR must already be known before each opening.

    Both directions use a positive ATR in price units. Prices are pre-cost.
    net, adverse and costs are fractions of equity before the position.
    """
    if (
        any(
            not isinstance(x, Real) or isinstance(x, bool) or not np.isfinite(x)
            for x in (side, stop, take, trail, cost)
        )
        or side not in (-1, 1)
        or min(stop, take) <= 0
        or trail < 0
        or not 0 <= cost * (FEE + SLIP) < 1
        or not isinstance(hold, Integral)
        or isinstance(hold, bool)
        or not 1 <= hold <= MAX_HOLD
    ):
        raise ValueError("FORWARD_PARAMS")
    ids, atr = np.asarray(entries), np.asarray(atr)
    if (
        ids.ndim != 1
        or (ids.size and ids.dtype.kind not in "iu")
        or atr.shape != ids.shape
        or atr.dtype.kind not in "fiu"
        or not np.isfinite(atr).all()
        or (atr <= 0).any()
    ):
        raise ValueError("FORWARD_ENTRIES")
    ids = ids.astype(np.intp, copy=False)
    hold = int(hold)
    if (
        (ids < 0).any()
        or (np.diff(ids) < hold).any()
        or (ids.size and ids[-1] > np.iinfo(np.intp).max - hold)
    ):
        raise ValueError("FORWARD_WINDOW")
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        hours = np.arange(hold)
        prices = _prices(bars, ids[:, None] + hours)
        return _settle(
            prices,
            hours,
            atr.astype(np.float64, copy=False)[:, None],
            int(side),
            float(stop),
            float(take),
            float(trail),
            float(cost),
        )


def _settle(prices, hours, atr, side, stop, take, trail, cost):
    opened, high, low, close = prices
    entry = opened[:, :1]
    # Orient prices so higher is favorable to either side.
    good, bad = (high, low) if side == 1 else (-low, -high)
    at_open = opened if side == 1 else -opened
    base = at_open[:, :1] - stop * atr
    target = at_open[:, :1] + take * atr
    floor = np.broadcast_to(base, opened.shape)
    if trail and len(hours) > 1:
        # The current candle's favorable extreme is unavailable until it closes.
        floor = floor.copy()
        best = np.maximum.accumulate(good[:, :-1], axis=1)
        floor[:, 1:] = np.maximum(base, best - trail * atr)
    stopped = bad <= floor
    reached = good >= target
    event = stopped | reached
    event[:, -1] = True  # Time exit only if no barrier was hit, even on this bar.
    last = event.argmax(axis=1)
    pick = np.arange(len(last)), last
    stop_fill = np.minimum(at_open, floor)
    reason = np.where(
        stopped[pick],
        np.where(floor[pick] > base[:, 0], "trail", "stop"),
        np.where(reached[pick], "take", "time"),
    )
    exit_price = np.where(
        stopped[pick],
        side * stop_fill[pick],
        np.where(reached[pick], side * target[:, 0], close[pick]),
    )
    # For target-only exits assume the unfavorable extreme came first, except
    # for a fill at the open. Ignore all intrabar movement after a stop fill.
    worst = np.where(stopped, stop_fill, np.where(at_open >= target, target, bad))
    drag = cost * (FEE + SLIP)
    reserve = cost * RESERVE * (1 + hours // 8)
    relative = exit_price / entry[:, 0]
    costs = WEIGHT * (drag * (1 + relative) + reserve[last])
    net = WEIGHT * side * (relative - 1) - costs
    mark = side * worst / entry
    loss = WEIGHT * (side * (1 - mark) + drag * (1 + mark) + reserve)
    # Only the prefix of each trade up to its actual exit matters.
    draw = np.max(loss, axis=1, where=hours <= last[:, None], initial=0.0)
    return dict(
        net=np.maximum(net, -1.0),
        adverse=np.minimum(1.0, np.maximum(draw, -net)),
        bars=last + 1,
        reason=reason,
        entry=entry[:, 0].copy(),
        exit=exit_price,
        costs=costs,
    )
