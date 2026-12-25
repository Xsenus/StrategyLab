"""Locate a replay discrepancy without publishing either report or its values."""

from datetime import date
import re

from search import compact
from vision import DAY, SCORE, VALIDATION_END, DataError

TRADE = ("signal", "action", "close", "fee", "cash", "quantity", "equity")
DAILY = ("prices", "curve", "hold")


def variant_rows(summary):
    rows = summary["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 160:
        raise DataError("RESTORE_CONTENTS")
    index = {}
    for row in rows:
        key = row["id"]
        if (not re.fullmatch(r"(BTC|ETH)-[a-z]{2,12}(-and-[a-z]{2,12})?-[0-9]{1,3}", key)
                or key in index):
            raise DataError("RESTORE_CONTENTS")
        index[key] = row
    return index


def calendar(report):
    first = date.fromisoformat(report["first"])
    last = date.fromisoformat(report["last"])
    count = report["days"]
    if not (SCORE <= first <= last < VALIDATION_END
            and type(count) is int and count == (last - first).days + 1):
        raise ValueError("Invalid calendar")
    return [str(first + i * DAY) for i in range(count)]


def events(detail, days, key):
    if (detail["id"] != key or not isinstance(detail["trades"], list)
            or len(detail["trades"]) > len(days)
            or any(not isinstance(detail[k], list) or len(detail[k]) != len(days) for k in DAILY)):
        raise ValueError("Invalid series")
    trades = {}
    previous = ""
    for item in detail["trades"]:
        day = item["day"]
        if not (previous < day <= days[-1] and day >= days[0]
                and str(date.fromisoformat(day)) == day and set(item) == {"day", *TRADE}):
            raise ValueError("Invalid trade calendar")
        trades[day] = item
        previous = day
    return trades


def first_day(left, right, days, key):
    old, new = events(left, days, key), events(right, days, key)
    # Compare JSON scalars by type as well as value (False, 0 and 0.0 differ).
    for i, day in enumerate(days):
        if compact(left["prices"][i]) != compact(right["prices"][i]):
            return day, "prices"
        if (day in old) != (day in new):
            return day, "trade"
        if day in old:
            for field in TRADE:
                if compact(old[day][field]) != compact(new[day][field]):
                    return day, "trade." + field
        for field in ("curve", "hold"):
            if compact(left[field][i]) != compact(right[field][i]):
                return day, field
    return None


def locate(summary, rebuilt, read_pair):
    """Call read_pair only for changed detail hashes and validated common IDs."""
    try:
        days = calendar(rebuilt)
        if calendar(summary) != days:
            return dict(scope="summary", field="calendar")
        old, new = variant_rows(summary), variant_rows(rebuilt)
        if old.keys() != new.keys():
            return dict(scope="summary", field="variants")
    except (ValueError, KeyError, TypeError, OverflowError):
        return dict(scope="summary", field="unavailable")

    first = aggregate = None
    for key in sorted(old):
        try:
            if old[key]["hash"] == new[key]["hash"]:
                continue
            left, right = read_pair(key, old[key]["hash"], new[key]["hash"])
            point = first_day(left, right, days, key)
            if point:
                candidate = (point[0], key, point[1])
                if first is None or candidate < first:
                    first = candidate
            elif not aggregate:
                changed = next((name for name in ("metrics", "stress", "late")
                                if compact(left[name]) != compact(right[name])), "other")
                aggregate = dict(scope="detail", variant=key, field=changed)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            # One missing detail prevents claiming a first day across the grid.
            return dict(scope="detail", variant=key, field="unavailable")
    if first:
        return dict(scope="day", day=first[0], variant=first[1], field=first[2])
    if aggregate:
        return aggregate
    for field in ("bootstrap", "research", "rows"):
        if summary.get(field) != rebuilt.get(field):
            return dict(scope="summary", field=field)
    return dict(scope="summary", field="other")
