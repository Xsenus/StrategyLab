"""Two independent instruments. Choose rules on training, then open the final interval."""

import numpy as np
import intraday_market as spot_market
import team_engine as engine
import team_grid as grid
import team_ml as ml
import team_tape as futures
from pm_stats import assess
from search_checkpoint import compact
from vision import sha


def snapshots(root):
    return {
        asset: [
            spot_market.sync(root, asset + "/USDT", "2026-01", "2026-11"),
            futures.sync(root, asset),
        ]
        for asset in futures.ASSETS
    }


class Market:
    def __init__(self, spot, perp, stress):
        indices, x, self.factors, self.basis = grid.features(spot, perp)
        self.calendar = [spot[i]["time_utc"] for i in indices]
        self.cut = self.calendar.index(grid.START)
        self.last = spot[indices[-1] + grid.HORIZON]["time_utc"]
        self.n = len(spot)
        self.bars = int(np.count_nonzero([row["funding"] for row in perp]))
        self.prices = np.array(
            [
                float(spot[i]["close"])
                for i in np.r_[indices, indices[-1] + grid.HORIZON]
            ]
        )
        prep = engine.prepare(spot, perp, indices)
        self.payoffs = {}
        self.prob = {}
        self.folds = {}
        for leg, weights in grid.LEGS.items():
            trades, adverse = (
                engine.payoff(prep, *weights, cost=c, intrabar=c == 1)
                for c in (1, stress)
            )
            self.payoffs[leg] = trades, adverse
            y = trades["net"] > 0
            fit = ml.predict(x, y, first=grid.FIRST, block=180, seed=1729)
            self.folds[leg] = fit.pop("folds")
            self.prob[leg] = dict(**fit, rule=np.ones(len(y)))

    def metrics(self):
        summary = {}
        for leg, (payoff, _) in self.payoffs.items():
            y = (payoff["net"] > 0).astype(float)
            span = slice(self.cut, None)
            # Compare to the constant rate known before each prediction block.
            base = np.zeros(len(y))
            for fold in self.folds[leg]:
                i = fold["start"]
                base[i : fold["stop"]] = y[: i - 1].mean()
            metrics = {
                m: grid.loss_metrics(self.prob[leg][m][span], y[span], base[span])
                for m in grid.MODEL[1:]
            }
            summary[leg] = dict(
                models=metrics,
                folds=self.folds[leg],
                last={m: float(self.prob[leg][m][-1]) for m in grid.MODEL[1:]},
            )
        return summary


def choose(rows, weights):
    return {a: next(r for r in rows[a] if r[1]["eligible"])[0].key for a in weights}


def run(root, pins, config, council, previous, workers):
    markets = {}
    counts = {}
    leaders = {}
    trials = {}
    history = {}
    for offset, asset in enumerate(futures.ASSETS):
        spot_hash, perp_hash = pins[asset]
        market = Market(
            spot_market.load(root, asset + "/USDT", spot_hash, "5m"),
            futures.load(root, asset, perp_hash),
            config["stress"],
        )
        markets[asset] = market
        old = previous["study"]["exclude"][asset] if previous else []
        rules = grid.generate(
            council.seed + offset,
            config["theme"],
            banned={k for group in old for k in group},
        )
        counts[asset], leaders[asset], trials[asset] = grid.search(
            market, rules, config["objective"], config["risk"], workers
        )
        leaders[asset].sort(
            key=lambda p: (not p[1]["eligible"], -p[1]["score"], p[1]["key"])
        )
        # Remember the weakest training trials only. No test score is reused.
        bad = [sha(compact(pack)) for pack, ok, *_ in trials[asset][-512:] if not ok]
        history[asset] = (old + [bad])[-7:]
    ref = markets[futures.ASSETS[0]]
    if any(m.calendar != ref.calendar for m in markets.values()):
        raise ValueError("TEAM_ALIGNMENT")
    # No role receives test metrics, portfolio returns, or final predictions.
    weights = council.manage(
        {a: [row for _, row in items] for a, items in leaders.items()}
    )
    allocation = choose(leaders, weights)
    size = len(ref.calendar) - ref.cut
    portfolio, benchmark = np.zeros(size), np.zeros(size)
    intrabar = np.zeros((size, engine.HORIZON + 1))
    selected = []
    overview = {}
    for asset, market in markets.items():
        ret = market.prices[market.cut + 1 :] / market.prices[market.cut : -1] - 1
        benchmark += ret / len(markets)
        overview[asset] = dict(
            counts=counts[asset],
            forecasts=market.metrics(),
            samples=len(market.calendar),
            slots=market.n,
            payments=market.bars,
            spotPct=float((np.prod(1 + ret) - 1) * 100),
            entries=market.calendar[grid.FIRST],
            endTrain=market.calendar[market.cut - 2],
        )
        for rule, row in leaders[asset]:
            test, returns, path = grid.path(rule, market, slice(market.cut, None))
            weight = (
                weights.get(asset, 0.0) if allocation.get(asset) == rule.key else 0.0
            )
            portfolio += returns * weight
            intrabar += path * weight
            row.update(test=test, asset=asset, weight=weight)
            selected.append((row, returns))
    # Compare only the six selected rules and the frozen decision in this test.
    stats = assess(
        np.stack([r for _, r in selected] + [portfolio]),
        benchmark,
        seed=8123,
        samples=2000,
        block=42,
    )
    scenarios = stats.pop("rows")
    stats.pop("days")  # These observations are four-hour opportunities.
    records = []
    for (row, _), mc in zip(selected, scenarios[:-1], strict=True):
        records.append(dict(**row, mc=mc))
    # Minimize after combining matching 5m slots. The actual exit is checked
    # separately by curve, including any gap from the last mark to the fill.
    total, dd = grid.curve(portfolio, np.maximum(0.0, -intrabar.min(axis=1)))

    def daily(path):
        equity = np.cumprod(1 + path)
        return [
            float((equity[i] - 1) * 100)
            for i in range(len(path))
            if (i + 1) % 6 == 0 or i == len(path) - 1
        ]

    return dict(
        counts=counts,
        markets=overview,
        leaders=records,
        exclude=history,
        trials=trials,
        decision=dict(
            weights=weights,
            rules=allocation,
            netPct=float(total),
            drawdownPct=float(dd),
            mc=scenarios[-1],
            daily=daily(portfolio),
            spotDaily=daily(benchmark),
            benchmarkPct=float((np.prod(1 + benchmark) - 1) * 100),
        ),
        validation=dict(
            first=ref.calendar[ref.cut],
            last=ref.calendar[-1],
            exitBar=ref.last,
            observations=size,
            intervalHours=4,
            blockHours=168,
            **stats,
        ),
    )
