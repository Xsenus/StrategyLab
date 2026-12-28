"""Offline tests. Prediction and execution hooks use synthetic time series."""

import json
import unittest
from unittest.mock import Mock

import numpy as np

import forward_evolution as ev


def hours(n=12000):
    rng = np.random.default_rng(71)
    prices = 100 * np.exp(np.cumsum(rng.normal(0.0, 0.005, n + 1)))
    o, c = prices[:-1], prices[1:]
    return dict(
        time=1704067200 + np.arange(n) * 3600,
        open=o.copy(),
        close=c.copy(),
        high=np.maximum(o, c) * 1.002,
        low=np.minimum(o, c) * 0.998,
        volume=np.ones(n),
    )


def predict(x, y, first, block, seed):
    p = np.full(len(y), np.nan)
    folds = []
    for start in range(first, len(y), block):
        p[start : start + block] = y[: start - 1].mean()
        folds.append({"mode": "models"})
    return dict(cat=p, light=1 - p, mean=np.full(len(y), 0.5), folds=folds)


def simulate(bars, entries, atr, side, stop, take, trail, hold, cost):
    ret = bars["close"][entries + hold - 1] / bars["open"][entries] - 1
    net = 0.25 * side * ret - 0.00075 * cost
    return dict(net=net, adverse=np.maximum(0.001, -net))


RULE = dict(
    side=1,
    style="trend",
    lookback=24,
    threshold=0.2,
    model="cat",
    probability=0.48,
    stop=2.0,
    take=3.0,
    trail=0.0,
    hold=12,
)


