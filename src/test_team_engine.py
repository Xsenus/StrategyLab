"""Independent arithmetic fixtures, no network, exchange or model dependencies."""

from datetime import datetime, timedelta
import unittest
import numpy as np
import team_engine as engine


def series(length=49):
    spot, perp = [], []
    for i in range(length):
        t = (datetime(2026, 1, 1) + timedelta(minutes=5 * i)).isoformat() + "Z"
        spot.append(dict(time_utc=t, close="100", low="100", tradable="true"))
        perp.append(
            dict(
                time_utc=t,
                close=100.0,
                mark=100.0,
                low=100.0,
                high=100.0,
                funding=0.0,
                tradable=True,
            )
        )
    return spot, perp


class FuturesTests(unittest.TestCase):
    def test_signed_path_alignment_and_funding_after_entry(self):
        spot, perp = series(97)
        perp[12]["high"] = 108.0
        perp[36].update(high=98.0, mark=98.0, low=97.0)
        perp[48].update(funding=0.001)
        perp[48]["tradable"] = False
        batch = engine.prepare(spot, perp, [0, 48])
        with self.assertRaisesRegex(ValueError, "TEAM_EXIT"):
            engine.payoff(batch, 0.0, 0.5, cost=0, intrabar=True)
        perp[48]["tradable"] = True
        result = engine.payoff(
            engine.prepare(spot, perp, [0, 48]), 0.0, 0.5, cost=0, intrabar=True
        )
        path = result["intrabar"]
        self.assertEqual(path.shape, (2, 49))
        np.testing.assert_allclose(path[0, [12, 36, 48]], [-0.04, 0.01, 0.0005])
        np.testing.assert_array_equal(path[1], np.zeros(49))

    def test_bear_move_at_actual_notionals_including_both_sides(self):
        spot, perp = series()
        spot[-1].update(close="90", low="89")
        perp[-1].update(close=80.0, mark=83.0, low=82.0)
        batch = engine.prepare(spot, perp, [0])
        result = engine.payoff(batch, 0.30, 0.55)
        self.assertTrue(result["active"][0])
        self.assertFalse(result["liquidated"][0])
        gross = -0.30 * 0.10 + 0.55 * 0.20
        turnover = 0.30 * 1.9 + 0.55 * 1.8
        self.assertAlmostEqual(result["fee"][0], turnover * 0.001)
        self.assertAlmostEqual(result["slip"][0], turnover * 0.0005)
        self.assertAlmostEqual(result["net"][0], gross - turnover * 0.0015)
        self.assertAlmostEqual(
            engine.payoff(batch, 0.30, 0.55, 3)["net"][0], gross - turnover * 0.0045
        )
        self.assertAlmostEqual(engine.payoff(batch, 0, 0.55, 0)["net"][0], 0.11)

    def test_matched_hedge_has_only_costs_and_funding_when_prices_coincide(self):
        spot, perp = series()
        spot[-1].update(close="110")
        perp[-1].update(close=110.0, mark=110.0, high=110.0)
        perp[1]["funding"] = 0.01
        result = engine.payoff(engine.prepare(spot, perp, [0]), 0.45, 0.45)
        self.assertAlmostEqual(result["net"][0], 0.45 * 0.01 - 0.90 * 2.1 * 0.0015)
        self.assertAlmostEqual(result["funding"][0], 0.0045)

    def test_entry_extremes_excluded_shared_funding_event_charged_once(self):
        spot, perp = series(98)
        spot[0]["low"] = "1"
        perp[0].update(high=500.0, funding=0.99)
        perp[47].update(mark=110.0, high=110.0)
        perp[48].update(mark=105.0, high=105.0, funding=0.01)
        perp[49]["funding"] = -0.02
        perp[97].update(high=500.0, funding=0.50)
        result = engine.payoff(engine.prepare(spot, perp, [0, 48]), 0.30, 0.55, 0)
        np.testing.assert_allclose(
            result["funding"], [0.55 * 1.10 * 0.01, -0.55 * 1.05 * 0.02]
        )
        np.testing.assert_allclose(result["funding"], result["net"])
        np.testing.assert_allclose(result["adverse"], [0.55 * 0.1, 0.55 * 0.05])
        self.assertFalse(result["liquidated"].any())

    def test_high_mark_can_close_short_before_price_recovers(self):
        spot, perp = series()
        # Spot is isolated. The short becomes insolvent, then spot recovers.
        perp[1]["funding"] = 0.01
        perp[2]["high"] = 300.0
        perp[3].update(high=800.0, funding=0.50)
        spot[-1]["close"] = "105"
        result = engine.payoff(engine.prepare(spot, perp, [0]), 0.30, 0.55, 0)
        self.assertTrue(result["liquidated"][0])
        self.assertAlmostEqual(result["funding"][0], 0.55 * 0.01)
        self.assertAlmostEqual(result["net"][0], -0.70 + 0.30 * 0.05)
        self.assertAlmostEqual(result["adverse"][0], 0.70)
        self.assertTrue(result["active"][0])

    def test_maintenance_breach_before_bankruptcy_and_costs_stop_at_first_hit(self):
        spot, perp = series()
        perp[4]["high"] = 298.0
        perp[5].update(high=500.0, funding=0.8)
        result = engine.payoff(engine.prepare(spot, perp, [0]), 0, 0.5)
        self.assertTrue(result["liquidated"][0])
        self.assertEqual(result["funding"][0], 0)
        self.assertAlmostEqual(result["fee"][0], 0.5 * (1 + 2.98) * 0.001)
        self.assertAlmostEqual(result["net"][0], -0.99 - 0.5 * 3.98 * 0.0015)
        self.assertAlmostEqual(result["adverse"][0], -result["net"][0])
        self.assertGreater(result["net"][0], -1)

    def test_gap_at_final_trade_cannot_exceed_collateral(self):
        spot, perp = series()
        perp[-1]["close"] = 500.0
        result = engine.payoff(engine.prepare(spot, perp, [0]), 0, 0.55)
        self.assertEqual(result["net"][0], -1)
        self.assertEqual(result["adverse"][0], 1)
        self.assertTrue(result["liquidated"][0])

    def test_entry_requires_only_requested_legs_and_never_uses_future_flags(self):
        spot, perp = series(97)
        spot[0]["tradable"] = "false"
        perp[96]["tradable"] = False
        p = engine.prepare(spot, perp, [0, 48])
        np.testing.assert_array_equal(engine.payoff(p, 0.3, 0)["active"], [False, True])
        with self.assertRaisesRegex(ValueError, "TEAM_EXIT"):
            engine.payoff(p, 0, 0.55)
        perp[96]["tradable"] = True
        p = engine.prepare(spot, perp, [0, 48])
        np.testing.assert_array_equal(engine.payoff(p, 0, 0.55)["active"], [True, True])
        for field in engine.payoff(p, 0.3, 0.55).values():
            self.assertEqual(field[0], 0)
        for field in engine.payoff(p, 0, 0).values():
            self.assertFalse(field.any())

    def test_adverse_uses_same_bar_extremes_without_combining_unrelated_dates(self):
        spot, perp = series()
        spot[2]["low"] = "80"
        perp[3]["high"] = 130.0
        pending = engine.payoff(engine.prepare(spot, perp, [0]), 0.3, 0.55, 0)
        self.assertAlmostEqual(pending["adverse"][0], 0.55 * 0.30)
        spot[3]["low"] = "80"
        together = engine.payoff(engine.prepare(spot, perp, [0]), 0.3, 0.55, 0)
        self.assertAlmostEqual(together["adverse"][0], 0.30 * 0.20 + 0.55 * 0.30)

    def test_full_gross_reserves_opening_cost_and_invalid_limits_are_rejected(self):
        p = engine.prepare(*series(), [0])
        self.assertAlmostEqual(engine.payoff(p, 0.4, 0.6)["net"][0], -0.003 / 1.0015)
        for bad in (
            (-0.1, 0.55),
            (0.8, 0.5),
            (0, 0.61),
            (0.2, float("nan")),
            (0.3, 0.2, -1),
            (0, True),
        ):
            with (
                self.subTest(args=bad),
                self.assertRaisesRegex(ValueError, "TEAM_WEIGHTS"),
            ):
                engine.payoff(p, *bad)

    def test_overlap_calendar_bad_types_and_nonfinite_prices_stop_before_execution(
        self,
    ):
        for indices in ([0, 47], [0, 0], [-1], [49], [0.5], [True], [[0]], []):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                engine.prepare(*series(97), indices)
        for field, value in (
            ("time_utc", "2026-01-01T00:00:00Z"),
            ("tradable", 1),
            ("mark", float("inf")),
            ("high", 99.0),
            ("funding", False),
        ):
            spot, perp = series()
            perp[3][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                engine.prepare(spot, perp, [0])
        spot, perp = series()
        spot[2]["time_utc"] = perp[2]["time_utc"] = spot[1]["time_utc"]
        with self.assertRaisesRegex(ValueError, "TEAM_GRID"):
            engine.prepare(spot, perp, [0])

    def test_batch_matches_independent_single_windows_and_repeated_requests(self):
        spot, perp = series(193)
        rng = np.random.default_rng(85)
        for s, p, price in zip(
            spot, perp, rng.uniform(89, 110, len(spot)), strict=True
        ):
            s.update(close=str(price), low=str(price - 2))
            p.update(close=price + 1.0, mark=price, high=price + 2.0, low=price - 2.0)
        perp[26]["high"] = 350.0
        perp[48]["funding"] = -0.003
        entries = np.arange(0, 192, 48)
        batch = engine.prepare(spot, perp, entries)
        baseline = engine.payoff(batch, 0.30, 0.55)
        engine.payoff(batch, 0.45, 0.45, 3)
        for k, v in engine.payoff(batch, 0.30, 0.55).items():
            np.testing.assert_array_equal(v, baseline[k])
        for i, j in enumerate(entries):
            isolated = engine.prepare(spot[j : j + 49], perp[j : j + 49], [0])
            for k, v in engine.payoff(isolated, 0.30, 0.55).items():
                self.assertAlmostEqual(v[0], baseline[k][i])
