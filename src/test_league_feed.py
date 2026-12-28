"""Synthetic market and funding histories, independent of Binance availability."""

from datetime import date, datetime, UTC
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import league_feed as f


class LeagueHistory(unittest.TestCase):
    def test_calculation_slots_sign_zero_and_interval_switch(self):
        day = int(datetime(2022, 1, 1, tzinfo=UTC).timestamp()) // 3600
        hours = (0, 8, 12, 16, 18, 20, 22)
        lines = [f.HEADER] + [
            f"{(day + h) * f.HOUR + 3},{interval},{value}"
            for h, interval, value in zip(
                hours,
                (8, 8, 4, 4, 2, 2, 2),
                ("0", "-0.0001", "1E-8", "0", "0.002", "0", "0.0001"),
            )
        ]
        series = f._rates("\n".join(lines), "2022-01")
        rates, events, gaps = f._calendar(series, day, day + 24)
        self.assertEqual(rates[8], -0.0001)
        self.assertEqual(rates[12], 1e-8)
        self.assertTrue(events[0])
        self.assertFalse(events[1])
        self.assertFalse(gaps.any())
        missing = series[:5] + series[6:]
        _, events, gaps = f._calendar(missing, day, day + 24)
        self.assertFalse(events[20])
        self.assertTrue(gaps[20])
        self.assertEqual(gaps.sum(), 1)

    def test_bad_rates_and_unbounded_gaps(self):
        for values in (
            "0,8,0",
            "1640995200000,8,nan",
            "1640995200000,8,-2",
            "1640995200000,7,0",
            "1640995800000,8,0",
            "1640995200000,8,0\n1640995200000,8,0",
        ):
            with self.assertRaises(f.DataError):
                f._rates(f.HEADER + "\n" + values, "2022-01")
        with self.assertRaisesRegex(f.DataError, "LEAGUE_RATE_COVERAGE"):
            f._calendar([(1, 8, 0, 0)], 0, 8)
        with self.assertRaisesRegex(f.DataError, "LEAGUE_RATE_GAP"):
            f._calendar([(0, 8, 0, 0), (9, 4, 0, 0)], 0, 12)

    def test_scope(self):
        self.assertEqual(len(f.ASSETS), 50)
        with patch.object(f, "datetime") as clock:
            clock.now.return_value = datetime(2027, 1, 1, tzinfo=UTC)
            self.assertEqual(len(f._months("2026-12-01")), 60)
            self.assertEqual(f._months("2027-01-01")[-1], "2026-12")
            for bad in (None, "2026-11-01", "2026-12-02", "2027-02-01"):
                with self.assertRaises(f.DataError):
                    f._months(bad)
        with self.assertRaises(f.DataError):
            f._url("../BTC", "2021-12", "klines")
        with self.assertRaises(f.DataError):
            f.sync_all(None, "2026-12-01", True)

    def test_delivery_starts_with_first_complete_day_and_replays(self):
        start = f.price._hour(date(2026, 11, 1))
        candles = [None] * 30 + [(101, 103, 99, 100, 2)] * (720 - 30)
        payments = [(start + h, 8, 0.0001, 0) for h in range(32, 720, 8)]

        def archive(root, asset, m, k, client):
            self.assertEqual(m, "2026-11")
            return (candles.copy() if k == "klines" else payments), "a" * 64

        with (
            tempfile.TemporaryDirectory() as data,
            patch.object(f, "STARTS", {"BTC": "2026-11"}),
            patch.object(f, "_months", return_value=["2026-11"]),
            patch.object(f, "_archive", side_effect=archive),
        ):
            root = Path(data)
            key = f.sync(root, "BTC", "2026-12-01")
            bars = f.load(root, "BTC", key)
            self.assertEqual(bars["time"][0], (start + 48) * 3600)
            self.assertEqual(len(bars["funding"]), 28 * 24)
            np.testing.assert_array_equal(
                bars["funding_event"], np.arange(28 * 24) % 8 == 0
            )
            payments[6] = (payments[6][0], 8, -0.01, 0)
            with self.assertRaisesRegex(f.DataError, "LEAGUE_REPLAY"):
                f.load(root, "BTC", key)

    def test_daily_repair_requires_identical_overlap(self):
        start = f.price._hour(date(2026, 11, 1))
        day = [(101, 103, 99, 100, 2)] * 24
        month = day * 30
        month[34] = None
        events = [(start + h, 8, 0.0001, 0) for h in range(0, 720, 8)]

        def archive(root, asset, m, k, client):
            if k == "fundingRate":
                return events, "a" * 64
            if m == "2026-11":
                return month.copy(), "b" * 64
            self.assertEqual(m, "2026-11-02")
            return day, "c" * 64

        with (
            patch.object(f, "STARTS", {"BTC": "2026-11"}),
            patch.object(f, "_months", return_value=["2026-11"]),
            patch.object(f, "_archive", side_effect=archive),
        ):
            raw, bars = f._collect(None, "BTC", "2026-12-01", None)
            self.assertIn(b"2026-11-02", raw)
            self.assertEqual(bars["close"][34], 100)
            day[0] = (101, 103, 99, 102, 2)
            with self.assertRaisesRegex(f.DataError, "LEAGUE_CONFLICT"):
                f._collect(None, "BTC", "2026-12-01", None)

    def test_bad_checksum_does_not_create_cached_file(self):
        with (
            tempfile.TemporaryDirectory() as path,
            patch.object(
                f.price,
                "_get",
                side_effect=[
                    b"0" * 64 + b"  BTCUSDT-fundingRate-2026-11.zip\n",
                    b"zip",
                ],
            ),
        ):
            root = Path(path)
            with self.assertRaisesRegex(f.DataError, "LEAGUE_HASH"):
                f._archive(root, "BTC", "2026-11", "fundingRate", object())
            self.assertFalse((root / "league").exists())