class Evolution(unittest.TestCase):
    def test_empty_entry_hour_prevents_execution_but_not_the_signal(self):
        bars = hours(4800)
        gene = dict(RULE, model="off", probability=0.0)
        before = ev.evaluate(bars, gene, self.fail, None, 83)
        selected = before["indices"][before["mask"]]
        self.assertGreater(len(selected), 1)
        bars["volume"][selected[0]] = 0
        after = ev.evaluate(bars, gene, self.fail, None, 83)
        np.testing.assert_array_equal(after["mask"], before["mask"])
        fill = Mock(wraps=simulate)
        metrics = ev._assess(bars, ev._prepare(bars, None, 83), gene, fill)
        self.assertEqual(metrics["trades"], len(selected) - 1)
        for call in fill.call_args_list:
            np.testing.assert_array_equal(call.args[1], selected[1:])

    def test_one_predict_call_unique_trials_and_repeatable_leader(self):
        bars = hours()
        forecast = Mock(wraps=predict)
        fill = Mock(wraps=simulate)
        result = ev.evolve(bars, fill, forecast, 77)
        self.assertEqual(forecast.call_count, 1)
        self.assertEqual(
            forecast.call_args.kwargs, dict(first=ev.FIRST, block=360, seed=77)
        )
        self.assertEqual(result["folds"], 3)
        self.assertEqual(result["fitted"], 3)
        self.assertEqual(result["trials"], 128)
        self.assertEqual([h["trials"] for h in result["history"]], [32, 64, 96, 128])
        scores = [h["score"] for h in result["history"]]
        self.assertEqual(scores, sorted(scores))
        self.assertEqual(scores[-1], result["train"]["score"])
        self.assertEqual(
            json.loads(json.dumps(result, allow_nan=False)),
            ev.evolve(bars, simulate, predict, 77),
        )
        costs = {c.kwargs["cost"] for c in fill.call_args_list}
        self.assertEqual(costs, {1, 2})
        for c in fill.call_args_list:
            self.assertTrue(np.all(np.diff(c.args[1]) >= 12))
            self.assertTrue((c.args[2] > 0).all())
        signals = ev.evaluate(bars, result["winner"], self.fail, predict, 77)
        self.assertEqual(int(signals["mask"].sum()), result["train"]["trades"])

    def test_append_invariance_and_no_entry_or_future_bar_in_signal(self):
        bars = hours()
        first = {k: v[:9049] for k, v in bars.items()}
        short = ev.evaluate(first, RULE, self.fail, predict, 72)
        original = ev.evaluate(bars, RULE, self.fail, predict, 72)
        i = short["indices"]
        self.assertEqual(i.dtype, np.int64)
        self.assertEqual(i[0], 168 + ev.FIRST * 12)
        self.assertEqual(i[-1] + 12, 9048)
        np.testing.assert_array_equal(np.diff(i), np.full(i.size - 1, 12))
        for key in short:
            np.testing.assert_array_equal(short[key], original[key][: len(i)])
        cutoff = 247
        for key in ("open", "high", "low", "close"):
            bars[key][i[cutoff] :] *= 1.6
        bars["volume"][i[cutoff] :] *= 6
        edited = ev.evaluate(bars, RULE, self.fail, predict, 72)
        for key in edited:
            np.testing.assert_array_equal(
                edited[key][: cutoff + 1], original[key][: cutoff + 1]
            )
        self.assertNotEqual(edited["atr"][cutoff + 1], original["atr"][cutoff + 1])

    def test_direction_labels_and_filter_complements(self):
        bars = hours(5000)
        forecast = Mock(wraps=predict)
        a = ev.evaluate(bars, RULE, self.fail, forecast, 19)
        x, y = forecast.call_args.args
        starts = np.arange(168, 5000 - 11, 12)
        np.testing.assert_array_equal(
            y, bars["close"][starts + 11] > bars["open"][starts]
        )
        self.assertEqual(len(x), len(y))
        b = ev.evaluate(bars, dict(RULE, side=-1), self.fail, predict, 19)
        np.testing.assert_array_equal(b["probability"], 1 - a["probability"])
        off = dict(RULE, model="off", probability=0.0)
        c = ev.evaluate(bars, off, self.fail, self.fail, 19)
        np.testing.assert_array_equal(c["probability"], np.ones_like(c["atr"]))
        i = c["indices"]
        momentum = (bars["close"][i - 1] - bars["open"][i - 24]) / (
            np.sqrt(24) * c["atr"]
        )
        np.testing.assert_array_equal(c["mask"], momentum >= 0.2)
        bounce = ev.evaluate(bars, dict(off, style="bounce"), self.fail, None, 19)
        np.testing.assert_array_equal(
            bounce["mask"],
            (momentum <= -0.2) & (bars["close"][i - 1] > bars["open"][i - 3]),
        )

    def test_early_gains_late_decay_intratrade_loss_and_no_signals(self):
        bars = hours(3072)
        data = ev._prepare(bars, predict, 2)
        data["momentum"][24][:] = 1
        gene = dict(RULE, model="off", probability=0.0)

        def score(reverse, excursion):
            def returns(_bars, ids, *args, **kwargs):
                net = np.linspace(-0.001, 0.002, len(ids))
                if reverse:
                    net = net[::-1]
                return dict(net=net, adverse=np.full(len(ids), excursion))

            return ev._assess(bars, data, gene, returns)["score"]

        self.assertGreater(score(False, 0.001), score(True, 0.001))
        self.assertGreater(score(False, 0.001), score(False, 0.08))
        bars["volume"][:] = 0
        result = ev.evolve(bars, self.fail, predict, 2, population=4, generations=2)
        self.assertEqual(result["train"]["trades"], 0)
        self.assertLess(result["train"]["score"], 0)
        self.assertIn("winner", result)

    def test_invalid_data_gene_predictions_and_fills_fail_closed(self):
        bars = hours(4300)
        for bad in [
            dict(RULE, side=True),
            dict(RULE, hold=13),
            dict(RULE, trail=np.nan),
            {},
        ]:
            with self.assertRaisesRegex(ValueError, "EVOLUTION_GENE"):
                ev.evaluate(bars, bad, self.fail, predict, 9)
        with self.assertRaisesRegex(ValueError, "EVOLUTION_WARMUP"):
            ev.evaluate(hours(480), RULE, self.fail, predict, 9)
        broken = {**bars, "time": bars["time"].copy()}
        broken["time"][1] += 3600
        with self.assertRaisesRegex(ValueError, "EVOLUTION_HOURS"):
            ev.evaluate(broken, RULE, self.fail, predict, 9)
        with self.assertRaisesRegex(ValueError, "EVOLUTION_CONFIG"):
            ev.evolve(bars, self.fail, predict, 1, generations=False)
        with self.assertRaisesRegex(ValueError, "EVOLUTION_FORECAST"):
            ev.evolve(bars, self.fail, lambda *a, **k: dict(cat=[np.nan]), 1)
        with self.assertRaisesRegex(ValueError, "EVOLUTION_COUNT"):
            ev.evolve(bars, lambda *a, **k: dict(net=0, adverse=0), predict, 1)
