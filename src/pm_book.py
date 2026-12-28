"""Daily long-only ranking, settlement and forward-only portfolio accounting."""

from datetime import date, timedelta
import math
import numpy as np

COST = 0.0015  # 10 bps commission, 5 bps slippage, on both buys and sells
BASE = 10_000.0
WARMUP = 60
HOLD = 90


class Tape:
    def __init__(self, data, day):
        self.names = sorted(data)
        n = len(data[self.names[0]])
        end = date.fromisoformat(day)
        self.dates = [(end - timedelta(days=n - i)).isoformat() for i in range(n)]
        if len(self.names) != 50 or n < HOLD + WARMUP + 90:
            raise ValueError("PM_CALENDAR")
        for rows in data.values():
            if len(rows) != n or any(
                row["time_utc"] != d + "T00:00:00Z"
                or row["tradable"] not in ("true", "false")
                for d, row in zip(self.dates, rows)
            ):
                raise ValueError("PM_SYNC")

        def field(key):
            return np.array(
                [[float(r[key]) for r in data[a]] for a in self.names]
            ).T.copy()

        self.close = field("close")
        self.volume = field("volume")
        self.live = np.array(
            [[r["tradable"] == "true" for r in data[a]] for a in self.names]
        ).T.copy()
        if not (
            np.isfinite(self.close).all()
            and (self.close > 0).all()
            and np.isfinite(self.volume).all()
            and (self.volume >= 0).all()
        ):
            raise ValueError("PM_QUOTES")
        self.cut = n - HOLD
        self.turn = np.zeros_like(self.volume)
        for i in range(29, n):
            self.turn[i] = self.volume[i - 29 : i + 1].mean(axis=0)
        rank = np.argsort(-self.turn, kind="stable", axis=1)
        self.liquid = (np.argsort(rank, axis=1) < 30) & self.live & (self.turn > 0)
        self.order = rank[-1]
        # Cross-sectional ranks alone cannot detect a broad sell-off.
        breadth = np.zeros(n)
        breadth[30:] = np.mean(self.close[30:] > self.close[:-30], axis=1)
        self.scale = np.where(breadth < 0.35, 0.25, np.where(breadth < 0.60, 0.5, 1.0))
        self.relative = np.ones_like(self.close)
        self.relative[1:] = self.close[1:] / self.close[:-1]

    def signals(self, scores):
        live = self.liquid[: len(scores)]
        if scores.shape != live.shape or not np.isfinite(scores).all():
            raise ValueError("PM_SCORE")
        rank = np.argsort(np.where(live, -scores, np.inf), axis=1, kind="stable")
        # No positive score => no holding. Do not increase sizes on thin days.
        return (
            ((np.argsort(rank, axis=1) < 5) & live & (scores > 0)).astype(float)
            * self.scale[: len(scores), None]
            / 5
        )

    def regime(self):
        changes = self.close[-1] / self.close[-31] - 1
        breadth = float(np.mean(changes > 0))
        median = float(np.median(changes))
        vol = float(np.std(np.mean(self.relative[-30:] - 1, axis=1)))
        if breadth < 0.35 or median < -0.08 or vol > 0.045:
            code, ceiling = "defense", 0.25
        elif breadth >= 0.6 and median > 0 and vol < 0.03:
            code, ceiling = "trend", 0.75
        else:
            code, ceiling = "mixed", 0.5
        return dict(
            code=code,
            ceiling=ceiling,
            breadth=breadth,
            medianPct=100 * median,
            volPct=100 * vol,
        )


def settle(positions, cash, live, target, cost=COST):
    """Dollar positions at the new close. Scale purchases down to available cash."""
    if target is None:
        return positions, cash, 0.0, 0, False
    nav = float(positions.sum()) + cash
    # A weight is a fraction of equity *after* costs. The contraction factor
    # is at most 0.003 even in the double-cost scenario.
    equity = nav
    for _ in range(7):
        projected = nav - cost * float(np.abs(target * equity - positions).sum())
        if abs(equity - projected) < 1e-11:
            break
        equity = projected
    delta = target * equity - positions
    delta[np.abs(delta) < 1e-8] = 0.0
    if (np.abs(delta[~live]) > 1e-9).any():
        return positions, cash, 0.0, 0, True
    sales = np.maximum(-delta, 0)
    buys = np.maximum(delta, 0)
    funds = cash + float(sales.sum()) * (1 - cost)
    needed = float(buys.sum()) * (1 + cost)
    if needed > funds:
        buys *= max(0, funds) / needed
    amount = float((buys + sales).sum())
    return (
        positions - sales + buys,
        max(0.0, funds - float(buys.sum()) * (1 + cost)),
        amount * cost,
        int(np.count_nonzero(buys + sales > 1e-8)),
        False,
    )


