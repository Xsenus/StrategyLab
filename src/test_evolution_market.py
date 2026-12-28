"""Synthetic hourly archives only. No data service, settings or database."""

import calendar
from datetime import UTC, datetime
from decimal import Decimal, localcontext
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import evolution_market as market

SYMBOL = "ADA/USDT"
MONTH = "2019-01"
NAME = "ADAUSDT-1h-2019-01.zip"
FIRST = int(market.START.timestamp()) * 1000


def archive(name, lines):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name[:-4] + ".csv", ("\n".join(lines) + "\n").encode())
    return out.getvalue()


def candle(stamp):
    return [
        str(stamp),
        "0.00000001",
        "3",
        "0.00000001",
        "2",
        "0.00000001",
        str(stamp + market.HOUR_MS - 1),
        "1",
        "1",
        "0",
        "0",
        "0",
    ]


def fixture(client, symbol, month, proof):
    name = market._path(symbol, month).rsplit("/", 1)[1]
    year, m = map(int, month.split("-"))
    first = int(datetime(year, m, 1, tzinfo=UTC).timestamp()) * 1000
    lines = [
        ",".join(candle(first + i * market.HOUR_MS))
        for i in range(24 * calendar.monthrange(year, m)[1])
        if month != MONTH or i != 1
    ]
    # ZIP file creation time changes normally. Pin the date in the fixture.
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo(name[:-4] + ".csv"), "\n".join(lines).encode())
    raw = out.getvalue()
    return f"{market.sha(raw)}  {name}\n".encode() if proof else raw


