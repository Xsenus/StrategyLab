"""The artificial clock and prices here are never pilot evidence."""
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import observation as obs
from observation_shadow import compare, display
from vision import DAY, DataError


class FirstMonthShadowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.start = datetime(2026, 10, 1, 1, tzinfo=UTC)
        self.clock = self.enterContext(patch.object(obs, "clock", return_value=self.start - DAY))
        obs.start(self.root, "synthetic")

    def record(self, index):
        self.clock.return_value = self.start + index * DAY
        return obs.observe(self.root)

    def test_one_snapshot_no_lookahead_and_no_change_to_first_month_hash(self):
        for i in range(30):
            self.record(i)
        report = obs.report(self.root, daily_shadow=True)
        daily = report.pop("daily_shadow")
        self.assertEqual(report, obs.report(self.root, first_30=True))
        self.assertEqual(len(daily), 30)
        self.assertTrue(all(len(day["accounts"]) == 6 for day in daily.values()))
        self.record(30)
        with patch.object(obs, "connection", wraps=obs.connection) as read:
            after = obs.report(self.root, daily_shadow=True)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(daily, after["daily_shadow"])
        self.assertNotEqual(report["head"], after["head"])
        self.assertEqual(report["window_sha256"], after["window_sha256"])
        self.assertNotIn("daily_shadow", obs.report(self.root))

    def test_exact_deltas_do_not_carry_engine_rounding_into_the_next_day(self):
        events = [self.record(i) for i in range(3)]
        buy = events[1]["rows"]["SIM-A:hold"]
        hold_day = events[2]["rows"]["SIM-A:hold"]
        exact = Fraction(10000000, 1001) * Fraction(hold_day["close"]) / Fraction(buy["close"])
        # A sub-tolerance rounding change on the purchase must not feed the next price.
        buy["quantity"] = "1"
        buy["equity"] = "9990.00999000999000999000999"
        result = compare(events, self.start.date())
        buy_day = result["2026-10-02"]["accounts"]["SIM-A:hold"]
        self.assertEqual(buy_day["action"], "BUY")
        self.assertLess(Decimal(buy_day["delta_equity"]), 0)
        self.assertEqual(buy_day["delta_cost"], display(Fraction(buy["cost"]) - Fraction(10000, 1001)))
        hold = result["2026-10-03"]["accounts"]["SIM-A:hold"]
        self.assertEqual(hold["shadow_equity"], display(exact))
        self.assertEqual(hold["delta_equity"], display(Fraction(hold["equity"]) - exact))

    def test_error_gap_and_blocked_order(self):
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            failed = self.record(0)
        self.assertEqual(obs.report(self.root, daily_shadow=True)["daily_shadow"], {})
        prices = ["1"] * 19 + ["2", "3", "4", "1", "1", "5"]
        events = [failed]
        for i in (0, 1, 3, 4, 5):
            batch = {symbol: dict(closes=prices[i:i + 20], tradable=i != 1, snapshot=None)
                     for symbol in ("SIM-A", "SIM-B")}
            with patch.object(obs, "inputs", return_value=batch):
                events.append(self.record(i))
        daily = compare(events, self.start.date())
        self.assertEqual(len(daily), 5)
        self.assertEqual(daily["2026-10-02"]["accounts"]["SIM-A:hold"]["action"], "BLOCKED")
        self.assertNotIn("2026-10-03", daily)
        after_gap = daily["2026-10-04"]["accounts"]["SIM-A:hold"]
        self.assertIsNone(after_gap["target"])
        self.assertEqual(after_gap["action"], "NONE")
        self.assertEqual(daily["2026-10-05"]["accounts"]["SIM-A:hold"]["action"], "BUY")

    def test_buy_drawdown_sell_and_reject_each_kind_of_mismatch(self):
        prices = ["10"] * 19 + ["20", "20", "5", "5"]
        events = []
        for i in range(4):
            batch = {symbol: dict(closes=prices[i:i + 20], tradable=True, snapshot=None)
                     for symbol in ("SIM-A", "SIM-B")}
            with patch.object(obs, "inputs", return_value=batch):
                events.append(self.record(i))
        daily = obs.report(self.root, daily_shadow=True)["daily_shadow"]
        sale = daily["2026-10-04"]["accounts"]["SIM-A:sma20"]
        self.assertEqual(sale["action"], "SELL")
        self.assertGreater(Decimal(sale["drawdown_pct"]), 75)
        self.assertGreater(Decimal(sale["cost"]), 0)
        row = events[-1]["rows"]["SIM-A:sma20"]
        for field, bad in (("equity", "9999"), ("cost", "0"), ("drawdown_pct", "0"),
                           ("action", "BUY"), ("target", 1), ("next_target", 1)):
            with self.subTest(field=field), patch.dict(row, {field: bad}):
                with self.assertRaisesRegex(DataError, "OBS_SHADOW"):
                    compare(events, self.start.date())
