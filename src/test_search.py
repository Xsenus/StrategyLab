import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import search
from search import FIXED, classify, decisions, folds, grid, maxima
from vision import DataError, DAY, START, VALIDATION_END, STOP, months, endpoint, sha


class SearchTests(unittest.TestCase):
    def test_preregistered_family(self):
        choices = grid(FIXED)
        self.assertEqual(len(choices), 36)
        self.assertEqual(len({x[:3] for x in choices}), 36)
        self.assertEqual(sum(v[-1] for v in choices), 12)
        self.assertIn(("BTC/USDT", "sma", 38, False), choices)
        with self.assertRaises(DataError):
            grid(dict(FIXED, min=19))
        with patch.object(search, "PLAN_SHA", "bad"), self.assertRaises(DataError):
            grid(FIXED)

    def test_custom_grid_bounds(self):
        cfg = dict(FIXED, mode="explore")
        self.assertEqual(len(grid(cfg)), 44)
        self.assertEqual(len(grid(dict(cfg, symbol="ETH", family="sma"))), 11)
        for override in (
            dict(symbol="SQL"),
            dict(min=0),
            dict(step=0),
            dict(max=121),
            dict(step=True),
            dict(step=1),
            dict(mode="live"),
            dict(extra=1),
        ):
            with self.subTest(override=override), self.assertRaises(DataError):
                grid(dict(cfg, **override))

    def test_sequential_dates_and_holdout_barrier(self):
        windows = folds()
        self.assertEqual(len(windows), 6)
        self.assertEqual(windows[0][1], STOP)
        self.assertEqual(windows[-1][-1], VALIDATION_END)
        for i, (start, first, end) in enumerate(windows):
            self.assertEqual(start.replace(year=start.year + 2), first)
            if i:
                self.assertEqual(windows[i - 1][-1], first)
        self.assertEqual(len(list(months(True))), 65)
        for validation in (True, False):
            with self.assertRaises(DataError):
                endpoint("BTC/USDT", VALIDATION_END, validation)

    def test_prefix_and_detection(self):
        prices = [100 + (i % 19) for i in range((VALIDATION_END - START).days)]
        k = (folds()[3][1] - START).days
        for family in ("sma", "momentum"):
            a = decisions(prices, family, 50, True)
            b = decisions(prices[:k] + [1000] * (len(prices) - k), family, 50, True)
            self.assertEqual(a[:k], b[:k])
        with patch.object(
            search, "signals", side_effect=lambda p, *_: [len(p)] * len(p)
        ):
            with self.assertRaisesRegex(DataError, "LOOKAHEAD"):
                decisions(prices, "sma", 20, True)
        with self.assertRaisesRegex(DataError, "INSUFFICIENT"):
            decisions(prices[:k], "sma", 20, True)

    def test_common_block_replay(self):
        rng = np.random.default_rng(88)
        data = rng.normal(size=(39, 5))
        a = maxima(data, 7, 79, 100)
        np.testing.assert_allclose(a, maxima(data[:, ::-1], 7, 79, 100), atol=1e-13)
        direct = []
        for starts in np.random.default_rng(107).integers(39, size=(79, 6)):
            ids = [(start + i) % 39 for start in starts for i in range(7)][:39]
            direct.append((data[ids].mean(axis=0) - data.mean(axis=0)).max())
        np.testing.assert_allclose(a, direct, atol=1e-13)
        np.testing.assert_array_equal(
            maxima(np.zeros((40, 3)), 14, 20, 1), np.zeros(20)
        )
        with self.assertRaises(DataError):
            maxima(np.full((40, 3), np.nan), 14, 20, 1)

    def test_classification(self):
        cfg = dict(
            core=True,
            cycles=30,
            edge=0.01,
            wins=4,
            stress=1,
            dd=4,
            holdDD=4,
            p={"14": 0.05},
        )
        self.assertEqual(classify(cfg)[0], "REVIEW")
        for k in [
            dict(edge=0),
            dict(wins=3),
            dict(stress=-1),
            dict(dd=5),
            dict(p={"14": 0.051}),
        ]:
            self.assertEqual(classify(dict(cfg, **k))[0], "REJECTED")
        self.assertEqual(classify(dict(cfg, cycles=29))[0], "INSUFFICIENT")
        self.assertEqual(classify(dict(cfg, core=False))[0], "NEIGHBOR")

    def test_replay_hashes_and_no_duplicate_report(self):
        cfg = dict(FIXED, mode="explore", symbol="BTC", family="sma", max=30)
        data = {
            "BTC/USDT": [
                dict(
                    day_utc=str(START + i * DAY),
                    close=str(100 + i % 9),
                    tradable="true",
                )
                for i in range((STOP - START).days)
            ]
        }
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(search, "read_dataset", return_value=data),
        ):
            root = Path(work)
            report = search.search(root, cfg, "a" * 64)
            self.assertEqual(search.search(root, cfg, "a" * 64), report)
            base = root / "search" / report
            content = (base / "summary.json").read_bytes()
            self.assertEqual(report, sha(content))
            rows = json.loads(content)["rows"]
            self.assertEqual(len(rows), 2)
            for r in rows:
                detail = (base / (r["id"] + ".json")).read_bytes()
                self.assertEqual(sha(detail), r["hash"])
                self.assertEqual(len(json.loads(detail)["curve"]), 731)
            (base / "summary.json").write_bytes(b"changed")
            with self.assertRaisesRegex(DataError, "RELEASE_CONFLICT"):
                search.search(root, cfg, "a" * 64)


if __name__ == "__main__":
    unittest.main()
