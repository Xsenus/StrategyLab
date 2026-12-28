"""Select a long-only blend from training evidence for each observable regime."""

from collections.abc import Sequence
from math import isfinite
from numbers import Integral, Real

from intraday_regimes import LABELS
from intraday_signals import GATES
from strategy_catalog import FAMILIES

BPS = 10_000
MAX_WEIGHT = 5_000
WEIGHTS = ((), (5_000,), (5_000, 5_000), (5_000, 3_000, 2_000))
MIN_CYCLES = 2
MAX_POOL = 129
STATES = tuple(name for name in LABELS if name != "unknown")


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 0:
        raise ValueError("CAPITAL_MIX_INTEGER")
    return int(value)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("CAPITAL_MIX_NUMBER")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError("CAPITAL_MIX_NUMBER") from None
    if not isfinite(value):
        raise ValueError("CAPITAL_MIX_NUMBER")
    return value


def _metrics(raw):
    if not isinstance(raw, dict):
        raise ValueError("CAPITAL_MIX_METRICS")
    result = {k: _number(raw.get(k)) for k in ("netPct", "stressPct", "ddPct")}
    result.update({k: _integer(raw.get(k)) for k in ("cycles", "fills")})
    if (
        min(result["netPct"], result["stressPct"]) < -100
        or not 0 <= result["ddPct"] <= 100
        or result["fills"] < 2 * result["cycles"]
    ):
        raise ValueError("CAPITAL_MIX_METRICS")
    return result


def _candidate(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 6:
        raise ValueError("CAPITAL_MIX_CANDIDATE")
    family, period, gate, size, stop, vol = raw
    period, size, stop, vol = map(_integer, (period, size, stop, vol))
    if (
        not isinstance(family, str)
        or family not in FAMILIES
        or not 5 <= period <= 120
        or not isinstance(gate, str)
        or gate not in GATES
        or size not in (2500, 5000, 7500, 10000)
        or stop not in (0, 200, 500, 1000)
        or vol not in (0, 50, 150)
    ):
        raise ValueError("CAPITAL_MIX_CANDIDATE")
    return family, period, gate, size, stop, vol


def _compatible(gene, state):
    gate = GATES[gene[2]]
    return state in STATES and (gate is None or state in gate)


def _shortlist(records, limit):
    scores = {}
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("CAPITAL_MIX_RECORD")
        key = _candidate(row.get("candidate"))
        metrics = _metrics(row.get("metrics"))
        score = _number(row.get("score"))
        if metrics["cycles"] and (key not in scores or score > scores[key]):
            scores[key] = score
    ranked = sorted(scores, key=lambda k: (-scores[k], k))

    # Reserve the best available specialist for each regime, in score order.
    # One broad candidate can cover several regimes using one shortlist slot.
    selected = {}
    for state in STATES:
        first = next((g for g in ranked if _compatible(g, state)), None)
        if first is not None:
            selected[first] = None
    selected = {g: None for g in ranked if g in selected}
    families = {g[0] for g in selected}
    for g in ranked:
        if g[0] not in families:
            selected[g] = None
            families.add(g[0])
    return list(dict.fromkeys([*selected, *ranked]))[:limit]


def fit(records, evaluate, *, limit=10):
    """Fit once per training window. evaluate(candidate, state) sees training only."""
    if (
        not isinstance(records, list)
        or not callable(evaluate)
        or type(limit) is not int
        or not 1 <= limit <= MAX_POOL
    ):
        raise ValueError("CAPITAL_MIX_SETTINGS")
    pool = _shortlist(records, limit)
    allocation = {}
    for state in LABELS:
        evaluated = 0
        eligible = []
        for gene in pool:
            if not _compatible(gene, state):
                continue
            metrics = _metrics(evaluate(list(gene), state))
            evaluated += 1
            if (
                metrics["cycles"] < MIN_CYCLES
                or metrics["stressPct"] <= 0
                or metrics["netPct"] <= 0
            ):
                continue
            score = (
                metrics["stressPct"]
                * (min(4, metrics["cycles"]) / 4)
                / (1 + metrics["ddPct"])
            )
            eligible.append(dict(candidate=list(gene), metrics=metrics, score=score))
        eligible.sort(key=lambda row: (-row["score"], row["candidate"]))
        best = {}
        for row in eligible:
            best.setdefault(row["candidate"][0], row)
            if len(best) == 3:
                break
        weights = WEIGHTS[len(best)]
        members = [
            dict(**row, weightBps=w)
            for row, w in zip(best.values(), weights, strict=True)
        ]
        allocation[state] = dict(
            members=members,
            cashBps=BPS - sum(weights),
            evaluated=evaluated,
            eligible=len(eligible),
        )
    return allocation


def _sleeves(allocation, state):
    row = allocation[state]
    if (
        not isinstance(row, dict)
        or not isinstance(row.get("members"), list)
        or len(row["members"]) > 3
    ):
        raise ValueError("CAPITAL_MIX_MEMBERS")
    parts = {}
    families = set()
    for member in row["members"]:
        if not isinstance(member, dict):
            raise ValueError("CAPITAL_MIX_MEMBER")
        key = _candidate(member.get("candidate"))
        weight = _integer(member.get("weightBps"))
        if (
            not _compatible(key, state)
            or key[0] in families
            or not 0 < weight <= MAX_WEIGHT
        ):
            raise ValueError("CAPITAL_MIX_WEIGHT")
        parts[key] = weight
        families.add(key[0])
    if _integer(row.get("cashBps")) + sum(parts.values()) != BPS:
        raise ValueError("CAPITAL_MIX_CASH")
    return parts


def combine(allocation, states, targets):
    """Emit one net decision per close. A different layer executes with a lag."""
    if (
        not isinstance(allocation, dict)
        or allocation.keys() != LABELS.keys()
        or not isinstance(states, (list, tuple))
        or not isinstance(targets, dict)
    ):
        raise ValueError("CAPITAL_MIX_INPUT")
    weights = {state: _sleeves(allocation, state) for state in LABELS}
    for key in set().union(*weights.values()):
        series = targets.get(key)
        if (
            not isinstance(series, Sequence)
            or isinstance(series, str)
            or len(series) != len(states)
            or any(type(x) is not int or not 0 <= x <= key[3] for x in series)
        ):
            raise ValueError("CAPITAL_MIX_TARGET")
    result = []
    for i, state in enumerate(states):
        if not isinstance(state, str) or state not in weights:
            raise ValueError("CAPITAL_MIX_STATE")
        # Floor only once, after netting all allocations at this close.
        result.append(
            sum(weight * targets[key][i] for key, weight in weights[state].items())
            // BPS
        )
    return result
