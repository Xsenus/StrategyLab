"""Paper forward ticks, restart, idempotence and rate limits, without a network."""

from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import fleet_paper as paper
import fleet_quotes as quotes
import fleet_rules as rules


ASSETS = ["BTC", "ETH"]
BASE = 1798444200000
STEP = 300000
STUDY = "d" * 64


def pack(last, n):
    rows = {}
    for a in ASSETS:
        data = []
        for i in range(last - n + 1, last + 1):
            price = str(10000 + (i % 100 - 50) * (1 if a == "BTC" else -1))
            data.append(
                dict(
                    close=price, tradable="true", time_utc=paper.stamp(BASE + i * STEP)
                )
            )
        rows[a] = data
    return dict(
        closedMs=BASE + last * STEP, serverMs=BASE + (last + 1) * STEP + 100, bars=rows
    )


def report():
    rng = random.Random(34)
    weights = dict(weightsBps=dict.fromkeys(ASSETS, 3000))
    return dict(
        plan=dict(assets=ASSETS, frame="5m"),
        model=dict(
            winners={
                a: dict(eligible=True, gene=list(rules.spawn(rng, "trend")))
                for a in ASSETS
            },
            leaders={
                a: dict(eligible=False, gene=list(rules.spawn(rng, "short")))
                for a in ASSETS
            },
            allocation=weights,
            observation=weights,
        ),
    )


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "fleet" / "paper" / STUDY

    def new(self):
        return paper.Paper(self.folder, STUDY, report())

    def test_first_live_fill_is_after_warmup_and_durable(self):
        engine = self.new()
        self.assertTrue(engine.commit(pack(0, 240)))
        self.assertEqual(engine.accounts["equal"]["fills"], 0)
        self.assertFalse(engine.commit(pack(0, 0)))
        self.assertTrue(engine.commit(pack(1, 1)))
        self.assertEqual(engine.accounts["equal"]["fills"], 2)
        self.assertEqual(engine.recent[0]["closeMs"], BASE + 2 * STEP)
        self.assertGreater(engine.accounts["equal"]["feePaid"], 0)
        self.assertGreater(engine.accounts["equal"]["slipPaid"], 0)
        self.assertTrue(engine.commit(pack(4, 3)))
        restored = self.new()
        restored.restore(paper.pointer(self.folder))
        self.assertEqual(restored.view(), engine.view())
        self.assertFalse(restored.commit(pack(4, 0)))
        self.assertEqual(restored.accounts["equal"]["fills"], 2)
        restored.commit(pack(7, 3))
        engine.commit(pack(7, 3))
        self.assertEqual(restored.head, engine.head)

    def test_backfill_equals_individual_ticks(self):
        engine = self.new()
        engine.commit(pack(0, 240))
        engine.commit(pack(4, 4))
        self.assertTrue(engine.recent[0]["catchup"])
        other = self.new()
        other.commit(pack(0, 240))
        for n in range(1, 5):
            other.commit(pack(n, 1))
        self.assertEqual(other.accounts, engine.accounts)
        self.assertEqual(other.pending, engine.pending)
        self.assertEqual(other.path, engine.path)

    def test_grid_rejected_and_history_rechecked(self):
        engine = self.new()
        engine.commit(pack(0, 240))
        start = engine.head
        with self.assertRaisesRegex(ValueError, "PAPER_GAP"):
            engine.commit(pack(3, 1))
        bad = pack(1, 1)
        bad["bars"]["ETH"][0]["time_utc"] = "2000-01-01T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "PAPER_GRID"):
            engine.commit(bad)
        self.assertEqual(paper.pointer(self.folder), start)
        engine.commit(pack(1, 1))
        (self.folder / "events" / start / "event.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "PAPER_DIGEST"):
            self.new().restore(engine.head)

    def test_ticker_validation_and_no_trade_from_ticks(self):
        tick = [
            dict(symbol="BTCUSDT", price="115"),
            dict(symbol="ETHUSDT", price="100"),
        ]
        with patch.object(quotes, "_get", return_value=tick):
            self.assertEqual(quotes.ticker(ASSETS), dict(BTC=115.0, ETH=100.0))
        with (
            patch.object(quotes, "_get", return_value=[tick[0], tick[0]]),
            self.assertRaisesRegex(quotes.QuoteError, "TICKER"),
        ):
            quotes.ticker(ASSETS)
        with (
            patch.object(paper.fleet, "read", return_value=report()),
            patch.object(
                quotes, "poll", side_effect=[pack(0, 240), pack(1, 1), pack(1, 0)]
            ),
            patch.object(
                quotes,
                "ticker",
                side_effect=[dict(BTC=x, ETH=x) for x in (10000, 11000, 9000)],
            ),
        ):
            paper.run(self.root, STUDY)
            a = paper.run(self.root, STUDY)
            b = paper.run(self.root, STUDY)
            self.assertEqual(a["session"], b["session"])
            self.assertGreater(a["marks"]["equal"], b["marks"]["equal"])

    def test_catchup_beyond_limit_sets_terminal_status_without_partial_fills(self):
        with (
            patch.object(paper.fleet, "read", return_value=report()),
            patch.object(paper, "MAX_STEPS", 2),
            patch.object(quotes, "poll", side_effect=[pack(0, 240), pack(3, 3)]),
            patch.object(quotes, "ticker", return_value=dict.fromkeys(ASSETS, 10000)),
        ):
            initial = paper.run(self.root, STUDY)
            final = paper.run(self.root, STUDY, watch=True)
            self.assertEqual(final["error"], "PAPER_LIMIT")
            self.assertEqual(initial["session"], final["session"])
            self.assertEqual(paper.pointer(self.folder), initial["session"]["head"])

    def test_rate_pause_outlives_worker(self):
        with (
            patch.object(paper.fleet, "read", return_value=report()),
            patch.object(
                quotes,
                "poll",
                side_effect=quotes.QuoteError(
                    "FLEET_RATE_LIMIT", status=429, retry_after=90
                ),
            ) as poll,
            patch.object(quotes, "ticker") as ticker,
        ):
            a = paper.run(self.root, STUDY)
            b = paper.run(self.root, STUDY)
            self.assertEqual(a["error"], b["error"])
            self.assertGreaterEqual(b["retryAt"], paper.now_ms() + 80000)
            poll.assert_called_once()
            ticker.assert_not_called()
