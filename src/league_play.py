"""Closed-hour strategy tournament with signed perpetual funding and NSGA-II."""

from datetime import date
import numpy as np
import forward_exits as execution
from league_formula import signals
import league_nsga as nsga
from search_checkpoint import compact
from vision import sha

SPACE = dict(
    formula=tuple(range(8)),
    direction=(-1, 1),
    level=(0.05, 0.10, 0.20, 0.30, 0.45),
    stop=(1.5, 2.5, 4.0),
    take=(2.0, 4.0, 6.0),
    trail=(0.0, 2.0, 3.0),
    hold=(4, 8, 12),
)
POPULATION = 32
GENERATIONS = 5


def stamp(day):
    return (day - date(1970, 1, 1)).days * 86400


def until(bars, day):
    n = int(np.searchsorted(bars["time"], stamp(day)))
    if n == 0 or bars["time"][n - 1] != stamp(day) - 3600:
        raise ValueError("LEAGUE_END")
    return {k: v[:n] for k, v in bars.items()}


def prefix(bars):
    # Use a separate digest for each field to make lengths and types unambiguous.
    return sha(
        compact({k: sha(np.asarray(v, dtype="<f8").tobytes()) for k, v in bars.items()})
    )


def trade(bars, ids, atr, side, gene, *, with_risk=False):
    """Reuse execution prices, replacing the generic reserve with signed rates."""
    fills = execution.simulate(
        bars, ids, atr, side, gene["stop"], gene["take"], gene["trail"], gene["hold"]
    )
    # Funding is attributed to the opening of its UTC hour. Exclude entry
    # hour. An open position participates up to and including its exit hour.
    hours = np.arange(1, execution.MAX_HOLD)
    live = hours[None, :] < fills["bars"][:, None]
    idx = ids[:, None] + np.where(live, hours, 0)
    # Missing scheduled rates are separately marked and charged to both
    # directions, never interpreted as a known rate of zero.
    signed = np.where(bars["funding_gap"][idx], -0.001, -side * bars["funding"][idx])
    flow = np.where(live, signed * bars["open"][idx], 0.0)
    rate = execution.WEIGHT * flow.sum(axis=1) / fills["entry"]
    ratio = fills["exit"] / fills["entry"]
    friction = execution.WEIGHT * (1 + ratio) * (execution.FEE + execution.SLIP)
    gross = side * execution.WEIGHT * (ratio - 1)
    # Stress doubles only traded costs. Historical payments never change.
    result = (
        np.maximum(-1.0, gross + rate - friction),
        np.maximum(-1.0, gross + rate - 2 * friction),
        rate,
        friction,
    )
    if not with_risk:
        return result

    # Track excursions relative to the last settled peak. A terminal stop
    # (including a gap) or delayed time exit ends exposure at its fill.
    offset = np.arange(execution.MAX_HOLD)
    inside = offset < fills["bars"][:, None]
    path = ids[:, None] + np.where(inside, offset, 0)
    terminal = np.arange(len(ids)), fills["bars"] - 1
    extreme = bars["low" if side > 0 else "high"][path].copy()
    exits = fills["exit"]
    reason = fills["reason"]
    instant = np.isin(reason, ["stop", "trail"]) | (fills["bars"] > gene["hold"])
    instant |= (reason == "take") & (side * (bars["open"][path[terminal]] - exits) >= 0)
    extreme[terminal] = np.where(instant, exits, extreme[terminal])
    ratio = extreme / fills["entry"][:, None]
    cumulative = np.cumsum(np.pad(flow, ((0, 0), (1, 0))), axis=1)
    raw = side * (ratio - 1) + cumulative / fills["entry"][:, None]
    charges = (1 + ratio) * (execution.FEE + execution.SLIP)
    observed = inside & (bars["volume"][path] > 0)

    def floor(multiplier):
        worst = np.min(raw - multiplier * charges, axis=1, where=observed, initial=0.0)
        return np.maximum(
            -1.0, np.minimum(result[multiplier - 1], execution.WEIGHT * worst)
        )

    return *result, floor(1), floor(2)


def curve(net, floor):
    equity = np.cumprod(np.r_[1.0, 1 + net])
    troughs = equity[:-1] * (1 + np.minimum(net, floor))
    return float((equity[-1] - 1) * 100), float(
        (1 - troughs / np.maximum.accumulate(equity[:-1])).max(initial=0.0) * 100
    )


