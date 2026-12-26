"""Offline tests. None of these archives or prices come from the exchange."""

import calendar
import csv
import io
import json
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import dataset  # noqa: E402
import history  # noqa: E402
import vision  # noqa: E402
from vision import DataError, DAY, sha  # noqa: E402


def fake_zip(filename, adjust=0, transform=None):
    first = date.fromisoformat(filename[-11:-4] + "-01")
    records = []
    for day in range(calendar.monthrange(first.year, first.month)[1]):
        t = ((first + day * DAY) - date(1970, 1, 1)).days * 86_400_000
        p = 100 + day + adjust
        records.append(f"{t},{p},{p + 1},{p - 1},{p},9,{t + 86_399_999},10,1,0,0,0")
    if transform:
        records = transform(records)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        member = zipfile.ZipInfo(filename[:-4] + ".csv")
        z.writestr(member, "\n".join(records).encode())
    return buf.getvalue()


def response(path, adjust=0):
    filename = path.removesuffix(".CHECKSUM").rsplit("/", 1)[1]
    body = fake_zip(filename, adjust)
    if path.endswith(".CHECKSUM"):
        return f"{sha(body)}  {filename}\n".encode()
    return body


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.symbol = "BTC/USDT"
        self.month = date(2020, 2, 1)
        self.path = vision.endpoint(self.symbol, self.month)
        self.filename = self.path.rsplit("/", 1)[1]

    def test_network_boundary(self):
        self.assertEqual(len(list(vision.months())), 29)
        self.assertEqual(list(vision.months())[-1], date(2020, 12, 1))
        for pair, first in [
            (self.symbol, vision.STOP),
            ("BTC/USD", self.month),
            (self.symbol, date(2018, 7, 1)),
        ]:
            with self.subTest(pair=pair, first=first), self.assertRaises(DataError):
                vision.endpoint(pair, first)

    def test_first_month_trim_and_leap_day(self):
        rows, _ = vision.load_month(self.root, self.symbol, date(2018, 8, 1), response)
        self.assertEqual(rows[0][0], "2018-08-24")
        self.assertEqual(len(rows), 8)
        rows, _ = vision.load_month(self.root, self.symbol, self.month, response)
        self.assertEqual(rows[-1][0], "2020-02-29")

    def test_reject_corrupt_market_records(self):
        for code, fn in [
            ("MONTH_LENGTH", lambda r: r[:-1]),
            ("UTC_CALENDAR", lambda r: r[1:]),
            ("UTC_CALENDAR", lambda r: r[::-1]),
            ("UTC_CALENDAR", lambda r: [r[0]] + r),
            ("UTC_CALENDAR", lambda r: [r[0].replace("99999,", "99998,")] + r[1:]),
            ("NUMBER", lambda r: [r[0].replace(",9,", ",-9,")] + r[1:]),
            ("NUMBER", lambda r: [r[0].replace(",100,", ",nan,")] + r[1:]),
            ("OHLC_RANGE", lambda r: [r[0].replace(",101,", ",90,")] + r[1:]),
        ]:
            with self.subTest(code=code), self.assertRaisesRegex(DataError, code):
                vision.decode_page(
                    fake_zip(self.filename, transform=fn), self.filename, self.month
                )

    def test_quarantine_invalid_bytes_no_publication(self):
        def bad(path):
            return response(path) if path.endswith("CHECKSUM") else b"truncated"

        with self.assertRaisesRegex(DataError, "CHECKSUM_MISMATCH"):
            vision.load_month(self.root, self.symbol, self.month, bad)
        payload = next((self.root / "quarantine").glob("*/response.bin"))
        self.assertEqual(payload.read_bytes(), b"truncated")
        self.assertFalse((self.root / "cache").exists())
        self.assertFalse((self.root / "latest").exists())

    def test_invalid_checksum_name_and_zip_path(self):
        with self.assertRaisesRegex(DataError, "CHECKSUM_FORMAT"):
            vision.load_month(
                self.root, self.symbol, self.month, lambda _: b"a" * 64 + b" other.zip"
            )
        with self.assertRaisesRegex(DataError, "ZIP_MEMBER"):
            vision.decode_page(
                fake_zip("../" + self.filename), self.filename, self.month
            )

    def test_resume_and_recheck_only_checksum(self):
        get = MagicMock(side_effect=response)
        first = vision.load_month(self.root, self.symbol, self.month, get)
        self.assertEqual(get.call_count, 2)
        get.reset_mock()
        again = vision.load_month(self.root, self.symbol, self.month, get)
        get.assert_not_called()
        self.assertEqual(first, again)
        index = self.root / "cache" / (self.filename + ".json")
        meta = json.loads(index.read_bytes())
        meta["checked_utc"] = "2001-01-01"
        index.write_bytes(vision.encode(meta))
        self.assertEqual(
            first, vision.load_month(self.root, self.symbol, self.month, get)
        )
        get.assert_called_once_with(self.path + ".CHECKSUM")

    def test_http_retry_and_throttle_stop(self):
        with (
            patch("vision.http.client.HTTPSConnection") as conn,
            patch("vision.time.sleep"),
        ):
            http = conn.return_value
            http.request.side_effect = [TimeoutError(), None, None]
            res = http.getresponse.return_value.__enter__.return_value
            res.status, res.read.return_value = 200, b"ok"
            client = vision.Client()
            self.assertEqual(client.get(self.path), b"ok")
            self.assertEqual(http.request.call_count, 2)
            res.status = 429
            with self.assertRaisesRegex(DataError, "HTTP_429"):
                client.get(self.path)
            self.assertEqual(http.request.call_count, 3)

    def test_cached_import_cannot_undo_racing_refresh_in_either_order(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import search_storage

        with patch.object(vision.Client, "get", side_effect=response):
            original = dataset.sync(self.root)
        for first_refresh in (False, True):
            before = dataset.latest(self.root)
            cached, resume, contended = Event(), Event(), Event()
            order = []
            try_lock = search_storage.try_lock

            def observe_lock(lock):
                try:
                    try_lock(lock)
                except OSError:
                    contended.set()
                    raise

            def pause_first(root, refresh, validation):
                order.append(refresh)
                data = vision.download(root, refresh, validation)
                if refresh == first_refresh:
                    cached.set()
                    self.assertTrue(resume.wait(15))
                return data

            def revised(path):
                return response(path, (1 + int(first_refresh)) * int("BTCUSDT-1d-2020-12" in path))

            with (patch.object(vision.Client, "get", side_effect=revised),
                  patch.object(dataset, "download", side_effect=pause_first),
                  patch.object(search_storage, "try_lock", side_effect=observe_lock),
                  ThreadPoolExecutor(max_workers=2) as pool):
                first = pool.submit(dataset.sync, self.root, first_refresh)
                try:
                    self.assertTrue(cached.wait(15))
                    second = pool.submit(dataset.sync, self.root, not first_refresh)
                    self.assertTrue(contended.wait(5))
                    self.assertEqual(order, [first_refresh])
                finally:
                    resume.set()
                released, final = first.result(), second.result()
            self.assertEqual(order, [first_refresh, not first_refresh])
            self.assertEqual(released, final if first_refresh else before)
            self.assertNotIn(final, (original, before))
            self.assertEqual(dataset.latest(self.root), final)
            manifest = json.loads((self.root / "versions" / final / "manifest.json").read_bytes())
            self.assertEqual(manifest["parent"], before)
            self.assertEqual(dataset.sync(self.root), final)

    def test_sync_revision_failure_replay_and_tamper(self):
        with patch.object(vision.Client, "get", side_effect=response) as get:
            version = dataset.sync(self.root)
            self.assertEqual(get.call_count, 116)
            get.reset_mock()
            self.assertEqual(dataset.sync(self.root), version)
            get.assert_not_called()
        with patch.object(vision.Client, "get", side_effect=DataError("NETWORK")):
            with self.assertRaisesRegex(DataError, "NETWORK"):
                dataset.sync(self.root, refresh=True)
            self.assertEqual(dataset.latest(self.root), version)
        with patch.object(
            vision.Client,
            "get",
            side_effect=lambda p: response(p, int("BTCUSDT-1d-2020-12" in p)),
        ):
            updated = dataset.sync(self.root, refresh=True)
        self.assertNotEqual(version, updated)
        new = json.loads(
            (self.root / "versions" / updated / "manifest.json").read_bytes()
        )
        self.assertEqual(new["parent"], version)
        self.assertEqual(dataset.latest(self.root), updated)
        with patch.object(
            vision.Client, "get", side_effect=AssertionError("network in replay")
        ):
            run = history.backtest(self.root, version)
            self.assertEqual(run, history.backtest(self.root, version))
            self.assertEqual((run["scenarios"], run["scored_rows"]), (32, 32 * 731))
            folder = Path(run["report"]).parent
            with (folder / "trace.csv").open(encoding="utf8") as f:
                first = next(csv.DictReader(f))
            self.assertEqual(first["signal_day"], "2018-12-31")
            self.assertEqual(first["day_utc"], "2019-01-01")
            self.assertEqual(float(first["close"]), 100)
            with (folder / "results.csv").open(encoding="utf8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(
                len(
                    [
                        r
                        for r in rows
                        if r["rule"] == "cash" and float(r["net_pct"]) == 0
                    ]
                ),
                4,
            )
        bars = self.root / "snapshots" / new["series"][self.symbol]["id"] / "bars.csv"
        bars.write_bytes(bars.read_bytes() + b"tamper")
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            history.backtest(self.root, updated)
        self.assertEqual(
            dataset.read_dataset(self.root, version)[self.symbol][-1]["close"], "130"
        )

    def test_no_path_as_dataset_id(self):
        with self.assertRaisesRegex(DataError, "INVALID_ID"):
            dataset.read_dataset(self.root, "../other")

    def test_empty_trade_log_still_has_columns(self):
        self.assertEqual(
            history.csv_bytes([], columns=["day_utc", "action"]), b"day_utc,action\n"
        )

    def test_corrupt_cache_is_not_used(self):
        _, page = vision.load_month(self.root, self.symbol, self.month, response)
        raw = self.root / "archives" / page["sha256"] / self.filename
        raw.write_bytes(b"partial")
        with self.assertRaisesRegex(DataError, "CHECKSUM_MISMATCH"):
            vision.load_month(self.root, self.symbol, self.month, response)


if __name__ == "__main__":
    unittest.main()
