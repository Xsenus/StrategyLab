"""Offline fixtures for perpetual archives, including the June mark gap."""

from datetime import UTC, datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import team_tape as tape

MONTH = "2026-06"
START = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp()) * 1000
COUNT = 30 * 288


def candle(i, *, mark=False, active=True):
    timestamp = START + i * tape.SPAN
    amount = 0 if mark or not active else 2
    trades = 300 if mark else int(active)
    return f"{timestamp},20,23,19,{22 if mark else 21},{amount},{timestamp + tape.SPAN - 1},0,{trades},0,0,0"


def rates():
    return [
        f"{START + i * tape.FUNDING + 7},8,{'-3.3E-7' if i % 2 else '0.0001'}"
        for i in range(90)
    ]


def pack(name, body):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(name[:-4] + ".csv", body)
    raw = stream.getvalue()
    return raw, (tape.sha(raw) + "  " + name + "\n").encode()


class PerpetualTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trade = [candle(i, active=i != 3) for i in range(COUNT)]
        cls.mark = [candle(i, mark=True) for i in range(COUNT)]
        cls.archives = {}
        for kind, period, header, rows in (
            ("klines", MONTH, tape.BARS_HEADER, cls.trade),
            (
                "markPriceKlines",
                MONTH,
                tape.BARS_HEADER,
                cls.mark[: 28 * 288] + cls.mark[29 * 288 :],
            ),
            (
                "markPriceKlines",
                tape.REPAIR_DAY,
                tape.BARS_HEADER,
                cls.mark[28 * 288 : 29 * 288],
            ),
            ("fundingRate", MONTH, tape.FUNDING_HEADER, rates()),
        ):
            name = tape._path("BTC", period, kind).split("/")[-1]
            cls.archives[kind, period] = pack(
                name, header + "\n" + "\n".join(rows) + "\n"
            )

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def offline(self):
        self.enterContext(patch.object(tape, "MONTHS", (MONTH,)))
        self.enterContext(patch.object(tape.http.client, "HTTPSConnection"))
        return self.enterContext(
            patch.object(
                tape,
                "_get",
                side_effect=lambda _, asset, period, kind, proof: self.archives[
                    kind, period
                ][int(proof)],
            )
        )

    def test_pin_repair_calendar_and_offline_replay(self):
        calls = self.offline()
        digest = tape.sync(self.root, "BTC")
        self.assertEqual(calls.call_count, 8)
        calls.side_effect = AssertionError("unexpected download")
        self.assertEqual(tape.sync(self.root, "BTC"), digest)
        folder = self.root / "team" / "market"
        snapshot = folder / "snapshots" / digest
        meta = json.loads((snapshot / "manifest.json").read_bytes())
        self.assertEqual(meta["inactive"], 1)
        self.assertEqual(len(meta["sources"]), 4)
        self.assertIn("/daily/markPriceKlines/", meta["sources"][-1]["url"])
        # The immutable package must be independent of cache corruption.
        next((folder / "cache").rglob("*.zip")).write_bytes(b"damaged cache")
        rows = tape.load(self.root, "BTC", digest)
        self.assertEqual(len(rows), COUNT)
        self.assertEqual(
            rows[0],
            dict(
                time_utc="2026-06-01T00:00:00Z",
                close=21.0,
                low=19.0,
                high=23.0,
                mark=22.0,
                funding=0.0001,
                tradable=True,
            ),
        )
        self.assertFalse(rows[3]["tradable"])
        self.assertEqual(rows[28 * 288]["time_utc"], "2026-06-29T00:00:00Z")
        self.assertEqual(rows[-1]["time_utc"], "2026-06-30T23:55:00Z")
        self.assertEqual(rows[95]["funding"], 0.0)
        self.assertEqual(rows[96]["funding"], -3.3e-7)
        self.assertEqual(sum(r["funding"] != 0 for r in rows), 90)
        with self.assertRaisesRegex(ValueError, "TAPE_MANIFEST"):
            tape.load(self.root, "ETH", digest)
        next(snapshot.glob("klines.*.zip")).write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "TAPE_CHECKSUM"):
            tape.load(self.root, "BTC", digest)

    def test_no_repair_if_monthly_file_complete(self):
        def unexpected():
            raise AssertionError("repair not needed")

        rows = list(tape._merge(MONTH, self.trade, self.mark, rates(), unexpected))
        self.assertEqual(len(rows), COUNT)

    def test_only_exact_missing_day_can_be_repaired(self):
        with self.assertRaisesRegex(ValueError, "TAPE_CALENDAR"):
            list(
                tape._merge(
                    MONTH,
                    self.trade,
                    self.mark[288:],
                    rates(),
                    lambda: self.mark[28 * 288 : 29 * 288],
                )
            )
        with self.assertRaisesRegex(ValueError, "TAPE_REPAIR"):
            list(tape._merge(MONTH, self.trade, self.mark[288:], rates(), lambda: []))
        with self.assertRaisesRegex(ValueError, "TAPE_MARK_COUNT"):
            list(tape._merge(MONTH, self.trade, self.mark[1:], rates(), lambda: []))
        with self.assertRaisesRegex(ValueError, "TAPE_TRADES_COUNT"):
            list(tape._merge(MONTH, self.trade[:-1], self.mark, rates(), lambda: []))

    def test_funding_must_match_calendar_and_be_finite(self):
        for bad in (
            rates()[1:],
            rates()[:-1] + [rates()[0]],
            [f"{START + tape.SPAN},8,0.01"] + rates()[1:],
            [f"{START},4,0.01"] + rates()[1:],
            [f"{START},8,nan"] + rates()[1:],
            [f"{START},8,2E+7"] + rates()[1:],
        ):
            with (
                self.subTest(event=bad[0]),
                self.assertRaisesRegex(ValueError, "TAPE_FUNDING"),
            ):
                tape._funding(bad, START, COUNT)

    def test_trade_and_mark_validation(self):
        for bad in (
            candle(1),
            candle(0).replace(",23,", ",10,"),
            candle(0).replace(",20,", ",NaN,"),
            candle(0).replace(str(START + tape.SPAN - 1), str(START + tape.SPAN)),
            candle(0, mark=True),
        ):
            with self.subTest(bar=bad), self.assertRaises(ValueError):
                tape._parse_bar(bad, START)

    def test_wrong_zip_or_proof_blocks_publication(self):
        calls = self.offline()
        calls.side_effect = lambda _, asset, period, kind, proof: (
            b"0" * 64 + b"  wrong.zip" if proof else b""
        )
        with self.assertRaises(ValueError):
            tape.sync(self.root, "BTC")
        self.assertFalse((self.root / "team" / "market" / "snapshots").exists())

    def test_period_symbol_and_network_scope(self):
        client = MagicMock()
        for bad in [
            ("SOL", MONTH, "klines"),
            ("BTC", "2025-12", "klines"),
            ("ETH", "2026-12", "fundingRate"),
            ("BTC", tape.REPAIR_DAY, "klines"),
            ("ETH", "2026-06-28", "markPriceKlines"),
        ]:
            with self.assertRaisesRegex(ValueError, "TAPE_SCOPE"):
                tape._get(client, *bad, False)
        client.request.assert_not_called()
        for status in (302, 403, 429):
            client.reset_mock()
            client.getresponse.return_value.__enter__.return_value.status = status
            with self.assertRaisesRegex(ValueError, f"HTTP_{status}"):
                tape._get(client, "BTC", MONTH, "klines", False)
            self.assertEqual(client.request.call_count, 1)
