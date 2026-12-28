"""Offline budget, walk-forward and publication integration tests."""

from datetime import datetime, timedelta
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import fleet
import fleet_budget as budget
from fleet_rules import FAMILIES


def market():
    out = {}
    for k, a in enumerate(("BTC", "SOL")):
        t = datetime(2026, 6, 1)
        bars = []
        rng = random.Random(23 + k)
        price = 150000
        while t < datetime(2026, 12, 1):
            price += (-100 if len(bars) % 100 < 50 else 104) + rng.randrange(-125, 125)
            bars.append(
                dict(
                    time_utc=t.isoformat() + "Z",
                    close=str(price),
                    open=str(price),
                    high=str(price + 1),
                    low=str(price - 1),
                    tradable="true",
                    volume="1",
                )
            )
            t += timedelta(hours=4)
        out[a] = bars
    return out


def plan():
    return fleet.plan(["SOL", "BTC"], "4h", 7, 12, dict(BTC="a" * 64, SOL="b" * 64))


class FleetTest(unittest.TestCase):
    def test_budget_learns_from_evidence_and_never_exceeds_cap(self):
        def search(favoured):
            def score(a, gene):
                good = (a, gene[0]) == favoured
                return dict(
                    netPct=9 if good else -9,
                    stressPct=7 if good else -15,
                    ddPct=3,
                    fills=16,
                    cycles=8,
                )

            return budget.search(["BTC", "SOL"], score, 43, 24)

        for pair in [("BTC", "short"), ("SOL", "rebound")]:
            result = search(pair)
            self.assertEqual(result, search(pair))
            self.assertEqual(result["adaptive"], 24)
            self.assertEqual(result["evaluated"], 48)
            self.assertEqual(
                len({(r["asset"], tuple(r["gene"])) for r in result["trials"]}), 48
            )
            self.assertEqual(result["winners"][pair[0]]["gene"][0], pair[1])
            counts = result["counts"]
            self.assertGreater(counts[pair[0]][pair[1]], 8)
            for a in counts:
                self.assertEqual(tuple(counts[a]), FAMILIES)
                self.assertGreaterEqual(min(counts[a].values()), 4)
            for row in result["trials"]:
                for parent in row["parents"]:
                    self.assertLess(parent, row["id"])
                    self.assertEqual(
                        result["trials"][parent - 1]["asset"], row["asset"]
                    )

    def test_observation_uses_top_score_even_when_profit_filter_rejects_it(self):
        def metric(asset, gene):
            short = gene[0] == "short"
            return dict(
                netPct=10 if short else 2,
                stressPct=-1 if short else 1,
                ddPct=1,
                fills=12,
                cycles=6,
            )

        model = budget.search(["BTC", "SOL"], metric, 7, 12)
        self.assertFalse(model["leaders"]["BTC"]["eligible"])
        self.assertTrue(model["winners"]["BTC"]["eligible"])
        model["allocation"] = {"weightsBps": {"BTC": 3000, "SOL": 3000}}
        model["observation"] = {"weightsBps": {"BTC": 2000, "SOL": 2000}}

        def targets(gene, *, start):
            return [-5000 if gene[0] == "short" else 5000]

        with patch.object(fleet.rules.Features, "targets", side_effect=targets):
            portfolio, observed, _ = fleet.signals(market(), model, 0)
        self.assertEqual(portfolio["BTC"], [1500])
        self.assertEqual(observed["BTC"], [-1000])

    def test_input_rejected_before_sync(self):
        with patch.object(fleet.market, "sync") as net:
            for names in (["BTC"], ["BTC", "BTC"], ["ETH", "BAD"]):
                with self.assertRaises(ValueError):
                    fleet.run(None, names)
            for trials in (False, 11, 49):
                with self.assertRaises(ValueError):
                    fleet.run(None, trials=trials)
            with self.assertRaises(ValueError):
                fleet.run(None, frame="2h")
            net.assert_not_called()

    def test_monthly_selection_does_not_see_next_month(self):
        data = market()
        result = fleet.walk(data, plan())
        self.assertEqual(
            [f["month"] for f in result["folds"]], ["2026-09", "2026-10", "2026-11"]
        )
        self.assertEqual(result["model"]["trainEnd"], "2026-11")
        for fold in result["folds"]:
            for result_row in fold["results"].values():
                self.assertAlmostEqual(result_row["netPct"], result_row["dailyPct"][-1])
            self.assertEqual(fold["results"]["equal"]["fills"], 2)
        data["SOL"][-1].update(close="310000", high="310000")
        changed = fleet.walk(data, plan())
        self.assertEqual(result["folds"][:2], changed["folds"][:2])
        a, b = result["folds"][2], changed["folds"][2]
        self.assertEqual(a["model"], b["model"])
        self.assertNotEqual(
            a["results"]["equal"]["netPct"], b["results"]["equal"]["netPct"]
        )
        data["SOL"][600]["time_utc"] = data["SOL"][599]["time_utc"]
        with self.assertRaisesRegex(ValueError, "FLEET_GRID"):
            fleet.walk(data, plan())

    def test_replay_is_pinned_to_snapshots_and_code(self):
        data = market()
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(fleet.market, "sync", side_effect=["a" * 64, "b" * 64]) as net,
            patch.object(
                fleet.market,
                "load",
                side_effect=lambda root, symbol, *_: data[symbol.split("/")[0]],
            ),
        ):
            root = Path(d)
            digest, result = fleet.run(root, ["SOL", "BTC"], "4h", 7, 12)
            self.assertEqual(result, fleet.replay(root, digest))
            self.assertEqual(net.call_count, 2)
            self.assertEqual((root / "fleet/latest/BTC-SOL-4h").read_text(), digest)
            with (
                patch.object(fleet, "code_hash", return_value="1" * 64),
                self.assertRaisesRegex(ValueError, "FLEET_VERSION"),
            ):
                fleet.read(root, digest)
            (root / "fleet/studies" / digest / "report.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "FLEET_DIGEST"):
                fleet.replay(root, digest)
