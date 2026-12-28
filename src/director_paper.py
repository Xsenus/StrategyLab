"""Frozen daily targets, shadow ledgers and evidence-based virtual replacement."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPSConnection
import time

import director_rules as rules
from director_lab import ASSETS, day, tape
import fleet_quotes as quotes
from fleet_basket import initial, step

DAY = timedelta(days=1)
MS = 86400000
WARM = rules.WARMUP + 1
MAX_POOL = 8
PERIOD = 10
BAN = 20


def fetch(day_utc, prior):
    """One exchange clock and one complete, synchronized daily batch."""
    end = date.fromisoformat(day_utc)
    first = date.fromisoformat(prior["last"]) + DAY if prior else end - WARM * DAY
    count = (end - first).days
    if end < date(2026, 12, 1) or not 1 <= count <= quotes.MAX_BATCH:
        raise ValueError("DIRECTOR_LAG")
    start = int(datetime.combine(first, datetime.min.time(), UTC).timestamp()) * 1000
    host = HTTPSConnection(quotes.HOST, timeout=10)
    try:
        clock = quotes._get(host, "/api/v3/time", 1024)
        t = clock.get("serverTime") if isinstance(clock, dict) else None
        if (
            type(t) is not int
            or abs(t - time.time() * 1000) > quotes.CLOCK_TOLERANCE_MS
            or t // MS != start // MS + count
        ):
            raise ValueError("DIRECTOR_DAY")
        bars = {}
        for a in ASSETS:
            path = (
                f"/api/v3/klines?symbol={a}USDT&interval=1d&startTime={start}"
                f"&endTime={start + count * MS - 1}&limit={count}"
            )
            raw = quotes._get(host, path, 1024 * count + 1024)
            bars[a] = [
                {k: r[k] for k in ("time_utc", "close", "tradable")}
                for r in quotes._bars(raw, start, count, MS)
            ]
        return bars
    finally:
        host.close()


def fresh():
    return dict(
        account=initial(ASSETS),
        equal=initial(ASSETS),
        active=None,
        age=0,
        bars={a: [] for a in ASSETS},
        pool={},
        banned={},
        pending=dict.fromkeys(ASSETS, 0),
        decisions=[],
        equity=[10000.0],
        events=[],
        steps=0,
        activeFills=0,
    )


def gain(path, n):
    return (path[-1] / path[-1 - n] - 1) * 100 if path[-1 - n] else -100


def pick(state):
    """Require a contemporaneous comparison, never a new backtest alone."""
    current = state["active"]
    if state["account"]["insolvent"]:
        return None, "insolvent"
    path = state["equity"]
    span = min(state["age"], 20)
    peak = max(path[-span - 1 :])
    ready = []
    for k, slot in state["pool"].items():
        if k == current or k in state["banned"] or slot["account"]["insolvent"]:
            continue
        if len(slot["equity"]) <= PERIOD or (current and span < PERIOD):
            continue
        rate = gain(slot["equity"], PERIOD)
        if rate > 0 and slot["account"]["fills"]:
            ready.append((rate, k))
    rate, leader = max(ready, default=(0, None))
    if current is None:
        return (leader, "recover") if leader else (None, "cash")
    if path[-1] <= 0.9 * peak:
        return leader, "drawdown"
    if leader and span >= PERIOD:
        score = gain(path, PERIOD)
        if score < 0 and rate - score >= 3 - 1e-10:
            return leader, "lagging"
        if span >= 20 and state["activeFills"] == 0 and not state["account"]["gross"]:
            return leader, "inactive"
    return current, "hold"


def select(state, key, reason, today):
    old = state["active"]
    if old != key:
        if old:
            state["banned"][old] = state["steps"] + BAN
        state["decisions"].append(
            dict(
                day=today,
                old=old,
                new=key,
                reason=reason,
                step=state["steps"],
                equity=state["account"]["equity"],
            )
        )
        state["age"] = state["activeFills"] = 0
        state["active"] = key
    state["reason"] = reason
    state["pending"] = (
        dict(state["pool"][key]["pending"]) if key else dict.fromkeys(ASSETS, 0)
    )


def propose(state, front):
    idx = len(state["bars"]["BTC"]) - 1
    added = 0
    for row in front:
        key = row["key"]
        if not row["eligible"] or key in state["pool"] or key in state["banned"]:
            continue
        if len(state["pool"]) >= MAX_POOL:
            # Keep proven alternatives. Retire at most one seasoned shadow per day.
            candidates = [
                (gain(slot["equity"], PERIOD), k)
                for k, slot in state["pool"].items()
                if k != state["active"] and len(slot["equity"]) > 20
            ]
            if added or not candidates:
                break
            del state["pool"][min(candidates)[1]]
        signals = rules.targets(state["bars"], row["gene"], start=idx)
        state["pool"][key] = dict(
            key=key,
            gene=row["gene"],
            name=row["name"],
            since=state["last"],
            start=idx,
            account=initial(ASSETS),
            equity=[10000.0],
            pending={a: v[idx] for a, v in signals.items()},
        )
        added += 1
        if added == 3:
            break


def advance(previous, batch, front, day_utc):
    if sorted(batch) != ASSETS:
        raise ValueError("DIRECTOR_ASSETS")
    state = deepcopy(previous) if previous else fresh()
    end = date.fromisoformat(day_utc)
    start = date.fromisoformat(previous["last"]) + DAY if previous else end - WARM * DAY
    n = (end - start).days
    if n < 1 or n > quotes.MAX_BATCH or end < date(2026, 12, 1):
        raise ValueError("DIRECTOR_ORDER")
    for a in ASSETS:
        if len(batch[a]) != n or any(
            r["time_utc"] != (start + i * DAY).isoformat() + "T00:00:00Z"
            for i, r in enumerate(batch[a])
        ):
            raise ValueError("DIRECTOR_GRID")
        state["bars"][a].extend(batch[a])
    stamps = state["bars"]["BTC"]
    state["last"] = day(stamps[-1])
    if previous:
        paths = {
            k: rules.targets(state["bars"], slot["gene"], start=slot["start"])
            for k, slot in state["pool"].items()
        }
        for j, (prices, live) in enumerate(tape(batch)):
            i = len(stamps) - n + j
            today = day(stamps[i])
            state["steps"] += 1
            state["age"] += 1
            state["banned"] = {
                k: v for k, v in state["banned"].items() if v > state["steps"]
            }
            fills = step(state["account"], prices, live, state["pending"], minutes=1440)
            step(
                state["equal"],
                prices,
                live,
                dict.fromkeys(ASSETS, 10000 // len(ASSETS)),
                minutes=1440,
            )
            state["activeFills"] += len(fills)
            state["events"] = (
                state["events"]
                + [dict(**r, day=today, rule=state["active"]) for r in fills]
            )[-90:]
            state["equity"].append(state["account"]["equity"])
            for k, slot in state["pool"].items():
                step(slot["account"], prices, live, slot["pending"], minutes=1440)
                slot["equity"].append(slot["account"]["equity"])
                slot["pending"] = {a: p[i] for a, p in paths[k].items()}
            select(state, *pick(state), today)
    # Today's research cannot win a past fill or bypass the probation period.
    propose(state, front)
    if not previous:
        first = next((row["key"] for row in front if row["eligible"]), None)
        select(state, first, "initial" if first else "cash", state["last"])
    return state