class Arena:
    def __init__(self, bars, formulas, first=None):
        self.bars = bars
        t = bars["time"]
        if (
            len(t) < 264
            or not np.all(np.diff(t) == 3600)
            or not np.isfinite(bars["funding"]).all()
            or np.any(bars["funding_gap"] & bars["funding_event"])
            or np.any((~bars["funding_event"]) & (bars["funding"] != 0))
        ):
            raise ValueError("LEAGUE_SERIES")
        ids = np.flatnonzero(t % 43200 == 0)
        ids = ids[(ids >= 240) & (ids + 12 <= len(t))]
        if first is not None:
            ids = ids[t[ids] >= stamp(first)]
            if not len(ids) or t[ids[0]] != stamp(first):
                raise ValueError("LEAGUE_TEST")
        if len(ids) < 4:
            raise ValueError("LEAGUE_SLOTS")
        self.ids = ids
        self.scores = signals(bars, ids, formulas)
        prev = ids[:, None] - np.arange(24, 0, -1)
        close = bars["close"][prev - 1]
        self.atr = (
            np.maximum(bars["high"][prev], close) - np.minimum(bars["low"][prev], close)
        ).mean(axis=1)
        self.available = (
            (self.atr > 0) & (bars["volume"][ids - 1] > 0) & (bars["volume"][ids] > 0)
        )

    def score(self, gene):
        signal = self.scores[gene["formula"]] * gene["direction"]
        hit = (np.abs(signal) >= gene["level"]) & self.available
        count = int(hit.sum())
        net, stress, flow, fees, low, stress_low = np.zeros((6, len(hit)))
        for side in (-1, 1):
            take = hit & (signal * side > 0)
            if take.any():
                (
                    net[take],
                    stress[take],
                    flow[take],
                    fees[take],
                    low[take],
                    stress_low[take],
                ) = trade(
                    self.bars,
                    self.ids[take],
                    self.atr[take],
                    side,
                    gene,
                    with_risk=True,
                )
        total, dd = curve(net, low)
        bad, risk = curve(stress, stress_low)
        parts = [float(100 * (np.prod(1 + p) - 1)) for p in np.array_split(net, 4)]
        # About two round trips per week. Reward coverage only up to the target.
        target = max(8, (len(hit) + 6) // 7)
        violation = max(0, 1 - count / target) + max(0, risk / 20 - 1)
        prior = np.cumprod(np.r_[1.0, 1 + net[:-1]])
        return dict(
            objectives=[bad, -risk, min(parts), min(1.0, count / (2 * target))],
            violation=violation,
            trades=count,
            slots=len(hit),
            target=target,
            longs=int((hit & (signal > 0)).sum()),
            wins=int((net > 0).sum()),
            netPct=total,
            stressPct=bad,
            drawdownPct=dd,
            stressDrawdownPct=risk,
            partsPct=parts,
            fundingPct=float(100 * (prior @ flow)),
            costsPct=float(100 * (prior @ fees)),
            score=bad - risk + min(parts),
        )


def train(bars, formulas, seed):
    arena = Arena(bars, formulas)
    result = nsga.evolve(
        SPACE, arena.score, seed, population=POPULATION, generations=GENERATIONS
    )
    row = min(
        result["front"],
        key=lambda item: (
            item["metrics"]["violation"],
            -item["metrics"]["score"],
            compact(item["gene"]),
        ),
    )
    gene = dict(row["gene"])
    formula = formulas[gene.pop("formula")]
    key = sha(compact([gene, formula]))
    return dict(
        key=key,
        formula=formula,
        gene=gene,
        train=row["metrics"],
        frontSize=len(result["front"]),
        history=result["history"],
        trials=result["trials"],
    )


def test_entry(bars, first, rule):
    return Arena(bars, [rule["formula"]], first).score(dict(**rule["gene"], formula=0))


def bout(bars, first, challenger, incumbent):
    """Freeze both contenders first. Replacement requires actual test activity."""
    new = test_entry(bars, first, challenger)
    old = None
    champion = challenger
    reason = "debut"
    if incumbent:
        old = test_entry(bars, first, incumbent)
        if incumbent["key"] == challenger["key"]:
            reason = "repeat"
        elif new["violation"] == 0 and (
            old["violation"] > 0 or new["score"] > old["score"]
        ):
            reason = "replace"
        else:
            champion = incumbent
            reason = "defend"
    return dict(
        challenger=challenger,
        challengeResult=new,
        previousResult=old,
        previousKey=incumbent["key"] if incumbent else None,
        reason=reason,
        champion=champion,
        result=old if reason == "defend" else new,
    )
