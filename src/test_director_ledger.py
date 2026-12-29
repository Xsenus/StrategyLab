"""Synthetic fill histories and independent cash-flow checks. No external data."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dataset import publish
import director
import director_ledger as ledger
import director_paper as paper
from search_checkpoint import compact
from vision import sha

ASSETS = paper.ASSETS
START = date(2026, 12, 14)


def prices(**values):
    return {a: dict(close=str(values.get(a, 100)), tradable="true") for a in ASSETS}


def fill(action, qty, *, asset="BTC", mid=100):
    price = mid * (1.0005 if action == "BUY" else 0.9995)
    return dict(
        asset=asset,
        action=action,
        quantity=qty,
        price=price,
        slip=qty * mid * 0.0005,
        fee=qty * price * 0.001,
    )


class CashFlowTests(unittest.TestCase):
    def setUp(self):
        self.book = ledger.Ledger()

    def test_round_trip_fee_uses_execution_price_and_slip_is_not_paid_twice(self):
        self.book.close(prices(), [fill("BUY", 2)])
        self.assertEqual(self.book.cash, D("9799.6999"))
        row = self.book.close(prices(BTC=120), [fill("SELL", 2, mid=120)])
        self.assertEqual(row["priceMove"], 40)
        self.assertEqual(self.book.fees, D("0.43998"))
        self.assertEqual(self.book.slip, D("0.22"))
        self.assertEqual(self.book.equity, D("10039.34002"))
        self.assertEqual(self.book.cycles, 1)

    def test_blocked_short_remains_marked_and_pays_on_previous_close(self):
        self.book.close(prices(), [fill("SELL", 4)])
        bars = prices(BTC=125)
        bars["BTC"]["tradable"] = "false"
        row = self.book.close(bars, [])
        self.assertEqual(row["priceMove"], -100)
        self.assertEqual(row["borrow"], 0.08)
        row = self.book.close(prices(BTC=120), [fill("BUY", 6, mid=120)])
        self.assertEqual(row["borrow"], 0.1)
        self.assertEqual(self.book.units["BTC"], 2)
        self.assertEqual(self.book.cycles, 1)
        self.assertEqual(self.book.close(prices(), [])["borrow"], 0)

    def test_rounding_from_partial_fills_only_clears_a_tiny_exit_residue(self):
        self.book.close(prices(), [fill("BUY", 0.1)])
        self.book.close(prices(), [fill("BUY", 0.3)])
        self.book.close(prices(), [fill("SELL", 0.3999999999999996)])
        self.assertEqual(self.book.units["BTC"], 0)
        self.assertEqual(self.book.cycles, 1)
        self.book.close(prices(), [fill("BUY", 0.4)])
        self.book.close(prices(), [fill("SELL", 0.3999999999)])
        self.assertGreater(self.book.units["BTC"], 0)
        self.assertEqual(self.book.cycles, 1)

    def test_uncovered_loss_freezes_once_without_fictitious_fill(self):
        self.book.close(prices(), [fill("SELL", 50)])
        self.book.close(prices(BTC=320), [])
        self.assertTrue(self.book.insolvent)
        self.assertEqual(self.book.deficit, D("1008.4975"))
        self.assertEqual(self.book.equity, 0)
        self.book.close(prices(), [])
        self.assertEqual(self.book.borrow, 1)
        self.assertEqual(self.book.deficit, D("1008.4975"))
        self.assertEqual(self.book.fills, 1)
        with self.assertRaisesRegex(ledger.Difference, "FILL"):
            self.book.close(prices(), [fill("BUY", 1)])

    def test_execution_prices_fees_and_slippage_are_checked_independently(self):
        for key in ("price", "fee", "slip"):
            bad = fill("BUY", 3)
            bad[key] += 0.001
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ledger.Difference, key.upper()),
            ):
                ledger.Ledger().close(prices(), [bad])

    def test_duplicate_blocked_and_invalid_fills(self):
        bars = prices()
        bars["ETH"]["tradable"] = "false"
        for trades in (
            [fill("BUY", 1), fill("SELL", 1)],
            [fill("BUY", 1, asset="ETH")],
            [fill("BUY", 0)],
            [fill("BUY", True)],
            [fill("HOLD", 1)],
        ):
            with self.assertRaises(ledger.Difference):
                ledger.Ledger().close(bars, trades)

    def test_bad_balances_or_counts_are_not_used_as_new_starting_values(self):
        state = paper.fresh()["account"]
        for field in (
            "cash",
            "feePaid",
            "borrowPaid",
            "gross",
            "cycles",
            "fills",
            "equity",
        ):
            with self.subTest(field=field), self.assertRaises(ledger.Difference):
                self.book.reconcile(dict(state, **{field: state[field] + 1}))
        state["positions"]["BTC"] = 1
        with self.assertRaisesRegex(ledger.Difference, "POSITION"):
            self.book.reconcile(state)


def batch(first, count):
    return {
        a: [
            dict(
                time_utc=(first + timedelta(days=i)).isoformat() + "T00:00:00Z",
                close=str(
                    5000 + ((i + first.toordinal()) * (j + 2) * 7 + j * 31) % 115
                ),
                tradable="true",
            )
            for i in range(count)
        ]
        for j, a in enumerate(ASSETS)
    }


def candidate(gene):
    return dict(
        key=director.lab.identity(gene), gene=gene, eligible=True, name="Synthetic"
    )


class DirectorLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enterContext(
            patch("socket.socket.connect", side_effect=AssertionError("network"))
        )
        self.first = self.create(
            None,
            START,
            batch(START - timedelta(days=61), 61),
            [candidate(["strength", 5, 1, 1, 0, 1000])],
        )
        self.last = self.create(
            self.first,
            START + timedelta(days=65),
            batch(START, 65),
            [candidate(["rotation", 5, 1, 2, 0, 20, 2000])],
        )

    def create(self, prior, end, bars, front):
        parent = prior[0] if prior else None
        state = paper.advance(
            parent["paper"] if parent else None, bars, front, end.isoformat()
        )
        report = dict(
            day=end.isoformat(),
            schema=director.VERSION,
            code=director.code(),
            previousDay=parent["day"] if parent else None,
            previous=prior[1] if prior else None,
            paper=state,
            batch=bars,
            study=dict(windows=[dict(front=front)]),
        )
        raw = compact(report)
        key = sha(raw)
        publish(self.folder(report), {"report.json": raw, "sha256": key.encode()})
        return report, key

    def folder(self, report):
        return self.root / "director" / "reports" / report["day"]

    def audit(self, issue=None, daily=False):
        report, key = issue or self.last
        return ledger.audit(self.root, report["day"], key, daily=daily)

    def replace(self, fn):
        report = deepcopy(self.last[0])
        fn(report)
        data = compact(report)
        key = sha(data)
        (self.folder(report) / "report.json").write_bytes(data)
        (self.folder(report) / "sha256").write_text(key)
        return report, key

    def test_warmup_has_no_trades_and_old_pin_ignores_later_issue(self):
        (self.folder(self.last[0]) / "report.json").write_bytes(b"broken")
        result = self.audit(self.first, daily=True)
        self.assertEqual(result["days"], [])
        self.assertEqual(result["equity"], 10000)
        self.assertEqual(result["reports"], 1)
        self.assertFalse(result["accepted"])

    def test_recover_more_than_90_fills_and_no_early_candidate(self):
        result = self.audit(daily=True)
        days = result.pop("days")
        self.assertEqual(len(days), 65)
        self.assertEqual(result["dailySha256"], sha(compact(days)))
        events = [entry for row in days for entry in row["fills"]]
        original = self.last[0]["paper"]
        self.assertGreater(len(events), 90)
        self.assertEqual(events[-90:], original["events"])
        self.assertEqual(len(events), original["account"]["fills"])
        self.assertEqual(result["recovered"], len(events) - 90)
        self.assertEqual(result["cycles"], original["account"]["cycles"])
        self.assertGreater(result["borrowPaid"], 0)
        self.assertAlmostEqual(
            result["equity"], original["account"]["equity"], places=8
        )
        self.assertEqual(result, self.audit())
        fresh = self.last[0]["study"]["windows"][-1]["front"][0]["key"]
        self.assertFalse(any(e["rule"] == fresh for e in events))

    def test_every_trade_matches_an_uninterrupted_capture_before_eviction(self):
        initial = self.first[0]["paper"]
        report = self.last[0]
        per_close = 2 + len(initial["pool"])
        calls = 0
        captured = []
        step = paper.step

        def record(*args, **kwargs):
            nonlocal calls
            trades = step(*args, **kwargs)
            # Within a close, the main account precedes equal weights and reserves.
            if calls % per_close == 0:
                captured.append(trades)
            calls += 1
            return trades

        with patch.object(paper, "step", side_effect=record):
            state = paper.advance(
                initial,
                report["batch"],
                report["study"]["windows"][-1]["front"],
                report["day"],
            )
        self.assertEqual(state, report["paper"])
        days = self.audit(daily=True)["days"]
        self.assertEqual(len(captured), 65)
        for trades, row in zip(captured, days, strict=True):
            self.assertEqual(
                row["fills"],
                [dict(**e, day=row["day"], rule=row["rule"]) for e in trades],
            )

    def test_independent_of_replay_chunk_size(self):
        normal = self.audit(daily=True)
        with patch.object(ledger, "BLOCK", 1):
            daily = self.audit(daily=True)
        self.assertEqual(normal, daily)

    def test_entirely_blocked_days_are_retained_without_duplicate_fills(self):
        bars = batch(START + timedelta(days=65), 15)
        for series in bars.values():
            for row in series:
                row["tradable"] = "false"
        extra = self.create(self.last, START + timedelta(days=80), bars, [])
        result = self.audit(extra, daily=True)
        self.assertEqual(len(result["days"]), 80)
        self.assertEqual(result["fills"], self.last[0]["paper"]["account"]["fills"])
        self.assertTrue(all(not d["fills"] for d in result["days"][-15:]))
        self.assertEqual(
            result["days"][-1]["day"], (START + timedelta(days=79)).isoformat()
        )

    def test_overfull_replay_window_is_detected(self):
        with patch.object(ledger, "BLOCK", 100):
            with self.assertRaisesRegex(ledger.Difference, "TAIL"):
                self.audit()

    def test_changed_during_second_pass_refused(self):
        original = director.read
        count = 0

        def read(root, day):
            nonlocal count
            report, digest = original(root, day)
            count += 1
            return report, ("a" * 64 if count == 3 else digest)

        with patch.object(director, "read", side_effect=read):
            with self.assertRaisesRegex(ledger.Difference, "CHANGED"):
                self.audit()

    def test_mismatched_pin_aborts_before_trusting_report(self):
        with self.assertRaisesRegex(ledger.Difference, "HEAD"):
            self.audit((self.last[0], self.first[1]))

    def test_missing_older_issue_is_fatal(self):
        (self.folder(self.first[0]) / "report.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.audit()

    def test_older_issue_cannot_be_substituted(self):
        issue = self.replace(lambda r: r.update(previous="f" * 64))
        with self.assertRaisesRegex(ledger.Difference, "CHAIN"):
            self.audit(issue)

    def test_cycle_and_foreign_code_refused(self):
        issue = self.replace(lambda r: r.update(previousDay=r["day"]))
        with self.assertRaisesRegex(ledger.Difference, "CHAIN"):
            self.audit(issue)
        issue = self.replace(lambda r: r.update(code={}))
        with self.assertRaisesRegex(ledger.Difference, "VERSION"):
            self.audit(issue)

    def test_resealed_paper_values_cannot_replace_the_replay(self):
        for change in (
            lambda r: r["paper"]["account"].update(equity=99999),
            lambda r: r["paper"]["events"].pop(),
            lambda r: r["paper"]["equity"].__setitem__(4, 99999),
        ):
            with self.assertRaisesRegex(ledger.Difference, "REPLAY"):
                self.audit(self.replace(change))

    def test_do_not_silently_truncate_a_single_asset(self):
        issue = self.replace(lambda r: r["batch"]["ETH"].append(r["batch"]["ETH"][-1]))
        with self.assertRaisesRegex(ledger.Difference, "GRID"):
            self.audit(issue)

    def test_partitioning_cannot_bypass_maximum_batch_size(self):
        with patch.object(paper.quotes, "MAX_BATCH", 62):
            with self.assertRaisesRegex(ledger.Difference, "GRID"):
                self.audit()

    def test_cli_writes_no_records_on_error_and_does_not_expose_paths(self):
        out, err = StringIO(), StringIO()
        data, key = self.first
        args = ["--root", str(self.root), data["day"]]
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(ledger.main([*args, key, "--daily"]), 0)
            self.assertEqual(ledger.main([*args, "private"]), 2)
        self.assertEqual(json.loads(out.getvalue())["days"], [])
        self.assertEqual(err.getvalue().strip(), "DIRECTOR_LEDGER_FAILED INVALID_INPUT")
