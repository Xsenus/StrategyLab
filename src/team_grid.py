"""Closed-frame features and parallel batch search with a chronological boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import random
import numpy as np

from search_checkpoint import compact
from vision import sha

FRAMES = ("5m", "15m", "1h", "4h", "1d")
STEPS = (1, 3, 12, 48, 288)
WINDOWS = ((1, 3, 6, 12), (1, 2, 4, 8), (1, 3, 6, 12), (1, 3, 6, 12), (1, 3, 7, 14))
LEGS = {"short": (0.0, 0.55), "hedge": (0.3, 0.55), "neutral": (0.45, 0.45)}
MODEL = ("rule", "cat", "light", "mean")
LEVEL = (0.08, 0.20, 0.32, 0.44, 0.56)
WARM = 288 * 20
HORIZON = 48
FIRST = 420
BUDGET = 3072
START = "2026-09-01T00:00:00Z"


def features(spot, perp):
    """By construction no row at or after the entry slot contributes to a feature."""
    n = len(spot)
    if n != len(perp) or n < WARM + 2 * HORIZON or n % 288:
        raise ValueError("TEAM_LENGTH")
    origin = datetime.fromisoformat(spot[0]["time_utc"].replace("Z", "+00:00"))
    if origin.tzinfo != timezone.utc or int(origin.timestamp()) % 86400:
        raise ValueError("TEAM_START")
    for i, (s, p) in enumerate(zip(spot, perp)):
        if (
            s["time_utc"] != p["time_utc"]
            or (
                datetime.fromisoformat(s["time_utc"].replace("Z", "+00:00")) - origin
            ).total_seconds()
            != 300 * i
        ):
            raise ValueError("TEAM_GRID")
    entries = np.arange(WARM, n - HORIZON, HORIZON)
    price = np.array([float(r["close"]) for r in spot])
    mark = np.array([r["mark"] for r in perp], dtype=float)
    future = np.array([r["close"] for r in perp], dtype=float)
    funding = np.array([r["funding"] for r in perp], dtype=float)
    if (
        not np.isfinite([price, mark, future, funding]).all()
        or np.min([price, mark, future]) <= 0
    ):
        raise ValueError("TEAM_PRICE")
    previous = entries - 1
    bands = []
    for step, windows in zip(STEPS, WINDOWS):
        # Last complete candle at the corresponding UTC frequency.
        end = entries // step * step - 1
        bands.append(
            np.array([np.log(price[end] / price[end - step * w]) for w in windows])
        )
    bands = np.asarray(bands)
    spread = future[previous] / price[previous] - 1
    last = np.maximum.accumulate(np.where(funding != 0, np.arange(n), 0))[previous]
    rate = funding[last]
    day = np.arange(-288, 0)
    daily = np.log(price[entries[:, None] + day] / price[entries[:, None] + day - 1])
    sigma = np.maximum(np.std(daily, axis=1), 0.00001)
    x = np.column_stack(
        (
            bands.reshape(-1, len(entries)).T,
            spread,
            mark[previous] / price[previous] - 1,
            rate,
            sigma,
        )
    )
    normalized = np.empty_like(bands)
    for i, (step, ws) in enumerate(zip(STEPS, WINDOWS)):
        scale = sigma[None, :] * np.sqrt(np.array(ws)[:, None] * step)
        normalized[i] = np.tanh(bands[i] / scale)
    return entries, x, normalized, np.tanh(spread / 0.001 + rate / 0.0004)


@dataclass(frozen=True)
class Rule:
    leg: str
    style: str
    windows: tuple
    level: float
    model: str
    probability: float

    def pack(self):
        return [
            self.leg,
            self.style,
            list(self.windows),
            self.level,
            self.model,
            self.probability,
        ]

    @property
    def key(self):
        return sha(compact(self.pack()))


def generate(seed, theme, banned=(), budget=BUDGET):
    """Use a fixed mix of leg types and model families. Weight the chosen hypothesis."""
    if theme not in ("trend", "bounce", "basis") or not 1 <= budget <= 8192:
        raise ValueError("TEAM_GRID_CONFIG")
    rng = random.Random(seed)
    avoid = set(banned)
    chosen = []
    for _ in range(budget * 20):
        k = len(chosen)
        leg = list(LEGS)[k % 3]
        # Neutral round trips rarely cover four fills. No ML threshold if
        # the positive class may be absent. Keep them as a carry control.
        model = "rule" if leg == "neutral" else MODEL[k // 3 % 4]
        style = rng.choice(("trend", "bounce", "basis", theme, theme))
        gate = (
            0.0
            if model == "rule"
            else rng.choice(
                (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55)
                if leg == "short"
                else (0.025, 0.05, 0.075, 0.10, 0.125, 0.15, 0.175, 0.20)
            )
        )
        r = Rule(
            leg,
            style,
            tuple(rng.randrange(len(ws)) for ws in WINDOWS),
            rng.choice(LEVEL),
            model,
            gate,
        )
        if r.key in avoid:
            continue
        avoid.add(r.key)
        chosen.append(r)
        if len(chosen) == budget:
            return chosen
    raise ValueError("TEAM_EXHAUSTED")


def trigger(rules, factors, basis, prob, span):
    """Rows are rules, columns are decisions. All five frames have nonzero weights."""
    params = np.asarray([r.windows for r in rules])
    values = [factors[j, params[:, j], span] for j in range(5)]
    trend = -sum(values) / 5
    bounce = (values[0] + values[1] - values[2] - values[3] - values[4]) / 5
    carry = 0.50 * trend + 0.50 * basis[span][None, :]
    style = np.array([r.style for r in rules])[:, None]
    score = np.where(
        style == "trend", trend, np.where(style == "bounce", bounce, carry)
    )
    gate = np.vstack([prob[r.leg][r.model][span] for r in rules])
    return (score >= np.array([r.level for r in rules])[:, None]) & (
        gate >= np.array([r.probability for r in rules])[:, None]
    )


def curve(net, adverse):
    """Peak before entry, including the worst modeled excursion while open."""
    nav = np.cumprod(1 + net, axis=-1)
    before = np.ones_like(nav)
    before[..., 1:] = nav[..., :-1]
    trough = before * (1 - adverse)
    peak = np.maximum.accumulate(before, axis=-1)
    dd = np.max(1 - np.minimum(trough, nav) / peak, axis=-1)
    return (nav[..., -1] - 1) * 100, dd * 100


def path(rule, market, span):
    hit = trigger([rule], market.factors, market.basis, market.prob, span)[0]
    normal, stress = market.payoffs[rule.leg]
    hit &= normal["active"][span]

    def apply(key, scenario=normal):
        return np.where(hit, scenario[key][span], 0.0)

    net = apply("net")
    adverse = apply("adverse")
    result, dd = curve(net, adverse)
    stressed, stress_dd = curve(apply("net", stress), apply("adverse", stress))
    prior = np.cumprod(np.r_[1.0, 1 + net[:-1]]) * 10000
    return (
        dict(
            netPct=float(result),
            drawdownPct=float(dd),
            stressPct=float(stressed),
            stressDrawdownPct=float(stress_dd),
            trades=int(hit.sum()),
            liquidated=int(apply("liquidated").sum()),
            fees=float(prior @ apply("fee")),
            slippage=float(prior @ apply("slip")),
            funding=float(prior @ apply("funding")),
            wins=int((net > 0).sum()),
        ),
        net,
        np.where(hit[:, None], normal["intrabar"][span], 0.0),
    )


def evaluate(batch, market, span, goal, risk):
    mask = trigger(batch, market.factors, market.basis, market.prob, span)
    legs = np.array([list(LEGS).index(r.leg) for r in batch])

    def select(k, scenario=0):
        bank = np.stack([market.payoffs[leg][scenario][k][span] for leg in LEGS])
        return np.where(mask, bank[legs], 0)

    active = select("active").sum(axis=1)
    net = select("net")
    ret, dd = curve(net, select("adverse"))
    stress, worst = curve(select("net", 1), select("adverse", 1))
    parts = (
        np.stack([np.prod(1 + p, axis=1) - 1 for p in np.array_split(net, 3, axis=1)])
        * 100
    )
    floor = parts.min(axis=0)
    accepted = (
        (active >= 12)
        & (ret > 0)
        & (stress > 0)
        & (worst <= risk)
        & (dd <= risk)
        & (select("liquidated").sum(axis=1) == 0)
        & (select("liquidated", 1).sum(axis=1) == 0)
        & ((parts > 0).sum(axis=0) >= 2)
    )
    scores = {
        "stable": stress + floor - dd * 0.5,
        "risk": stress - dd,
        "cost": stress - 0.25 * worst,
    }
    score = scores[goal] - np.maximum(0, 12 - active) * 10
    if not np.isfinite(score).all():
        raise ValueError("TEAM_METRIC")
    return [
        (
            bool(accepted[i]),
            float(score[i]),
            r,
            int(active[i]),
            float(ret[i]),
            float(stress[i]),
        )
        for i, r in enumerate(batch)
    ]


def search(market, rules, goal, risk, workers):
    # Last pre-test signal exits after the first test decision. Exclude that row.
    train = slice(FIRST, market.cut - 1)
    if not 1 <= workers <= 8 or market.cut - FIRST < 30:
        raise ValueError("TEAM_WORKERS")
    batches = [rules[i : i + 96] for i in range(0, len(rules), 96)]

    def run(batch):
        return evaluate(batch, market, train, goal, risk)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="team") as pool:
        rows = [r for block in pool.map(run, batches) for r in block]
    rows.sort(key=lambda r: (not r[0], -r[1], r[2].key))
    champs = []
    for leg in LEGS:
        eligible, score, rule, *_ = next(r for r in rows if r[2].leg == leg)
        params = rule.pack()
        params[2] = [ws[j] for ws, j in zip(WINDOWS, rule.windows)]
        champs.append(
            (
                rule,
                dict(
                    key=rule.key,
                    leg=leg,
                    spec=params,
                    eligible=eligible,
                    score=score,
                    train=path(rule, market, train)[0],
                ),
            )
        )
    counts = dict(
        tested=len(rows),
        passed=sum(r[0] for r in rows),
        profitable=sum(r[4] > 0 for r in rows),
        robust=sum(r[5] > 0 for r in rows),
        inactive=sum(r[3] < 12 for r in rows),
        policies={m: sum(r[0] and r[2].model == m for r in rows) for m in MODEL},
    )
    # Record every trial compactly by parameter vector and training-only summary.
    trials = [
        [r.pack(), ok, round(score, 8), n, round(ret, 8), round(stress, 8)]
        for ok, score, r, n, ret, stress in rows
    ]
    return counts, champs, trials


def loss_metrics(p, y, base):
    eps = 1e-12
    p = np.clip(p, eps, 1 - eps)
    return dict(
        samples=len(y),
        actual=float(y.mean()),
        forecast=float(p.mean()),
        brier=float(np.mean((p - y) ** 2)),
        baseline=float(np.mean((base - y) ** 2)),
        logLoss=float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))),
    )
