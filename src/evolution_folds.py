"""Rolling selection on 12 calendar months, then one unseen UTC quarter."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
import math

START = date(2019, 1, 1)
END = date(2021, 1, 1)
BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}
ARMS = ("genetic", "random", "hold")


def _calendar(bars, frame):
    """Require the complete regular timeline, including non-tradable slots."""
    if type(frame) is not str or frame not in BARS_PER_DAY:
        raise ValueError("INVALID_WALK_FRAME")
    count = BARS_PER_DAY[frame]
    if type(bars) is not list or len(bars) != (END - START).days * count:
        raise ValueError("INVALID_WALK_CALENDAR")
    at = datetime(START.year, 1, 1, tzinfo=UTC)
    step = timedelta(hours=24 // count)
    for bar in bars:
        if type(bar) is not dict or bar.get("time_utc") != at.strftime(
            "%Y-%m-%dT%H:00:00Z"
        ):
            raise ValueError("INVALID_WALK_CALENDAR")
        at += step
    return count


def _validate(result, size):
    if type(result) is not dict or result.keys() != set(ARMS):
        raise ValueError("INVALID_WALK_ARMS")
    for row in result.values():
        if type(row) is not dict:
            raise ValueError("INVALID_WALK_RESULT")
        for field in ("netPct", "ddPct", "stressPct"):
            x = row.get(field)
            if type(x) not in (float, int) or not math.isfinite(x):
                raise ValueError("INVALID_WALK_METRIC")
        if (
            type(row.get("cycles")) is not int
            or not 0 <= row["cycles"] <= size // 2
            or not 0 <= row["ddPct"] <= 100
            or min(row["netPct"], row["stressPct"]) < -100
        ):
            raise ValueError("INVALID_WALK_RESULT")


def _summary(results, arm):
    # Each quarter begins with fresh cash and ends marked to market. These
    # independent account returns do not make up a continuous equity curve.
    rows = [r[arm] for r in results]
    return dict(
        meanPct=math.fsum(row["netPct"] for row in rows) / len(rows),
        wins=sum(r[arm]["netPct"] > r["hold"]["netPct"] for r in results),
        stressWins=sum(r[arm]["stressPct"] > r["hold"]["stressPct"] for r in results),
        cycles=sum(row["cycles"] for row in rows),
        worstPct=min(row["netPct"] for row in rows),
        worstDdPct=max(row["ddPct"] for row in rows),
    )


def walk(bars, frame, select, assess):
    """Fit afresh for each 2020 quarter. End dates are exclusive.

    select receives only past bars and a 1-based quarter number. assess uses
    that history as warm-up and starts each test arm with the same fresh cash.
    Neither callback receives bars after the current test quarter.
    """
    per_day = _calendar(bars, frame)
    folds = []
    for index, month in enumerate((1, 4, 7, 10), 1):
        train_start = date(2019, month, 1)
        test_start = date(2020, month, 1)
        end = date(2020, month + 3, 1) if month < 10 else END
        left, cut, right = (
            (day - START).days * per_day for day in (train_start, test_start, end)
        )
        # Canonical candle fields are scalars. Keep callback edits local,
        # even for bars that will appear in the next training window.
        train = [row.copy() for row in bars[left:cut]]
        selection = deepcopy(select(train, index))
        if (
            type(selection) is not dict
            or not {"winner", "randomWinner"} <= selection.keys()
        ):
            raise ValueError("INVALID_WALK_SELECTION")
        warmup = [row.copy() for row in bars[left:cut]]
        test = [row.copy() for row in bars[cut:right]]
        result = deepcopy(assess(warmup, test, deepcopy(selection)))
        _validate(result, right - cut)
        folds.append(
            dict(
                index=index,
                trainStart=train_start.isoformat(),
                trainEnd=test_start.isoformat(),
                testStart=test_start.isoformat(),
                testEnd=end.isoformat(),
                selection=selection,
                result=result,
            )
        )
    results = [fold["result"] for fold in folds]
    return dict(folds=folds, summary={arm: _summary(results, arm) for arm in ARMS})