class EvolutionMarket(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_calendar_cache_pinning_and_aggregation(self):
        with patch.object(market, "_get", side_effect=fixture) as network:
            digest = market.sync(self.root, SYMBOL)
            self.assertEqual(network.call_count, 48)
        with patch.object(market, "_get", side_effect=AssertionError):
            self.assertEqual(digest, market.sync(self.root, SYMBOL))
            cache = self.root / "evolution" / "cache" / "ADAUSDT" / NAME
            cache.write_bytes(b"corrupt")
            with self.assertRaisesRegex(market.DataError, "EVOLUTION_CHECKSUM"):
                market.sync(self.root, SYMBOL)
            hourly, four, daily = [
                market.load(self.root, SYMBOL, digest, f) for f in ("1h", "4h", "1d")
            ]
            self.assertEqual((len(hourly), len(four), len(daily)), (17544, 4386, 731))
            self.assertEqual(hourly[0]["time_utc"], "2019-01-01T00:00:00Z")
            self.assertEqual(hourly[-1]["time_utc"], "2020-12-31T23:00:00Z")
            self.assertEqual(daily[424]["time_utc"], "2020-02-29T00:00:00Z")
            for group, i, vol in (
                (hourly, 1, "0"),
                (four, 0, "0.00000003"),
                (daily, 0, "0.00000023"),
            ):
                self.assertEqual(group[i]["tradable"], "false")
                self.assertEqual(group[i]["missing_hours"], 1)
                self.assertEqual(group[i]["volume"], vol)
                self.assertEqual(group[i + 1]["tradable"], "true")
            self.assertEqual(hourly[1]["close"], hourly[0]["close"])
            self.assertEqual(four[0]["open"], "0.00000001")
            path = self.root / "evolution" / "markets" / digest / NAME
            path.write_bytes(b"substitution")
            with self.assertRaisesRegex(market.DataError, "EVOLUTION_CHECKSUM"):
                market.load(self.root, SYMBOL, digest, "1d")

    def test_no_redirect_or_fallback_for_throttle(self):
        for status in (301, 403, 429):
            client = Mock()
            client.getresponse.return_value.__enter__ = Mock(
                return_value=Mock(status=status)
            )
            client.getresponse.return_value.__exit__ = Mock(return_value=False)
            with self.assertRaisesRegex(market.DataError, f"HTTP_{status}"):
                market._get(client, SYMBOL, MONTH, True)
            client.request.assert_called_once_with(
                "GET",
                f"/data/spot/monthly/klines/ADAUSDT/1h/{NAME}.CHECKSUM",
                headers={"User-Agent": "StrategyLab/1"},
            )

    def test_refresh_cannot_change_an_already_pinned_release(self):
        with patch.object(market, "_get", side_effect=fixture):
            earlier = market.sync(self.root, SYMBOL)
        # A supplier replaces January. Other monthly ZIPs must be reused.
        lines = [",".join(candle(FIRST + i * market.HOUR_MS)) for i in range(31 * 24)]
        updated = archive(NAME, lines)

        def revised(client, symbol, month, proof):
            if month == MONTH:
                if proof:
                    return f"{market.sha(updated)}  {NAME}\n".encode()
                return updated
            self.assertTrue(proof)
            return fixture(client, symbol, month, proof)

        with patch.object(market, "_get", side_effect=revised) as network:
            newer = market.sync(self.root, SYMBOL, refresh=True)
            self.assertEqual(network.call_count, 25)
        self.assertNotEqual(newer, earlier)
        for digest, expected in [(earlier, 1), (newer, 0)]:
            bars = market.load(self.root, SYMBOL, digest, "4h")
            self.assertEqual(bars[0]["missing_hours"], expected)

    def test_scope_before_io(self):
        client = Mock()
        for symbol, month in ((SYMBOL, "2021-01"), (SYMBOL, "2018-12"), ("foo", MONTH)):
            with self.assertRaises(market.DataError):
                market._get(client, symbol, month, False)
        client.request.assert_not_called()
        with self.assertRaises(market.DataError):
            market.sync(self.root, "../ADA")
        with self.assertRaises(market.DataError):
            market.load(self.root, SYMBOL, "../other", "1h")
        with self.assertRaises(market.DataError):
            market.load(self.root, SYMBOL, "a" * 64, "1m")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_checksum_does_not_publish_or_cache(self):
        with patch.object(market, "_get", return_value=b"0" * 64 + b"  other.zip"):
            with self.assertRaisesRegex(market.DataError, "EVOLUTION_PROOF"):
                market.sync(self.root, SYMBOL)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_utc_order_format_range_and_exact_zip_member(self):
        line = ",".join(candle(FIRST))
        with self.assertRaisesRegex(market.DataError, "EVOLUTION_MEMBER"):
            market._decode(NAME, archive("other.zip", [line]), MONTH)
        for lines in (
            [line, line],
            [",".join(candle(FIRST - market.HOUR_MS))],
            [",".join(candle(FIRST + 1))],
            [",".join(candle(FIRST + 31 * 24 * market.HOUR_MS))],
            [line + ",0"],
        ):
            with self.assertRaises(market.DataError):
                market._decode(NAME, archive(NAME, lines), MONTH)
        for i, invalid in (
            (1, "0"),
            (2, "1"),
            (3, "4"),
            (4, "nan"),
            (5, "-1"),
            (6, str(FIRST + 100)),
            (8, "0"),
            (9, "inf"),
        ):
            row = candle(FIRST)
            row[i] = invalid
            with self.assertRaises(market.DataError):
                market._decode(NAME, archive(NAME, [",".join(row)]), MONTH)

    def test_exceptional_short_close_blocks_every_enclosing_bar(self):
        stamp = 1582110000000
        name = "ADAUSDT-1h-2020-02.zip"
        row = candle(stamp)
        row[6] = "1582112132286"
        partial = market._decode(name, archive(name, [",".join(row)]), "2020-02")
        special = next(r for r in partial if r is not None)
        self.assertTrue(special[5])
        full = (*special[:5], False)
        points = market._grid([full, special] + [full] * 22)
        for width in market.FRAMES.values():
            bars = market._bars(points, width)
            self.assertEqual(sum(b["irregular_hours"] for b in bars), 1)
            self.assertEqual(sum(b["tradable"] == "false" for b in bars), 1)
        row[6] = str(stamp - 1)
        with self.assertRaisesRegex(market.DataError, "EVOLUTION_CLOSE"):
            market._decode(name, archive(name, [",".join(row)]), "2020-02")

    def test_invalid_close_on_empty_candle_is_not_exempt(self):
        row = candle(FIRST)
        row[1:6] = ["2", "2", "2", "2", "0"]
        row[6:9] = ["0000000000000", "0", "0"]
        with self.assertRaisesRegex(market.DataError, "EVOLUTION_CLOSE"):
            market._decode(NAME, archive(NAME, [",".join(row)]), MONTH)

    def test_no_backward_fill_and_no_unbounded_outage(self):
        full = (1, 3, 1, 2, 1, False)
        for rows in ([None, full], [full] + [None] * 25, [full, None] * 121):
            with self.assertRaisesRegex(market.DataError, "EVOLUTION_GAP"):
                market._grid(rows)
        with self.assertRaisesRegex(market.DataError, "EVOLUTION_EMPTY_PRICE"):
            market._grid([full, (3, 3, 3, 3, 0, False)])
        with localcontext() as ctx:
            ctx.prec = 3
            first = (*map(Decimal, (1, 5, 1, 3, "9.00000001")), False)
            second = (*map(Decimal, (2, 9, 2, 6, "0.00000001")), False)
            candidate = market._bars(market._grid([first, None, second, second]), 4)[0]
        self.assertEqual(
            [candidate[k] for k in ("open", "high", "low", "close", "volume")],
            ["1", "9", "1", "6", "9.00000003"],
        )
