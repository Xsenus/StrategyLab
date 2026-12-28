"""End-to-end tests with strictly synthetic UTC market inputs."""

from contextlib import redirect_stderr
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import evolution as lab


def candles():
    start = date(2019, 1, 1)
    bars = []
    rng = random.Random(47)
    for i in range(731):
        close = 1000 + rng.randrange(80) + (i % 47)
        bars.append(
            dict(
                time_utc=f"{start + timedelta(days=i)}T00:00:00Z",
                open=str(close),
                close=str(close),
                high=str(close + 1),
                low=str(close - 2),
                volume=str(i % 31 + 1),
                tradable="false" if i % 63 == 0 else "true",
                missing_hours=int(i % 63 == 0),
            )
        )
    return bars


class EvolutionIntegration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bars = candles()

    def test_rolling_research_pins_inputs_and_replays_offline(self):
        with (
            patch.object(lab, "load", return_value=self.bars) as read,
            patch.object(lab, "sync", return_value="a" * 64) as network,
        ):
            digest, report = lab.run(self.root, "XRP/USDT", "1d", 7, 4, 2)
            self.assertEqual(len(report["folds"]), 4)
            for fold in report["folds"]:
                choice = fold["selection"]
                self.assertEqual(choice["evaluated"], 7)
                self.assertEqual(choice["randomEvaluated"], 7)
                for metrics in fold["result"].values():
                    self.assertLessEqual(metrics["stressPct"], metrics["netPct"] + 1e-9)
            folder = self.root / "evolution"
            pointer = folder / "latest" / "XRP-1d"
            self.assertEqual(pointer.read_text(), digest)
            pointer.unlink()
            with patch.object(lab, "publish", side_effect=AssertionError):
                self.assertEqual(report, lab.replay(self.root, digest))
            network.assert_called_once()
            read.assert_called_with(self.root, "XRP/USDT", "a" * 64, "1d")
            file = folder / "studies" / digest / "report.json"
            file.write_bytes(file.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "EVOLUTION_DIGEST"):
                lab.replay(self.root, digest)
            self.assertEqual(read.call_count, 2)
            self.assertFalse(pointer.exists())

    def test_fast_training_matches_ledger_including_gaps(self):
        prices, allowed = lab.inputs(self.bars)
        for family in (
            "reversion",
            "macd-and-atr",
            "breakout",
            "volume-and-obv",
            "ema",
        ):
            weights = lab.strategy(self.bars, family, 17)
            result = lab.audited(prices, allowed, weights, lab.WARMUP, lab.FEE)
            actual = lab.training_score(prices, allowed, weights)
            self.assertAlmostEqual(
                actual,
                lab.fitness(result["net_pct"], result["max_dd_pct"], result["cycles"]),
                places=7,
            )

    def test_changing_final_quarter_cannot_change_any_winner(self):
        config = lab.plan("XRP/USDT", "1d", "a" * 64, 11, 4, 2)

        def research():
            with patch.object(lab, "load", return_value=self.bars):
                return lab.evaluate(self.root, config)["folds"]

        before = research()
        self.bars[-1].update(close="700", low="690")
        after = research()
        self.assertEqual(before[:3], after[:3])
        self.assertEqual(before[3]["selection"], after[3]["selection"])
        self.assertNotEqual(before[3]["result"]["hold"], after[3]["result"]["hold"])

    def test_test_starts_flat_and_waits_for_first_tradable_close(self):
        test = self.bars[365:371]
        test[0]["tradable"] = "false"
        test[1].update(close="1500", high="1510")
        selected = dict(winner=["ema", 21], randomWinner=["momentum", 5])
        hold = lab.assess(self.bars[:365], test, selected)["hold"]
        self.assertEqual(hold["fills"], 1)
        self.assertAlmostEqual(
            hold["netPct"], 100 * (float(test[-1]["close"]) / 1500 / 1.001 - 1)
        )

    def test_unverified_request_never_starts_a_run(self):
        with (
            patch.object(lab, "sync", side_effect=AssertionError),
            redirect_stderr(StringIO()),
        ):
            for args in (
                ("BTC/USDT", "15m"),
                ("SOL/USDT", "1d"),
                ("ADA/USDT", "1h", True),
                ("BTC/USDT", "1h", 1, 80, 1),
            ):
                with self.assertRaises(ValueError):
                    lab.run(self.root, *args)
            self.assertEqual(lab.main(["--root", str(self.root), "verify", ""]), 3)
            with self.assertRaises(SystemExit):
                lab.main(["--root", str(self.root), "verify"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_calculation_does_not_replace_latest(self):
        folder = self.root / "evolution" / "latest"
        folder.mkdir(parents=True)
        (folder / "BTC-1h").write_bytes(b"b" * 64)
        with (
            patch.object(lab, "sync", return_value="a" * 64),
            patch.object(lab, "evaluate", side_effect=ValueError("missing")),
        ):
            with self.assertRaisesRegex(ValueError, "missing"):
                lab.run(self.root, "BTC/USDT", "1h")
        self.assertEqual((folder / "BTC-1h").read_bytes(), b"b" * 64)
        self.assertFalse((self.root / "evolution" / "studies").exists())
