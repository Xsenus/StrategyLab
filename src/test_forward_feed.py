"""Synthetic USD-M pages. Source access is replaced by an in-memory archive."""

from datetime import date, datetime, UTC
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np

import forward_feed as feed


def daily(day, count=24):
    first = int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()) * 1000
    return [
        f"{t},100,103,99,101,5,{t + 3599999},500,12,1,100,0"
        for t in range(first, first + count * 3600000, 3600000)
    ]


def csv(rows):
    return "\n".join([feed.HEADER, *rows])


def archives(period, rows):
    path = feed._path("BTC", period)
    name = path.rsplit("/", 1)[1]
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as z:
        z.writestr(name[:-4] + ".csv", csv(rows))
    raw = stream.getvalue()
    proof = f"{feed.sha(raw)}  {name}\n".encode()
    return {path: raw, path + ".CHECKSUM": proof}


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(feed, "_today", return_value=date(2026, 12, 4)))
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_scope_and_utc_boundary(self):
        self.assertEqual(len(set(feed.ASSETS)), 50)
        self.assertEqual(len(feed.ASSETS), 50)
        self.assertEqual(len(feed.MONTHS), 35)
        self.assertEqual((feed.CUTOFF - feed.FIRST).days * 24, 25560)
        self.assertIn("/monthly/", feed._path("1000PEPE", "2024-01"))
        self.assertIn("/daily/", feed._path("BTC", "2026-12-03"))
        for asset, period in (
            ("../BTC", "2024-01"),
            ("BTC", "2026-12"),
            ("BTC", "2026-12-04"),
            ("BTC", "2023-12-31"),
        ):
            with self.assertRaises(feed.DataError):
                feed._path(asset, period)
        for until in ("2026-12-05", "20261203", "2026-11-30", None):
            with self.assertRaises(feed.DataError):
                feed.sync(self.root, "BTC", until)
        for n in (True, 0, 9):
            with self.assertRaises(feed.DataError):
                feed.sync_all(self.root, "2026-12-04", n)

    def test_reject_incomplete_or_inconsistent_candles(self):
        period = "2026-12-01"
        rows = daily(period)
        for index, new in [
            (0, "1796083200001"),
            (3, "102"),
            (1, "nan"),
            (5, "0"),
            (6, "0"),
            (8, "-1"),
        ]:
            fields = rows[0].split(",")
            fields[index] = new
            with self.subTest(index=index), self.assertRaises(feed.DataError):
                feed._page(csv([",".join(fields), *rows[1:]]), period)
        for raw in (
            csv(rows[1:]),
            csv([rows[0], *rows]),
            csv(rows[::-1]),
            csv(rows)[1:],
        ):
            with self.assertRaises(feed.DataError):
                feed._page(raw, period)
        rows[0] = rows[0].replace(",5,", ",0,").replace(",12,", ",0,")
        self.assertEqual(feed._page(csv(rows), period)[0][4], 0)

    def test_repair_only_on_consistent_daily_overlap(self):
        month = daily("2024-02-01", 29 * 24)
        subset = month[:48] + month[49:]

        def read(period):
            rows = subset if len(period) == 7 else month[48:72]
            return feed._page(csv(rows), period)

        self.assertEqual(
            feed._month("2024-02", read), feed._page(csv(month), "2024-02")
        )
        subset[50] = subset[50].replace(",103,", ",105,")
        with self.assertRaisesRegex(feed.DataError, "FORWARD_CONFLICT"):
            feed._month("2024-02", read)

    def test_incomplete_day_does_not_poison_cache_on_retry(self):
        period = "2026-12-01"
        remote = archives(period, daily(period, 23))
        with patch.object(
            feed, "_get", side_effect=lambda _, p, limit: remote[p]
        ) as get:
            with self.assertRaisesRegex(feed.DataError, "FORWARD_GAP"):
                feed._archive(self.root, "BTC", period, object())
            self.assertFalse((self.root / "forward").exists())
            remote.update(archives(period, daily(period)))
            text, key = feed._archive(self.root, "BTC", period, object())
            self.assertEqual(len(feed._page(text, period)), 24)
            self.assertEqual(get.call_count, 4)
            self.assertEqual(feed._archive(self.root, "BTC", period, None), (text, key))

    def test_source_proof_and_name_checked_before_publication(self):
        remote = archives("2026-12-01", daily("2026-12-01"))
        path = feed._path("BTC", "2026-12-01")
        remote[path] += b"x"
        with patch.object(feed, "_get", side_effect=lambda _, p, limit: remote[p]):
            with self.assertRaisesRegex(feed.DataError, "FORWARD_DIGEST"):
                feed._archive(self.root, "BTC", "2026-12-01", object())
            remote[path + ".CHECKSUM"] = b"0" * 64 + b"  wrong-name.zip"
            with self.assertRaisesRegex(feed.DataError, "INTRADAY_PROOF"):
                feed._archive(self.root, "BTC", "2026-12-01", object())
        self.assertFalse((self.root / "forward").exists())

    def test_closed_cutoff_replay_preserves_prefix_and_checks_archives(self):
        self.enterContext(patch.object(feed, "FIRST", date(2026, 11, 1)))
        self.enterContext(patch.object(feed, "MONTHS", ("2026-11",)))
        remote = archives("2026-11", daily("2026-11-01", 30 * 24))
        get = self.enterContext(
            patch.object(feed, "_get", side_effect=lambda _, p, limit: remote[p])
        )
        pin = feed.sync(self.root, "BTC", "2026-12-01")
        base = feed.load(self.root, "BTC", pin)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(len(base["time"]), 720)
        self.assertEqual(base["time"].dtype, np.int64)
        remote.update(archives("2026-12-01", daily("2026-12-01")))
        second = feed.sync(self.root, "BTC", "2026-12-02")
        extended = feed.load(self.root, "BTC", second)
        self.assertEqual(get.call_count, 4)
        self.assertNotEqual(pin, second)
        self.assertEqual(len(extended["time"]), 744)
        self.assertTrue((np.diff(extended["time"]) == 3600).all())
        for k in base:
            np.testing.assert_array_equal(extended[k][:720], base[k])
        with self.assertRaisesRegex(feed.DataError, "FORWARD_MANIFEST"):
            feed.load(self.root, "ETH", second)
        folder = self.root / "forward" / "market"
        path = folder / "snapshots" / second / "manifest.json"
        meta = json.loads(path.read_bytes())
        self.assertEqual(
            [r["period"] for r in meta["sources"]], ["2026-11", "2026-12-01"]
        )
        path.write_bytes(b"{}")
        with self.assertRaisesRegex(feed.DataError, "FORWARD_MANIFEST"):
            feed.load(self.root, "BTC", second)
        cache = folder / "cache" / "BTC" / "2026-11"
        modified = daily("2026-11-01", 30 * 24)
        modified[3] = modified[3].replace(",103,", ",105,")
        for path, value in archives("2026-11", modified).items():
            (cache / path.rsplit("/", 1)[1]).write_bytes(value)
        with self.assertRaisesRegex(feed.DataError, "FORWARD_MANIFEST"):
            feed.load(self.root, "BTC", pin)
        next(cache.glob("*.zip")).write_bytes(b"bad")
        with self.assertRaises(feed.DataError):
            feed.load(self.root, "BTC", pin)
        self.assertEqual(get.call_count, 4)

    def test_resume_after_missing_daily_page(self):
        self.enterContext(patch.object(feed, "FIRST", date(2026, 11, 1)))
        self.enterContext(patch.object(feed, "MONTHS", ("2026-11",)))
        remote = archives("2026-11", daily("2026-11-01", 30 * 24))
        remote.update(archives("2026-12-01", daily("2026-12-01")))
        get = self.enterContext(
            patch.object(feed, "_get", side_effect=lambda _, p, limit: remote[p])
        )
        with self.assertRaises(KeyError):
            feed.sync(self.root, "BTC", "2026-12-03")
        self.assertFalse((self.root / "forward/market/snapshots").exists())
        get.reset_mock()
        remote.update(archives("2026-12-02", daily("2026-12-02")))
        key = feed.sync(self.root, "BTC", "2026-12-03")
        self.assertEqual(get.call_count, 2)
        rows = feed.load(self.root, "BTC", key)
        self.assertEqual(len(rows["time"]), 32 * 24)
        self.assertEqual(get.call_count, 2)
