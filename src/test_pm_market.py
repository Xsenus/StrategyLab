"""Offline fixtures for the 50-coin allocator, including exchange faults."""

from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pm_market as market


def candle(i, volume):
    ms = market.EPOCH + i * market.MS
    # The base quantity and USDT turnover deliberately differ.
    return [
        ms,
        "2",
        "2",
        "2",
        "2",
        str(volume),
        ms + market.MS - 1,
        str(volume * 2),
        int(bool(volume)),
        "0",
        "0",
        "0",
    ]


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "allocator" / "market"
        self.names = sorted(market.CANDIDATES)[:53]
        self.selected = self.names[3:]
        self.end = 32
        self.calls = []
        self.mutate = lambda asset, rows: rows
        self.enterContext(patch.object(market.quotes, "_get", side_effect=self.fetch))
        self.enterContext(patch.object(market.time, "time", side_effect=self.clock))
        self.enterContext(patch.object(market.http.client, "HTTPSConnection"))

    def clock(self):
        return (market.EPOCH + self.end * market.MS) // 1000 + 900

    def day(self):
        return (market.START + timedelta(days=self.end)).isoformat()

    def fetch(self, client, path, limit):
        del client, limit
        if path == "/api/v3/time":
            return {"serverTime": self.clock() * 1000}
        if path.startswith("/api/v3/exchangeInfo?"):
            return {
                "symbols": [
                    dict(
                        symbol=a + "USDT",
                        baseAsset=a,
                        quoteAsset="USDT",
                        status="TRADING",
                        isSpotTradingAllowed=True,
                    )
                    for a in self.names + ["USDC", "EUR", "PAXG", "BTCUP"]
                ]
            }
        self.assertTrue(path.startswith("/api/v3/klines?"))
        args = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
        self.assertEqual(args["interval"], "1d")
        self.assertTrue(args["symbol"].endswith("USDT"))
        a = args["symbol"][:-4]
        weight = self.names.index(a) + 1
        start, rem = divmod(int(args["startTime"]) - market.EPOCH, market.MS)
        self.assertEqual(rem, 0)
        count = int(args["limit"])
        self.assertTrue(1 <= count <= 1000)
        stop = start + count
        self.assertTrue(0 <= start < stop <= self.end)
        self.assertEqual(int(args["endTime"]), market.EPOCH + stop * market.MS - 1)
        self.calls.append((a, start, stop))
        # A low-ranked asset gets a spike AFTER the ranking month.
        rows = [
            candle(i, 10**9 if i >= 31 and weight == 1 else weight)
            for i in range(start, stop)
        ]
        return self.mutate(a, rows)

    def test_january_turnover_only_and_closed_days(self):
        key = market.sync(self.root, self.day())
        data = market.load(self.root, key)
        self.assertEqual(list(data), self.selected)
        self.assertEqual(len(self.calls), 53)
        self.assertEqual(len(data[self.selected[0]]), 32)
        self.assertEqual(
            data[self.selected[0]][-1],
            dict(
                time_utc="2026-02-01T00:00:00Z", close="2", volume="8", tradable="true"
            ),
        )
        self.assertEqual(
            market._rank({a: [candle(0, 2)] for a in reversed(self.names)}),
            self.names[:50],
        )
        with patch.object(
            market.http.client, "HTTPSConnection", side_effect=AssertionError("network")
        ):
            self.assertEqual(
                market.sync(self.root, self.day(), self.selected[::-1]), key
            )
            self.assertEqual(market.load(self.root, key), data)

    def test_append_only_gaps_preserve_past_and_full_blocks(self):
        key = market.sync(self.root, self.day())
        first = market.load(self.root, key)
        self.end = 66
        self.calls.clear()
        newer = market.sync(self.root, self.day(), self.selected)
        self.assertNotEqual(newer, key)
        self.assertEqual(self.calls, [(a, 32, 66) for a in self.selected])
        self.assertEqual(market.load(self.root, key), first)
        second = market.load(self.root, newer)
        for a in self.selected:
            self.assertEqual(second[a][:32], first[a])
            self.assertEqual(len(second[a]), 66)
        blocks = list((self.folder / "blocks").iterdir())
        self.assertEqual(len(blocks), 4)
        with self.assertRaisesRegex(ValueError, "PM_MARKET_ROSTER"):
            market.sync(self.root, self.day(), self.names[:50])
        with self.assertRaisesRegex(ValueError, "PM_MARKET_ORDER"):
            market.sync(self.root, "2026-02-03")

    def test_today_listing_skipped_only_during_initial_selection(self):
        self.mutate = lambda a, rows: [] if a == self.names[-1] else rows
        key = market.sync(self.root, self.day())
        self.assertEqual(list(market.load(self.root, key)), self.names[2:-1])

    def test_zero_volume_and_short_history_excluded_only_at_selection(self):
        latest, other = self.names[-2:]

        def screen(a, rows):
            if a == latest:
                return rows[1:]
            if a == other:
                return rows[:-1] + [candle(31, 0)]
            if a == self.names[-3]:
                rows[10] = candle(10, 0)
            return rows

        self.mutate = screen
        data = market.load(self.root, market.sync(self.root, self.day()))
        self.assertEqual(list(data), self.names[1:-2])
        self.assertEqual(data[self.names[-3]][10]["tradable"], "false")
        self.end += 1
        self.mutate = lambda a, rows: [candle(32, 0)]
        with self.assertRaisesRegex(ValueError, "PM_MARKET_INACTIVE"):
            market.sync(self.root, self.day(), list(data))
        self.assertFalse((self.folder / "days" / self.day()).exists())

    def test_malformed_partial_and_missing_updates_do_not_publish(self):
        key = market.sync(self.root, self.day())
        self.end += 2
        for invalid in (
            [],
            [candle(32, 1)],
            [candle(33, 1)] * 2,
            [candle(32, 1), candle(34, 1)],
            [candle(32, 1), candle(33, -1)],
        ):
            with self.subTest(length=len(invalid)):
                self.mutate = lambda a, rows: (
                    invalid if a == self.selected[-1] else rows
                )
                with self.assertRaises(ValueError):
                    market.sync(self.root, self.day(), self.selected)
                self.assertFalse((self.folder / "days" / self.day()).exists())
        self.assertEqual(list(market.load(self.root, key)), self.selected)

    def test_tampering_requires_new_snapshot_and_original_pin(self):
        key = market.sync(self.root, self.day())
        meta = market._read(self.folder / "snapshots", key, 65536)
        altered = market._write(
            self.folder / "snapshots", dict(meta, assets=self.names[:50])
        )
        with self.assertRaisesRegex(ValueError, "PM_MARKET_RANK"):
            market.load(self.root, altered)
        block = self.folder / "blocks" / meta["blocks"][-1] / "data.json"
        block.write_bytes(block.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "PM_MARKET_DIGEST"):
            market.load(self.root, key)
        with self.assertRaisesRegex(ValueError, "PM_MARKET_DIGEST"):
            market.sync(self.root, self.day())

    def test_invalid_day_assets_and_exchange_clock_fail_before_candles(self):
        with self.assertRaisesRegex(ValueError, "PM_MARKET_WINDOW"):
            market.sync(self.root, "2025-11-12")
        for invalid in [self.names[:49], ["BTC"] * 50, self.names[:49] + ["USD"]]:
            with self.assertRaisesRegex(ValueError, "PM_MARKET_ASSETS"):
                market.sync(self.root, self.day(), invalid)
        with self.assertRaisesRegex(ValueError, "PM_MARKET_CLOCK"):
            market.sync(self.root, "2026-02-01")
        self.names = self.names[:49]
        with self.assertRaisesRegex(ValueError, "PM_MARKET_COVERAGE"):
            market.sync(self.root, self.day())
        self.assertEqual(self.calls, [])

    def test_rate_limit_survives_restart(self):
        error = market.quotes.QuoteError("FLEET_RATE_LIMIT", status=429, retry_after=90)
        with patch.object(market.quotes, "_get", side_effect=error):
            with self.assertRaises(market.quotes.QuoteError):
                market.sync(self.root, self.day())
        with patch.object(
            market.http.client, "HTTPSConnection", side_effect=AssertionError("network")
        ):
            with self.assertRaises(market.quotes.QuoteError) as failure:
                market.sync(self.root, self.day())
            self.assertGreaterEqual(failure.exception.retry_after, 90)

    def test_split_requests_at_exchange_limit(self):
        self.end = 1208
        self.assertEqual(len(market._fetch(None, self.names[0], 2, 1208)), 1206)
        self.assertEqual(
            self.calls, [(self.names[0], 2, 1002), (self.names[0], 1002, 1208)]
        )


if __name__ == "__main__":
    unittest.main()
