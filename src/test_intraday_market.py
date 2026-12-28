"""Synthetic monthly spot fixtures. No database or external requests."""

import calendar
from datetime import UTC, datetime
from decimal import localcontext
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import intraday_market as market

SYMBOL = "SOL/USDT"
MONTH = "2026-02"
NAME = "SOLUSDT-5m-2026-02.zip"


def candle(month=MONTH, i=0):
    first = int(datetime.fromisoformat(month + "-01").replace(tzinfo=UTC).timestamp())
    unit = 1_000_000 if month.startswith("2026") else 1_000
    stamp = (first + i * 300) * unit
    return [
        str(stamp),
        "1",
        "4",
        "0.1",
        "2",
        "0.00000001",
        str(stamp + 300 * unit - 1),
        "0.00000002",
        "1",
        "0",
        "0",
        "0",
    ]


def archive(name, rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            zipfile.ZipInfo(name[:-4] + ".csv"),
            "\n".join(",".join(row) for row in rows).encode(),
            compress_type=zipfile.ZIP_DEFLATED,
        )
    raw = buf.getvalue()
    return raw, f"{market.sha(raw)}  {name}\n".encode()


def page(name=NAME, month=MONTH, missing=()):
    days = calendar.monthrange(*map(int, month.split("-")))[1]
    return archive(
        name, (candle(month, i) for i in range(days * 288) if i not in missing)
    )


