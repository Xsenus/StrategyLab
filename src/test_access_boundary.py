"""The fixture supplies the entire HTTP transport. No market data is used."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import vision


def target(month):
    return f"/data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-{month}.zip"


class AccessBoundary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / vision.DENIAL_LOG
        self.connection = self.enterContext(patch("vision.http.client.HTTPSConnection"))
        self.http = self.connection.return_value
        reply = self.http.getresponse.return_value.__enter__.return_value
        reply.status, reply.read.return_value = 200, b"synthetic"

    def events(self):
        with closing(sqlite3.connect(self.log.as_uri() + "?mode=ro", uri=True)) as db:
            events = db.execute(
                "SELECT id,at_utc,operation,profile,symbol,month FROM denials ORDER BY id"
            ).fetchall()
        self.assertEqual([row[0] for row in events], list(range(1, len(events) + 1)))
        for row in events:
            self.assertEqual(datetime.fromisoformat(row[1]).tzinfo, UTC)
        return [row[2:] for row in events]

    def test_exact_archive_and_proof_paths_for_each_profile(self):
        for validation, final_month, count in ((False, "2020-12", 29), (True, "2023-12", 65)):
            client = vision.Client(self.root, validation=validation)
            months = list(vision.months(validation))
            self.assertEqual(len(months), count)
            self.assertEqual(months[0], date(2018, 8, 1))
            self.assertEqual(months[-1].isoformat()[:7], final_month)
            for symbol in vision.SYMBOLS:
                for first in months:
                    for suffix in ("", ".CHECKSUM"):
                        path = vision.endpoint(symbol, first, validation) + suffix
                        self.assertEqual(client.get(path), b"synthetic")
                        self.assertEqual(self.http.request.call_args.args, ("GET", path))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_connect_tunnel_stays_on_vision_and_stops_on_proxy_refusal(self):
        client = vision.Client(self.root, proxy=("proxy.invalid", 8080))
        self.connection.assert_called_once_with("proxy.invalid", 8080, timeout=12)
        self.http.set_tunnel.assert_called_once_with("data.binance.vision", port=443)
        self.http.request.side_effect = OSError("Tunnel connection failed: 403 Forbidden")
        with self.assertRaisesRegex(vision.DataError, "^PROXY_REFUSED$"):
            client.get(target("2019-01"))
        self.http.request.assert_called_once()

    def test_closed_periods_denied_before_cache_even_on_refresh(self):
        get = Mock(side_effect=AssertionError("transport"))
        expected = []
        with (patch.object(Path, "exists", side_effect=AssertionError("cache lookup")),
              patch.object(Path, "read_bytes", side_effect=AssertionError("cache read"))):
            for first in (date(2024, 1, 1), date(2025, 12, 1)):
                for refresh in (False, True):
                    with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                        vision.load_month(self.root, "ETH/USDT", first, get, refresh, validation=True)
                    expected.append(("month", "validation", "ETH/USDT", first.isoformat()[:7]))
        get.assert_not_called()
        self.assertEqual(self.events(), expected)
        self.assertEqual(list(self.root.iterdir()), [self.log])

    def test_repeated_parallel_requests_keep_every_denial(self):
        def request(i):
            path = target("2024-01") if i % 2 else target("2025-12") + ".CHECKSUM"
            with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                vision.Client(self.root, validation=True).get(path)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(request, range(24)))
        self.http.request.assert_not_called()
        self.assertEqual(Counter(self.events()), {
            ("archive", "validation", "BTC/USDT", "2024-01"): 12,
            ("checksum", "validation", "BTC/USDT", "2025-12"): 12,
        })

    def test_raw_paths_cannot_change_the_profile_or_leak_into_the_log(self):
        client = vision.Client(self.root)
        path = target("2020-12")
        bad = (path + "?key=private", path + "#private", path + "\n", path + ".CHECKSUM.CHECKSUM",
               path.replace("BTCUSDT", "ETHUSDT", 1), "https://private" + path,
               path.replace("/1d/", "/1d/../"), path.replace("1d", "%31d"),
               target("0000-12"), target("2020-00"), target("2020-13"), b"private", None)
        for value in bad:
            with self.subTest(value=value), self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                client.get(value)
        for value in ("2018-07", "2021-01", "2023-12", "2026-01"):
            with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                client.get(target(value))
        self.http.request.assert_not_called()
        self.assertEqual(self.events(), [("path", "development", None, None)] * len(bad) + [
            ("archive", "development", "BTC/USDT", value)
            for value in ("2018-07", "2021-01", "2023-12", "2026-01")
        ])
        self.assertNotIn(b"private", self.log.read_bytes())

    def test_invalid_profile_and_bad_month_cannot_select_validation(self):
        for profile in (1, "false", None):
            with self.assertRaises(vision.DataError):
                list(vision.months(profile))
            with self.assertRaises(vision.DataError):
                vision.endpoint("BTC/USDT", date(2022, 1, 1), profile)
            with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                vision.download(self.root, validation=profile)
        self.connection.assert_not_called()
        for symbol, day in (("private", date(2019, 1, 1)), ("BTC/USDT", "private"),
                            ("BTC/USDT", date(2019, 1, 2)), ("BTC/USDT", datetime(2019, 1, 1))):
            with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                vision.load_month(self.root, symbol, day, self.http.request)
        self.assertEqual(len(self.events()), 7)
        self.assertNotIn(b"private", self.log.read_bytes())
        self.http.request.assert_not_called()

    def test_bad_calendar_cannot_expand_the_download_window(self):
        with (patch("vision.months", return_value=[date(2024, 1, 1)]),
              self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$")):
            vision.download(self.root, validation=True)
        self.http.request.assert_not_called()
        events = self.events()
        self.assertTrue(events)
        self.assertTrue(all(event[3] == "2024-01" for event in events))

    def test_closed_month_rejected_before_opening_a_zip(self):
        with (patch("vision.zipfile.ZipFile", side_effect=AssertionError("archive read")),
              self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$")):
            vision.decode_page(b"", "BTCUSDT-1d-2024-01.zip", date(2024, 1, 1), True)

    def test_redirected_log_is_not_followed(self):
        other = self.root / "other.sqlite3"
        try:
            self.log.symlink_to(other)
        except (NotImplementedError, OSError):
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(vision.DataError, "^ACCESS_LOG_UNAVAILABLE$"):
            vision.Client(self.root).get(target("2025-01"))
        self.assertFalse(other.exists())
        self.http.request.assert_not_called()

    def test_missing_or_unwritable_log_does_not_enable_access(self):
        with self.assertRaisesRegex(vision.DataError, "^ACCESS_LOG_UNAVAILABLE$"):
            vision.Client().get(target("2024-01"))
        self.log.write_bytes(b"private")
        with self.assertRaisesRegex(vision.DataError, "^ACCESS_LOG_UNAVAILABLE$"):
            vision.load_month(self.root, "BTC/USDT", date(2025, 1, 1), self.http.request)
        self.assertEqual(self.log.read_bytes(), b"private")
        self.http.request.assert_not_called()

    def test_failed_insert_is_reported_and_previous_record_survives(self):
        client = vision.Client(self.root)
        with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
            client.get(target("2024-01"))
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute("CREATE TRIGGER skip BEFORE INSERT ON denials BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaisesRegex(vision.DataError, "^ACCESS_LOG_UNAVAILABLE$"):
            client.get(target("2024-01"))
        self.assertEqual(self.events(), [("archive", "development", "BTC/USDT", "2024-01")])
        self.http.request.assert_not_called()
