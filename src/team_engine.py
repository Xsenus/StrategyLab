"""Independent 4h round trips. Prices are in USDT, results in opening equity units."""

from datetime import datetime, timedelta
from numbers import Real

import numpy as np

HORIZON = 48
BAR = timedelta(minutes=5)
FEE = 0.001
SLIP = 0.0005
MAINTENANCE = 0.01  # Constant simulation assumption, not a broker tier.


def _grid(spot, perp):
    """The two feeds timestamp the beginning of each interval."""
    if len(spot) != len(perp) or len(spot) <= HORIZON:
        raise ValueError("TEAM_GRID")
    stamp = spot[0]["time_utc"]
    first = datetime.fromisoformat(stamp)
    if first.minute % 5 or first.second or first.microsecond:
        raise ValueError("TEAM_GRID")
    expected = first
    for s, f in zip(spot, perp, strict=True):
        t = s["time_utc"]
        if (
            not isinstance(t, str)
            or len(t) != 20
            or not t.endswith("Z")
            or t[10] != "T"
            or t != f["time_utc"]
            or datetime.fromisoformat(t) != expected
        ):
            raise ValueError("TEAM_GRID")
        if s["tradable"] not in ("true", "false") or type(f["tradable"]) is not bool:
            raise ValueError("TEAM_TRADABLE")
        expected += BAR


def _column(rows, name):
    if any(isinstance(row[name], (bool, np.bool_)) for row in rows):
        raise ValueError("TEAM_NUMBER")
    values = np.array([row[name] for row in rows], dtype=float)
    if (
        values.ndim != 1
        or not np.isfinite(values).all()
        or (name != "funding" and (values <= 0).any())
    ):
        raise ValueError("TEAM_NUMBER")
    return values


def prepare(spot, perp, entries):
    """Entry indices name execution closes, not signal bars. No overlapping trades."""
    raw = np.asarray(entries)
    if (
        raw.ndim != 1
        or raw.size == 0
        or raw.dtype.kind not in "iu"
        or (raw >= len(spot) - HORIZON).any()
        or (raw < 0).any()
        or any(isinstance(i, (bool, np.bool_)) for i in entries)
    ):
        raise ValueError("TEAM_ENTRIES")
    entry = raw.astype(np.intp)
    if (np.diff(entry) < HORIZON).any():
        raise ValueError("TEAM_ENTRIES")
    try:
        _grid(spot, perp)
        price = _column(spot, "close")
        low = _column(spot, "low")
        trade = _column(perp, "close")
        mark = _column(perp, "mark")
        high = _column(perp, "high")
        floor = _column(perp, "low")
        rate = _column(perp, "funding")
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("TEAM_CANDLE") from exc
    if (low > price).any() or (floor > mark).any() or (mark > high).any():
        raise ValueError("TEAM_RANGE")

    # Column zero marks the instant after entry. Extremes and funding on the
    # entry bar are already in the past. Shared boundaries are processed once.
    indices = entry[:, None] + np.arange(HORIZON + 1)
    end = indices[:, -1]
    spot_low = low[indices]
    spot_low[:, 0] = price[entry]
    mark_high = high[indices]
    mark_high[:, 0] = mark[entry]
    live_spot = np.array([row["tradable"] == "true" for row in spot])
    live_short = np.array([row["tradable"] for row in perp])
    with np.errstate(over="raise", divide="raise", invalid="raise"):
        # Rates belong to the interval containing the event. Use the mark
        # already known at its opening, never the next close or a future high.
        payments = rate[indices[:, 1:]] * (mark[indices[:, :-1]] / trade[entry, None])
        funding = np.zeros(indices.shape)
        funding[:, 1:] = np.cumsum(payments, axis=1)
        return dict(
            spot_entry=live_spot[entry],
            spot_exit=live_spot[end],
            short_entry=live_short[entry],
            short_exit=live_short[end],
            spot_final=price[end] / price[entry],
            short_final=trade[end] / trade[entry],
            spot_low=spot_low / price[entry, None],
            mark_high=mark_high / trade[entry, None],
            funding=funding,
        )


def payoff(prepared, spot_weight, short_weight, cost=1, *, intrabar=False):
    """Return one vector per metric. A positive funding amount pays the short."""
    if not all(
        isinstance(x, Real) and not isinstance(x, bool) and np.isfinite(x)
        for x in (spot_weight, short_weight, cost)
    ):
        raise ValueError("TEAM_WEIGHTS")
    s, f, c = map(float, (spot_weight, short_weight, cost))
    drag = c * (FEE + SLIP)
    if min(s, f, c) < 0 or s + f > 1 or f > 0.60 or drag >= 1:
        raise ValueError("TEAM_WEIGHTS")
    scale = max(1.0, (s + f) * (1 + drag))
    s, f = s / scale, f / scale
    with np.errstate(over="raise", divide="raise", invalid="raise"):
        return _settle(prepared, s, f, c, drag, intrabar)


def _settle(p, s, f, c, drag, intrabar):
    active = ((s == 0) | p["spot_entry"]) & ((f == 0) | p["short_entry"]) & (s + f > 0)
    # Fully paid spot units are separate. Unspent cash covers short losses.
    cash = max(0.0, 1 - s * (1 + drag))
    high = p["mark_high"]
    path = f * (1 - high + p["funding"] - drag * (1 + high))
    breach = (f > 0) & (cash + path <= MAINTENANCE * f * high)
    forced = breach.any(axis=1)
    stop = np.where(forced, breach.argmax(axis=1), HORIZON)
    points = np.arange(stop.size), stop
    # No hindsight cancellation of an open position if its scheduled exit
    # is unavailable. A mark-based margin settlement is independent of fills.
    blocked = ((s > 0) & ~p["spot_exit"]) | ((f > 0) & ~forced & ~p["short_exit"])
    if np.any(active & blocked):
        raise ValueError("TEAM_EXIT")

    short_exit = np.where(forced, high[points], p["short_final"])
    funding = f * p["funding"][points]
    spot_exit = p["spot_final"]
    turnover = s * (1 + spot_exit) + f * (1 + short_exit)
    short_pnl = f * (1 - short_exit - drag * (1 + short_exit)) + funding
    liquidated = forced | ((f > 0) & (short_pnl <= -cash))
    paid = np.maximum(-cash, short_pnl)
    net = s * (spot_exit - 1 - drag * (1 + spot_exit)) + paid
    # The short stops accruing after the first breach. Low spot and high
    # mark within one bar are combined as a conservative path envelope.
    short_path = np.where(
        np.arange(HORIZON + 1) <= stop[:, None], np.maximum(-cash, path), paid[:, None]
    )
    low = p["spot_low"]
    path = s * (low - 1 - drag * (1 + low)) + short_path
    worst = path.min(axis=1)
    adverse = np.maximum(0.0, -np.minimum(worst, net))
    result = dict(
        net=np.where(active, np.maximum(-1.0, net), 0.0),
        fee=np.where(active, turnover * FEE * c, 0.0),
        slip=np.where(active, turnover * SLIP * c, 0.0),
        funding=np.where(active, funding, 0.0),
        liquidated=active & liquidated,
        active=active,
        adverse=np.where(active, np.minimum(1.0, adverse), 0.0),
    )
    if intrabar:
        # Keep signed P&L so a concurrent gain can offset the other leg's loss.
        result["intrabar"] = np.where(active[:, None], np.maximum(-1.0, path), 0.0)
    return result