def simulate(tape, signals, start, stop, cost=COST):
    """Fresh account per partition. Targets for the first fill use only the prior close."""
    holdings = np.zeros(len(tape.names))
    cash = BASE
    path = [BASE]
    fills = blocked = 0
    costs = 0.0
    equal = np.full(len(tape.names), 1 / len(tape.names))
    for i in range(start, stop):
        # Match the live daily cadence. A newer close supersedes a blocked target.
        pending = signals[i - 1] if signals is not None else equal
        holdings, cash, fee, count, wait = settle(
            holdings * tape.relative[i], cash, tape.live[i], pending, cost
        )
        blocked += int(wait)
        costs += fee
        fills += count
        path.append(float(holdings.sum()) + cash)
    curve = np.asarray(path)
    returns = curve[1:] / curve[:-1] - 1
    return dict(
        netPct=(path[-1] / BASE - 1) * 100,
        ddPct=float((1 - curve / np.maximum.accumulate(curve)).max() * 100),
        costs=costs,
        fills=fills,
        blocked=blocked,
    ), returns


def fresh():
    return dict(
        equity=BASE,
        cash=BASE,
        holdings={},
        peak=BASE,
        costs=0.0,
        fills=0,
        steps=0,
        drawdownPct=0.0,
        events=[],
        blocked=0,
        stopped=False,
    )


def accrue(tape, prior):
    """Execute yesterday's intent exactly once. Missed research days create no orders."""
    if prior is None:
        return fresh()
    account = {**prior}
    amounts = np.array([prior["holdings"].get(a, 0.0) for a in tape.names])
    target = np.array([prior["pending"].get(a, 0.0) for a in tape.names])
    if not np.isfinite(target).all() or target.min() < 0 or target.sum() > 1 + 1e-9:
        raise ValueError("PM_TARGET")
    start = tape.dates.index(prior["last"]) + 1
    if start >= len(tape.dates):
        raise ValueError("PM_ORDER")
    for i in range(start, len(tape.dates)):
        before = amounts * tape.relative[i]
        amounts, cash, cost, n, wait = settle(
            before, account["cash"], tape.live[i], target
        )
        if not wait:
            target = None
        equity = float(amounts.sum()) + cash
        if not math.isfinite(equity) or equity <= 0:
            raise ValueError("PM_BALANCE")
        peak = max(account["peak"], equity)
        dd = (1 - equity / peak) * 100
        halted = account["stopped"] or dd >= 10
        if halted:
            target = np.zeros(len(amounts))
        if n:
            deals = [
                dict(asset=a, amount=float(new - old))
                for a, old, new in zip(tape.names, before, amounts)
                if abs(new - old) > 1e-8
            ]
            account["events"] = (
                account["events"]
                + [dict(day=tape.dates[i], trades=deals, cost=cost, equity=equity)]
            )[-20:]
        account.update(
            peak=peak,
            drawdownPct=dd,
            stopped=halted,
            steps=account["steps"] + 1,
            equity=equity,
            cash=cash,
            fills=account["fills"] + n,
            costs=account["costs"] + cost,
            blocked=account["blocked"] + int(wait),
        )
    account["holdings"] = {a: float(v) for a, v in zip(tape.names, amounts) if v > 0}
    return account


def allocate(
    tape, rows, paths, signals, regime, policy, account, *, shadow=False, style="risk"
):
    """Diversify across uncorrelated strategies. Every limit is a ceiling, never a quota."""
    budget = min(
        regime["ceiling"],
        {"cash": 0.0, "cautious": 0.25, "balanced": 0.50, "broad": 0.75}[policy],
    )
    selected = []
    refused = []
    if account["stopped"]:
        budget = 0.0
    ordered = (
        rows
        if style == "risk"
        else sorted(rows, key=lambda r: (r["test"]["ddPct"], -r["stressPct"], r["key"]))
    )
    for row in ordered:
        if not (row["research"] if shadow else row["passed"]):
            continue
        key = row["key"]
        if budget <= 0 or not signals[key][-1].any():
            continue
        corr = [
            abs(float(np.corrcoef(paths[key], paths[other])[0, 1]))
            for other in selected
        ]
        if any(not math.isfinite(r) or r >= 0.75 for r in corr):
            refused.append(key)
            continue
        selected.append(key)
        if len(selected) == 5:
            break
    inv = [
        1 / max(float(np.std(paths[k])), 0.002) if style == "risk" else 1.0
        for k in selected
    ]
    weights = {k: min(0.30, budget * v / sum(inv)) for k, v in zip(selected, inv)}
    raw = sum(
        (signals[k][-1] * w for k, w in weights.items()), np.zeros(len(tape.names))
    )
    capped = np.minimum(raw, 0.10)
    for k, w in weights.items():
        # Attribute the final dollar cap proportionally to overlapping strategies.
        weights[k] = w * float(
            (
                signals[k][-1]
                * np.divide(capped, raw, out=np.zeros_like(raw), where=raw > 0)
            ).sum()
        )
    pending = {a: float(v) for a, v in zip(tape.names, capped) if v > 0}
    return dict(
        **{
            k: v
            for k, v in account.items()
            if k not in ("last", "pending", "weights", "budget", "refused")
        },
        pending=pending,
        weights=weights,
        budget=budget,
        refused=refused,
        last=tape.dates[-1],
    )
