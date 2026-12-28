"""Private daily calendars and source replay with in-memory market fixtures."""

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZIP_DEFLATED, ZipFile

import director_history as dh


def annual():
    first, count, _ = dh._year(2012)
    return {
        "data": {
            "pair": "BTC/USD",
            "ohlc": [
                dict(
                    timestamp=str(first + day * 86400),
                    open="4",
                    high="4",
                    low="4",
                    close="4",
                    volume="1",
                )
                for day in range(count)
            ],
        }
    }


def monthly():
    name = "BTCUSDT-5m-2018-07.zip"
    origin = int(datetime(2018, 7, 1, tzinfo=UTC).timestamp()) * 1000
    rows = []
    for i in range(31 * 288):
        start = origin + i * 300000
        rows.append(f"{start},4,4,4,4,1,{start + 299999},4,1,0,0,0")
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as z:
        z.writestr(name[:-4] + ".csv", "\n".join(rows))
    raw = buf.getvalue()
    return name, raw, f"{dh.sha(raw)}  {name}\n".encode()


class DirectorHistoryTest(unittest.TestCase):
    def test_calendars_are_disjoint_from_reserved_years(self):
        self.assertEqual(len(tuple(dh._sources())), 51)
        for _, segment, asset, start, end in dh._sources():
            if segment == "cycles":
                first, n, path = dh._year(start)
                self.assertTrue(
                    path.endswith(f"limit={n}&end={first + 86400 * (n - 1)}")
                )
                self.assertLess(first + 86400 * (n - 1), 1609459200)
            else:
                months = dh.market.months(asset + "/USDT", start, end)
                self.assertTrue(
                    all(m < "2021-01" or "2026-01" <= m <= "2026-11" for m in months)
                )
        client = MagicMock()
        for year in (2011, 2021, 2024, 2025, 2026, 2012.0, False):
            with self.assertRaisesRegex(dh.DataError, "PERIOD"):
                dh._download(client, year)
        client.request.assert_not_called()

    def test_source_boundary(self):
        for status in (302, 403, 429):
            client = MagicMock()
            client.getresponse.return_value.__enter__.return_value.status = status
            with self.assertRaisesRegex(dh.DataError, f"BITSTAMP_HTTP_{status}"):
                dh._download(client, 2012)
            self.assertEqual(client.request.call_count, 1)
        with self.assertRaisesRegex(dh.DataError, "DUPLICATE"):
            dh._bitstamp(2012, b'{"data":{},"data":{}}', None)

    def test_annual_grid_and_inactive_days(self):
        package = annual()
        rows = package["data"]["ohlc"]
        rows[2]["volume"] = "0"
        bars = dh._bitstamp(2012, dh.compact(package), None)
        self.assertEqual(len(bars), 366)
        self.assertEqual(bars[2]["tradable"], "false")
        self.assertEqual(bars[59]["time_utc"], "2012-02-29T00:00:00Z")
        for field, value in (
            ("timestamp", rows[0]["timestamp"]),
            ("low", "8"),
            ("high", "NaN"),
            ("close", "0"),
            ("volume", "-1"),
            ("volume", False),
        ):
            bad = annual()
            bad["data"]["ohlc"][1][field] = value
            with self.assertRaises(dh.DataError):
                dh._bitstamp(2012, dh.compact(bad), None)
        rows[2].update(open="8", high="8", low="8", close="8")
        with self.assertRaisesRegex(dh.DataError, "EMPTY"):
            dh._bitstamp(2012, dh.compact(package), None)
        rows.pop()
        with self.assertRaisesRegex(dh.DataError, "DAYS"):
            dh._bitstamp(2012, dh.compact(package), None)

    def test_offline_sync_and_replay_check_different_layers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        directory = root / "director" / "history"
        self.enterContext(
            patch.multiple(
                dh,
                YEARS=(2012,),
                ASSETS=("BTC",),
                PARTS={"early": (("2018-07", "2018-07"),)},
                SEGMENTS={
                    "cycles": ("2012-01-01", "2012-12-31", ("BTC",)),
                    "early": ("2018-07-01", "2018-07-31", ("BTC",)),
                },
            )
        )
        name, raw, proof = monthly()
        cache = root / "intraday" / "cache" / "BTCUSDT"
        cache.mkdir(parents=True)
        (cache / name).write_bytes(raw)
        (cache / (name + ".CHECKSUM")).write_bytes(proof)
        source = dh.compact(annual())
        with (
            patch.object(dh.http.client, "HTTPSConnection"),
            patch.object(dh, "_download", return_value=source),
            patch.object(dh.market, "_get", side_effect=AssertionError),
        ):
            digest = dh.sync(root)
        (cache / name).write_bytes(b"modified")
        with patch.object(
            dh.http.client, "HTTPSConnection", side_effect=AssertionError
        ):
            self.assertEqual(dh.sync(root), digest)
            self.assertEqual(dh.verify(root, digest)["cycles"]["days"], 366)
            self.assertEqual(len(dh.load(root, digest)["early"]["BTC"]), 31)
            with self.assertRaises(dh.DataError):
                dh.load(root, "../bad")
        with (
            patch.object(dh.http.client, "HTTPSConnection"),
            patch.object(dh, "_download", return_value=b"invalid"),
            self.assertRaises(dh.DataError),
        ):
            dh.sync(root, refresh=True)
        self.assertEqual(dh.sync(root), digest)
        (directory / "sources" / dh.sha(source) / "year.json").write_bytes(
            source + b" "
        )
        with self.assertRaisesRegex(dh.DataError, "DIRECTOR_SOURCE"):
            dh.verify(root, digest)
        (directory / "snapshots" / digest / "daily.json").write_bytes(b"{}")
        with self.assertRaisesRegex(dh.DataError, "DIRECTOR_PAYLOAD"):
            dh.sync(root)