class IntradayMarket(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cache = self.root / "intraday" / "cache" / "SOLUSDT"

    def test_scopes_checked_before_io(self):
        self.assertEqual(len(market.SYMBOLS), 12)
        self.assertEqual(
            market.months("TRX/USDT", "2018-12", "2019-01"), ("2018-12", "2019-01")
        )
        self.assertEqual(len(market.months(SYMBOL, "2026-01", "2026-11")), 11)
        for pair, start, end in (
            ("BTC/USDT", "2018-06", "2018-07"),
            ("ADA/USDT", "2020-01", "2020-12"),
            ("XRP/USDT", "2020-12", "2026-01"),
            ("ETH/USDT", "2021-01", "2021-01"),
            ("LTC/USDT", "2025-12", "2026-01"),
            (SYMBOL, "2019-01", "2019-01"),
            (SYMBOL, "2026-11", "2026-12"),
            (SYMBOL, "2026-04", "2026-03"),
            (SYMBOL, None, MONTH),
            ("../USDT", MONTH, MONTH),
        ):
            with (
                self.subTest(pair=pair, start=start),
                patch.object(market, "_get") as download,
            ):
                with self.assertRaises(market.DataError):
                    market.sync(self.root, pair, start, end)
                download.assert_not_called()
        client = MagicMock()
        with self.assertRaises(market.DataError):
            market._get(client, "BTC/USDT", "2023-07", False)
        client.request.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_http_boundary_no_redirect_or_denial_retry(self):
        for status in (301, 403, 429):
            client = MagicMock()
            client.getresponse.return_value.__enter__.return_value.status = status
            with self.assertRaisesRegex(market.DataError, f"HTTP_{status}"):
                market._get(client, SYMBOL, MONTH, True)
            client.request.assert_called_once_with(
                "GET",
                f"/data/spot/monthly/klines/SOLUSDT/5m/{NAME}.CHECKSUM",
                headers={"User-Agent": "StrategyLab/1"},
            )

    def test_replay_revalidates_dates_before_opening_archives(self):
        forged = market.encode({"symbol": SYMBOL, "start": "2025-01", "end": "2025-02"})
        digest = market.sha(forged)
        folder = self.root / "intraday" / "markets" / digest
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_bytes(forged)
        with patch.object(market, "_read", side_effect=AssertionError):
            with self.assertRaisesRegex(market.DataError, "SCOPE"):
                market.load(self.root, SYMBOL, digest, "5m")
            with self.assertRaisesRegex(market.DataError, "FRAME"):
                market.load(self.root, SYMBOL, digest, "1m")

    def test_archive_and_row_constraints(self):
        row = candle()
        for bad, code in (
            (archive("wrong.zip", [row])[0], "MEMBER"),
            (b"bad", "ZIP"),
            (archive(NAME, [row, row])[0], "CALENDAR"),
            (archive(NAME, [candle(i=-1)])[0], "CALENDAR"),
            (archive(NAME, [candle(i=28 * 288)])[0], "CALENDAR"),
            (archive(NAME, [candle("2020-02")])[0], "COLUMNS"),
        ):
            with self.assertRaisesRegex(market.DataError, code):
                market._decode(NAME, bad, MONTH)
        for k, value, code in (
            (0, str(int(row[0]) + 1), "CALENDAR"),
            (1, "1e1", "NUMBER"),
            (2, "1", "OHLC"),
            (3, "0", "OHLC"),
            (4, "nan", "NUMBER"),
            (5, "-1", "NUMBER"),
            (5, "0", "TRADES"),
            (6, str(int(row[6]) - 1), "CLOSE"),
            (6, row[6][:-3], "COLUMNS"),
            (8, "1.4", "NUMBER"),
            (8, "0", "TRADES"),
        ):
            altered = row.copy()
            altered[k] = value
            with self.subTest(k=k), self.assertRaisesRegex(market.DataError, code):
                market._decode(NAME, archive(NAME, [altered])[0], MONTH)

    def test_pin_cache_replay_and_aggregation(self):
        raw, proof = page(missing=(1,))
        with patch.object(market, "_get", side_effect=[proof, raw]):
            digest = market.sync(self.root, SYMBOL, MONTH, MONTH)
        with patch.object(market, "_get", side_effect=AssertionError):
            self.assertEqual(market.sync(self.root, SYMBOL, MONTH, MONTH), digest)
            (self.cache / NAME).write_bytes(b"corrupt")
            with self.assertRaisesRegex(market.DataError, "CHECKSUM"):
                market.sync(self.root, SYMBOL, MONTH, MONTH)
            self.assertEqual(
                market.FRAMES,
                {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440},
            )
            with localcontext() as context:
                context.prec = 2
                for frame, minutes in market.FRAMES.items():
                    bars = market.load(self.root, SYMBOL, digest, frame)
                    self.assertEqual(len(bars), 28 * 1440 // minutes)
                    self.assertEqual(bars[0]["time_utc"], "2026-02-01T00:00:00Z")
                    affected = bars[int(minutes == 5)]
                    self.assertEqual(affected["tradable"], "false")
                    self.assertEqual(affected["missing_minutes"], 5)
                    self.assertEqual(affected["inactive_minutes"], 5)
                    self.assertEqual(affected["irregular_minutes"], 0)
                    self.assertEqual(bars[2]["tradable"], "true")
                    if minutes == 5:
                        self.assertEqual(bars[-1]["time_utc"], "2026-02-28T23:55:00Z")
                        self.assertEqual(affected["volume"], "0")
                        self.assertEqual(affected["open"], bars[0]["close"])
                        self.assertNotEqual(affected["open"], bars[2]["open"])
                    else:
                        self.assertEqual(
                            affected["volume"], f"0.{minutes // 5 - 1:08d}"
                        )
                        self.assertEqual(
                            [affected[k] for k in ("open", "high", "low", "close")],
                            ["1", "4", "0.1", "2"],
                        )
            folder = self.root / "intraday" / "markets" / digest
            with self.assertRaisesRegex(market.DataError, "MANIFEST"):
                market.load(self.root, "BTC/USDT", digest, "1h")
            (folder / NAME).write_bytes(b"substitution")
            with self.assertRaisesRegex(market.DataError, "CHECKSUM"):
                market.load(self.root, SYMBOL, digest, "1d")
            (folder / "manifest.json").write_bytes(b"{}")
            with self.assertRaisesRegex(market.DataError, "DIGEST"):
                market.load(self.root, SYMBOL, digest, "1d")

    def test_refresh_and_failed_publications(self):
        raw, proof = page()
        for bad, code in (
            ([proof, b"bad"], "CHECKSUM"),
            ([proof.replace(b"SOL", b"BTC")], "PROOF"),
        ):
            with (
                patch.object(market, "_get", side_effect=bad),
                self.assertRaisesRegex(market.DataError, code),
            ):
                market.sync(self.root, SYMBOL, MONTH, MONTH)
            self.assertFalse((self.root / "intraday").exists())
        with patch.object(market, "_get", side_effect=[proof, raw, proof]):
            digest = market.sync(self.root, SYMBOL, MONTH, MONTH)
            self.assertEqual(
                market.sync(self.root, SYMBOL, MONTH, MONTH, refresh=True), digest
            )
        other, revised = page(missing=(1,))
        with patch.object(market, "_get", side_effect=[revised, other]):
            updated = market.sync(self.root, SYMBOL, MONTH, MONTH, refresh=True)
        self.assertNotEqual(digest, updated)
        self.assertEqual(
            market.load(self.root, SYMBOL, digest, "1d")[0]["missing_minutes"], 0
        )
        self.assertEqual(
            market.load(self.root, SYMBOL, updated, "1d")[0]["missing_minutes"], 5
        )

    def test_old_millisecond_leap_day_and_utc_boundary(self):
        def read(month, name):
            return page(name, month, (0,) if month.endswith("-03") else ())

        files, bars = market._collect("TRX/USDT", "2020-02", "2020-03", read, "30m")
        self.assertEqual(len(bars), 60 * 48)
        self.assertEqual(bars[29 * 48 - 1]["time_utc"], "2020-02-29T23:30:00Z")
        self.assertEqual(bars[29 * 48]["time_utc"], "2020-03-01T00:00:00Z")
        self.assertEqual(bars[29 * 48]["open"], "2")
        self.assertEqual(bars[29 * 48]["tradable"], "false")
        self.assertEqual(json.loads(files["manifest.json"])["missing_minutes"], 5)
        with self.assertRaisesRegex(market.DataError, "GAP"):
            market._collect("TRX/USDT", "2020-03", "2020-03", read)

    def test_known_irregular_close_never_authorizes_a_fill(self):
        month, name = "2020-02", "BTCUSDT-5m-2020-02.zip"
        index = (1582112100000 - int(candle(month)[0])) // 300000
        partial = candle(month, index)
        partial[6] = "1582112132286"
        raw, _ = archive(name, [candle(month, index - 1), partial])
        origin, rows = market._decode(name, raw, month)
        grid = market._Grid()
        points = [grid.append(row) for row in rows[index - 1 : index + 1]]
        bar = list(market._bars(origin, points, 5))[1]
        self.assertEqual(
            (bar["irregular_minutes"], bar["inactive_minutes"], bar["tradable"]),
            (5, 5, "false"),
        )
        partial[6] = "1582112137000"
        with self.assertRaisesRegex(market.DataError, "CLOSE"):
            market._decode(name, archive(name, [partial])[0], month)

    def test_zero_volume_and_gap_bound(self):
        grid = market._Grid()
        grid.append((1, 2, 1, 2, 1, False))
        grid.append((2, 2, 2, 2, 0, False))
        self.assertEqual((grid.inactive, grid.missing), (5, 0))
        with self.assertRaisesRegex(market.DataError, "EMPTY_PRICE"):
            grid.append((1, 1, 1, 1, 0, False))
        with self.assertRaisesRegex(market.DataError, "GAP"):
            for _ in range(288):
                grid.append(None)

    def test_march_interruption_without_trades_only_for_ada(self):
        month, name = "2020-03", "ADAUSDT-5m-2020-03.zip"
        index = (1583313600000 - int(candle(month)[0])) // 300000
        empty = candle(month, index)
        empty[1:9] = ["2", "2", "2", "2", "0", "1583313708160", "0", "0"]
        raw, _ = archive(name, [candle(month, index - 1), empty])
        _, rows = market._decode(name, raw, month)
        grid = market._Grid()
        grid.append(rows[index - 1])
        grid.append(rows[index])
        self.assertEqual((grid.irregular, grid.inactive, grid.missing), (5, 5, 0))
        other = name.replace("ADA", "BTC")
        with self.assertRaisesRegex(market.DataError, "CLOSE"):
            market._decode(other, archive(other, [empty])[0], month)


if __name__ == "__main__":
    unittest.main()
