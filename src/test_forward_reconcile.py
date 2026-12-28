"""Offline Forward journal reconciliation on synthetic hourly candles."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import forward
import forward_reconcile as audit
from search_checkpoint import compact
from vision import sha


class Journal(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.folder = self.root / "forward"
        rows = {}
        for rank, asset in enumerate(forward.feed.ASSETS):
            gene = dict(side=-1 if asset == "ETH" else 1, hold=8, trail=0.0,
                        take=3.0, stop=2.0)
            rows[asset] = dict(winner=gene, train=dict(score=-rank),
                               key=sha(compact([asset, gene])), seed=rank)
        self.plan, self.key = forward.write(
            self.folder / "plan",
            dict(schema="forward-plan-v1", rows=rows, versions={},
                 config=forward.rules.CONFIG),
        )
        self.old = self.pin = None

    def publish(self, day, events=(), *, approved=("BTC", "ETH"), edit=None):
        """Use the real writer, settlement and exit code, supplying prices and signals."""
        until = date.fromisoformat(day) - forward.DAY
        start = date.fromisoformat(self.old["paper"]["until"]) if self.old else until

        def verdict(plan, begin, end, number, data):
            rows = deepcopy(plan["rows"])
            for a, row in rows.items():
                row["blocked"] = [] if a in approved else ["confidence"]
            return dict(first=str(begin), until=str(end), number=number,
                        approved=list(approved), rows=rows)

        def load(asset):
            size = 24 * (until - start).days
            bars = {key: np.full(size, 100.0) for key in ("open", "high", "low", "close")}
            bars.update(time=forward.rules.seconds(start) + np.arange(size) * 3600,
                        volume=np.ones(size), mask=np.zeros(size // 12, dtype=bool))
            for when, hour, symbol, price, delay in events:
                if asset != symbol:
                    continue
                i = (date.fromisoformat(when) - start).days * 24 + hour
                bars["mask"][i // 12] = True
                bars["volume"][i+7:i+7+delay] = 0
                for col in ("open", "high", "low", "close"):
                    bars[col][i+7+delay] = price
            return bars

        def signals(bars, *_):
            n = len(bars["mask"])
            return dict(mask=bars["mask"], indices=np.arange(n) * 12, atr=np.full(n, 10.0))

        with (
            patch.object(forward, "Market") as market,
            patch.object(forward.rules, "review", side_effect=verdict),
            patch.object(forward.rules.evolution, "evaluate", side_effect=signals),
        ):
            market.return_value.side_effect = load
            market.return_value.pins = {}
            market.return_value.observed = {}
            result = forward.build(self.root, day, self.plan, self.key, self.old, self.pin)
        if edit:
            edit(result)
        self.old, self.pin = forward.write(self.folder / "reports" / day, result)
        return self.pin

    def reconcile(self):
        with (
            patch.object(forward, "settle", side_effect=AssertionError),
            patch.object(forward, "build", side_effect=AssertionError),
            patch.object(forward, "Market", side_effect=AssertionError),
            patch.object(forward.rules, "versions", side_effect=AssertionError),
        ):
            return audit.reconcile(self.root, self.old["day"], self.pin)

    def test_catchup_costs_on_both_sides_and_delayed_exit(self):
        first = self.publish("2027-01-01")
        self.publish("2027-01-04", [
            ("2027-01-01", 0, "BTC", 110, 0),  # before activation
            ("2027-01-02", 0, "BTC", 104, 2),
            ("2027-01-02", 0, "ETH", 96, 0),
        ])
        answer = self.reconcile()
        self.assertEqual(answer["status"], "FORWARD_RECONCILED")
        self.assertEqual(answer["reports"], 2)
        self.assertEqual(answer["gaps"], [
            dict(first="2027-01-02", last="2027-01-03", days=2)
        ])
        self.assertEqual([r["lateDays"] for r in answer["days"]], [2, 1, 0])
        last = answer["days"][-1]
        self.assertEqual(last["extraHours"], 2)
        self.assertAlmostEqual(last["fees"], 2.0)
        self.assertAlmostEqual(last["slippage"], 1.0)
        self.assertAlmostEqual(last["reserve"], 0.45)
        self.assertAlmostEqual(last["delta"], 0.0)
        self.assertEqual(answer["fills"], 2)
        self.assertAlmostEqual(answer["costs"], 3.45)
        self.assertAlmostEqual(answer["equity"], 10036.55)
        prefix = audit.reconcile(self.root, "2027-01-01", first)
        self.assertEqual(prefix["days"], [])
        self.assertEqual(prefix["equity"], 10000)

    def test_old_mandate_expires_during_gap_and_new_rule_is_not_backdated(self):
        self.publish("2026-12-28")
        self.publish("2027-02-06", [
            ("2027-02-02", 12, "BTC", 101, 0),
            ("2027-02-03", 0, "BTC", 101, 0),
        ], approved=("ETH",))
        self.publish("2027-02-09", [
            ("2027-02-06", 0, "ETH", 92, 0),
            ("2027-02-07", 0, "ETH", 95, 0),
        ])
        self.publish("2027-04-02", approved=())
        answer = self.reconcile()
        self.assertEqual(answer["issues"], [])
        days = {r["day"]: r for r in answer["days"]}
        self.assertEqual(answer["fills"], 2)
        self.assertEqual(days["2027-02-02"]["fills"], 1)
        self.assertEqual(days["2027-02-03"]["assets"], [])
        self.assertEqual(days["2027-02-06"]["assets"], [])
        self.assertEqual(days["2027-02-07"]["assets"], ["ETH"])
        self.assertEqual(days["2027-02-07"]["fills"], 1)
        self.assertEqual(days["2027-03-03"]["assets"], [])

    def test_drawdown_and_stop_persist_including_across_renewal(self):
        self.publish("2027-01-01")
        self.publish("2027-01-04", [
            ("2027-01-02", 0, "ETH", 600, 0),  # clipped at a full sleeve
            ("2027-01-02", 12, "BTC", 110, 0),
        ])
        before = self.reconcile()
        self.assertEqual(before["issues"], [])
        self.assertEqual(before["equity"], 8000)
        self.assertEqual(before["fills"], 1)
        self.assertAlmostEqual(before["maxDrawdownPct"], 20)
        self.assertTrue(before["halted"])
        self.publish("2027-02-02")
        self.assertEqual(self.reconcile()["issues"], [])
        self.assertEqual(self.old["paper"]["schedule"][-1]["assets"], [])

    def test_cost_and_state_corruption_with_fresh_hash_does_not_seed_shadow(self):
        def edit(report):
            paper = report["paper"]
            item = paper["fills"][0]
            for key in ("costs", "net", "capital", "pnl"):
                item[key] += 0.01
            item.update(rule="wrong", reason="trail")
            paper["equity"] += 50
            paper["peak"] += 50
            paper["count"] = True
            paper["daily"][-1]["equity"] += 50

        self.publish("2027-01-01")
        self.publish("2027-01-04", [("2027-01-02", 12, "BTC", 104, 0)], edit=edit)
        self.publish("2027-01-05")
        result = self.reconcile()
        self.assertEqual(result["status"], "FORWARD_MISMATCH")
        self.assertAlmostEqual(result["days"][-1]["delta"], 50)
        self.assertAlmostEqual(result["days"][-2]["delta"], 50)
        self.assertEqual({i["field"] for i in result["issues"]}, {
            "costs", "net", "capital", "pnl", "rule", "exitTiming",
            "equity", "peak", "count", "daily.equity",
        })

    def test_duplicate_fill_unassigned_asset_wrong_slot_and_missing_day(self):
        def edit(report):
            paper = report["paper"]
            fill = paper["fills"][0]
            paper["fills"] += [
                deepcopy(fill), dict(fill, asset="DOGE"),
                dict(fill, time=fill["time"] + 3600),
            ]
            del paper["daily"][1]
            paper["schedule"][0]["assets"] = ["BTC", "ETH", "DOGE"]

        self.publish("2027-01-01")
        self.publish("2027-01-04", [("2027-01-02", 0, "ETH", 90, 0)], edit=edit)
        result = self.reconcile()
        self.assertEqual(result["fills"], 1)
        self.assertIsNone(result["days"][1]["delta"])
        self.assertEqual({i["field"] for i in result["issues"]}, {
            "duplicateFill", "mandate", "time", "missingDay", "schedule",
        })

    def test_halted_fill_and_changed_review(self):
        self.publish("2027-01-01")
        self.publish("2027-01-04", [("2027-01-02", 0, "ETH", 550, 0)])
        fill = self.old["paper"]["fills"][0]

        def edit(report):
            report["paper"]["fills"].append(dict(fill, time=fill["time"] + 86400))
            report["paper"]["halted"] = False
            report["review"]["effective"] = "2027-01-01"

        self.publish("2027-01-05", edit=edit)
        result = self.reconcile()
        self.assertEqual({i["field"] for i in result["issues"]},
                         {"haltedFill", "halted", "review.changed"})

    def test_reject_broken_chain_pin_and_mutated_bytes(self):
        first = self.publish("2027-01-01")
        with self.assertRaisesRegex(ValueError, "FORWARD_PIN"):
            audit.reconcile(self.root, "2027-01-01", "a" * 64)
        with self.assertRaisesRegex(ValueError, "FORWARD_MISSING"):
            audit.reconcile(self.root, "2027-01-02")
        self.publish("2027-01-03", edit=lambda r: r.update(previous=None))
        with self.assertRaisesRegex(ValueError, "FORWARD_CHAIN"):
            self.reconcile()
        (self.folder / "reports/2027-01-01/report.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "FORWARD_HASH"):
            audit.reconcile(self.root, "2027-01-01", first)

    def test_cli_output_escaped_exclusive_and_nonzero_on_divergence(self):
        self.publish("2027-01-01")
        path = self.root / "summary.html"
        args = ["--root", str(self.root), "--html", str(path)]
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(audit.main(["2027-01-01", *args]), 0)
        self.assertFalse(json.loads(output.getvalue())["pinned"])
        self.assertIn("Первый выпуск", path.read_text(encoding="utf-8"))
        previous = path.read_bytes()
        with redirect_stderr(StringIO()):
            self.assertEqual(audit.main(["2027-01-01", *args]), 3)
        self.assertEqual(previous, path.read_bytes())

        def edit(report):
            report["paper"]["daily"].append(dict(day="<script>", equity=1))

        pin = self.publish("2027-01-02", edit=edit)
        args[-1] = str(self.root / "bad.html")
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(audit.main(["2027-01-02", *args, "--sha256", pin]), 1)
        self.assertTrue(json.loads(output.getvalue())["pinned"])
        html = Path(args[-1]).read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("Расхождения в журнале", html)

    def test_changed_approval_rule_and_effective_day(self):
        def edit(report):
            review = report["review"]
            review["rows"]["BTC"]["key"] = "0" * 64
            review["approved"].reverse()
            review["effective"] = report["day"]
        self.publish("2027-01-01", edit=edit)
        self.assertEqual({i["field"] for i in self.reconcile()["issues"]}, {
            "review.rule", "review.effective", "review.approved", "schedule",
        })

    def test_invalid_inputs_identify_release_and_fail_before_export(self):
        self.publish("2027-01-01")
        self.publish("2027-01-02", edit=lambda r: r["paper"].update(fills={}))
        path = self.root / "never.html"
        with redirect_stderr(StringIO()) as output:
            status = audit.main(["2027-01-02", "--root", str(self.root), "--html", str(path)])
        self.assertEqual(status, 3)
        self.assertIn("FORWARD_LEDGER@2027-01-02", output.getvalue())
        self.assertNotIn(str(self.root), output.getvalue())
        self.assertFalse(path.exists())

    def test_closed_month_and_expiry_include_leap_day(self):
        self.publish("2028-02-02")
        self.publish("2028-03-02", [("2028-02-29", 0, "BTC", 104, 0)])
        self.publish("2028-03-03", [("2028-03-01", 0, "ETH", 96, 0)])
        result = self.reconcile()
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["fills"], 2)
        self.assertEqual(result["days"][-2]["day"], "2028-02-29")
        self.assertEqual(self.old["review"]["expires"], "2028-04-03")
