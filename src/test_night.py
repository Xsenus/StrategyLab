"""End-to-end research tests on artificial candles, without a DB or network."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indicators import COMBOS
from research import NIGHT, TRAIN_END, select_candidates
from search import FIXED, grid, search
from vision import DAY, START, STOP, SYMBOLS, DataError, encode, sha


def candles(shock=False):
    result = {}
    for step, symbol in enumerate(SYMBOLS, 1):
        bars = []
        for i in range((STOP - START).days):
            close = 100 + (step * i) % 29 + int(shock and i >= TRAIN_END) * 75
            bars.append(
                dict(
                    day_utc=str(START + i * DAY),
                    close=str(close),
                    high=str(close + 1),
                    low=str(close - 1),
                    tradable="true",
                )
            )
        result[symbol] = bars
    return result


class NightTests(unittest.TestCase):
    def test_allowed_catalog(self):
        spec = dict(FIXED, mode="explore", family="combined", step=50)
        self.assertEqual(len(grid(spec)), 126)
        self.assertEqual({v[1] for v in grid(spec)}, set(COMBOS))
        self.assertEqual(len(grid(dict(spec, family="single"))), 42)
        self.assertEqual(len(grid(dict(spec, family="rsi-and-macd"))), 6)
        for family in ("macd-and-rsi", "rsi-and-rsi", "macd;run", "unknown"):
            with self.assertRaises(DataError):
                grid(dict(spec, family=family))
        with self.assertRaisesRegex(DataError, "BUDGET"):
            grid(dict(spec, step=1))
        with self.assertRaises(DataError):
            grid(dict(NIGHT, day="2026-12-22"))

    def test_proposal_boundary_and_fallback(self):
        pool = [dict(id=f"choice{i}") for i in range(6)]
        picks = [
            dict(
                id=c["id"],
                arm="baseline" if i < 3 else "researcher",
                prediction=None if i < 3 else 0.0,
                rationale="test",
            )
            for i, c in enumerate(pool)
        ]
        for extra in [{"code": "run"}, {"id": "../x"}, {"id": "choice1"}]:
            with (
                patch(
                    "agents_lab.propose",
                    return_value=[dict(picks[0], **extra), *picks[1:]],
                ),
                self.assertRaisesRegex(DataError, "INVALID_PROPOSAL"),
            ):
                select_candidates(pool, [], 1)
        with patch.dict("sys.modules", {"agents_lab": None}):
            controls, online = select_candidates(pool, [], 1)
        self.assertFalse(online)
        self.assertEqual([c["arm"] for c in controls], ["baseline"] * 3)

    def simulate(self, day, seen=(), shock=False):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("search.read_dataset", return_value=candles(shock)) as read,
        ):
            root = Path(folder)
            version = sha(b"synthetic-night")
            digest = search(root, dict(NIGHT, day=day), version, previous=seen)
            read.assert_called_once_with(root, version, validation=False)
            dest = root / "search" / digest
            raw = (dest / "summary.json").read_bytes()
            self.assertEqual(sha(raw), digest)
            report = json.loads(raw)
            for row in report["rows"]:
                body = (dest / (row["id"] + ".json")).read_bytes()
                self.assertEqual(row["hash"], sha(body))
                self.assertEqual(len(json.loads(body)["curve"]), 366)
            return report

    def test_three_dates_and_replay(self):
        seen = set()
        for day in ("2026-12-22", "2026-12-23", "2026-12-24"):
            report = self.simulate(day, seen)
            study = report["research"]
            catalog = study["catalog"]
            self.assertEqual(catalog["dataset"], report["dataset"])
            self.assertEqual(report["first"], "2020-01-01")
            self.assertEqual(report["last"], "2020-12-31")
            self.assertEqual(len(study["training"]), 56)
            self.assertEqual(study["previous"], sorted(seen))
            self.assertEqual(study["paidCalls"], 0)
            self.assertEqual(study["arms"]["researcher"]["count"], 3)
            self.assertEqual(study["arms"]["baseline"]["count"], 3)
            ids = {r["id"] for r in report["rows"]}
            self.assertEqual(len(ids), 6)
            self.assertTrue(ids.isdisjoint(seen))
            self.assertTrue(ids.isdisjoint(r["id"] for r in study["training"]))
            for r in report["rows"]:
                passport = r["proposal"]["passport"]
                self.assertEqual(passport["proposedOn"], day)
                self.assertEqual(passport["catalogSha256"], sha(encode(catalog)))
                self.assertEqual(passport["components"], sorted(r["family"].split("-and-")))
                self.assertEqual(passport["period"], r["period"])
                self.assertEqual(passport["symbol"], r["symbol"])
                self.assertEqual(r["status"], r["critic"]["verdict"])
                self.assertFalse(r["critic"]["leakage"]["independentPeriod"])
                self.assertEqual(r["critic"]["leakage"]["signalCheck"], "prefix-replay")
                self.assertIn(r["status"], {"REJECT", "INVESTIGATE", "INSUFFICIENT"})
            if not seen:
                self.assertEqual(report, self.simulate(day))
                changed = self.simulate(day, shock=True)
                self.assertEqual(study["training"], changed["research"]["training"])

                def forecasts(data):
                    return {r["id"]: r["proposal"] for r in data["rows"]}

                self.assertEqual(forecasts(report), forecasts(changed))
                self.assertNotEqual(report["rows"], changed["rows"])
            seen.update(ids)
        self.assertEqual(len(seen), 18)
