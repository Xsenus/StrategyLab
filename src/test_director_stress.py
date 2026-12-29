"""Frozen decisions and portfolio stress tests using only synthetic daily closes."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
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
import director_stress as stress
from search_checkpoint import compact
from test_director_ledger import batch, candidate
from vision import sha

DAY = timedelta(days=1)
START = date(2026, 12, 31)
GENE = ["strength", 10, 1, 1, 0, 1000]


def issue(root, prior, end, bars, front):
    parent, key = prior if prior else ({}, None)
    state = paper.advance(parent.get("paper"), bars, front, end.isoformat())
    data = dict(
        day=end.isoformat(),
        schema=director.VERSION,
        code=director.code(),
        previousDay=parent.get("day"),
        previous=key,
        paper=state,
        batch=bars,
        study=dict(windows=[dict(front=front)]),
    )
    raw = compact(data)
    publish(
        root / "director" / "reports" / data["day"],
        {"report.json": raw, "sha256": sha(raw).encode()},
    )
    return data, sha(raw)


def exercise(root, record, daily=True):
    return stress.run(root, record[0]["day"], record[1], daily=daily)


class ParameterTests(unittest.TestCase):
    def test_only_lookback_changes_and_the_grid_does_not_wrap(self):
        for gene, field in (
            (GENE, 1),
            (["rotation", 10, 3, 2, 100, 20, 1500], 1),
            (["pairs", "BTC/ETH", 10, 15, 2, 20, 2500], 2),
        ):
            for n, before, after in [
                (5, 5, 10),
                (10, 5, 15),
                (30, 20, 45),
                (60, 45, 60),
            ]:
                original = list(gene)
                original[field] = n
                for shift, value in ((-1, before), (1, after)):
                    expected = list(original)
                    expected[field] = value
                    self.assertEqual(stress.neighbor(original, shift), expected)
                    self.assertEqual(original[field], n)

    def test_no_return_for_a_month_opening_after_insolvency(self):
        run = stress.Scenarios()
        run.accounts["both"]["equity"] = 0
        prior = run.snapshot()
        result = stress.compare(prior, run.accounts)
        self.assertIsNone(result["both"]["netPct"])
        self.assertIsNone(result["both"]["deltaPp"])
        self.assertEqual(result["base"]["netPct"], 0)

    def test_invalid_cost_profiles_are_not_accepted(self):
        for multiplier in (False, 0, 1.0, 3, -2):
            with self.assertRaisesRegex(ledger.Difference, "COST"):
                ledger.Ledger(cost_multiplier=multiplier)

    def test_double_costs_do_not_double_borrowing_rate(self):
        book = ledger.Ledger(cost_multiplier=2)
        bars = {a: dict(close="100", tradable="true") for a in paper.ASSETS}
        sale = dict(
            asset="BTC", action="SELL", quantity=2, price=99.9, fee=0.3996, slip=0.2
        )
        first = book.close(bars, [sale])
        self.assertAlmostEqual(first["equity"], 9999.4004)
        second = book.close(bars, [])
        self.assertEqual(second["borrow"], 0.04)
        self.assertAlmostEqual(second["equity"], 9999.3604)


class StressTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enterContext(
            patch("socket.socket.connect", side_effect=AssertionError("network"))
        )
        self.enterContext(
            patch.object(
                director.lab, "study", side_effect=AssertionError("new search")
            )
        )
        self.enterContext(
            patch.object(paper, "fetch", side_effect=AssertionError("new quotes"))
        )
        self.warm = batch(START - 61 * DAY, 61)
        self.first = issue(self.root, None, START, self.warm, [candidate(GENE)])

    def later(self, n=35, front=None):
        return issue(
            self.root, self.first, START + n * DAY, batch(START, n), front or []
        )

    def test_no_signal_during_warmup_and_no_invented_return(self):
        data = exercise(self.root, self.first)
        self.assertEqual(data["status"], "WARMUP_ONLY")
        self.assertEqual(data["days"], [])
        self.assertEqual(data["months"], [])
        self.assertEqual(data["variantCount"], 0)
        for record in data["cases"].values():
            self.assertEqual(record["equity"], 10000)
            self.assertIsNone(record["netPct"])
            self.assertEqual(record["fills"], 0)

    def test_base_matches_ledger_including_fills_no_double_count(self):
        last = self.later()
        result = exercise(self.root, last)
        self.assertEqual(result["scenarioCount"], 6)
        self.assertFalse(result["accepted"])
        expected = last[0]["paper"]["account"]
        for field in (*stress.TOTALS, "ddPct", "equity", "insolvent", "deficit"):
            self.assertEqual(result["cases"]["base"][field], expected[field])
        book = ledger.audit(self.root, last[0]["day"], last[1], daily=True)
        for actual, record in zip(result["days"], book["days"], strict=True):
            self.assertEqual(actual["day"], record["day"])
            baseline = actual["cases"]["base"]
            self.assertAlmostEqual(baseline["equity"], record["equity"], places=8)
            self.assertEqual(baseline["fills"], len(record["fills"]))
        self.assertEqual(result["cases"]["base"]["deltaPp"], 0)

    def test_delayed_first_close_stays_in_cash_and_never_uses_final_target(self):
        data = exercise(self.root, self.later(1))
        cases = data["days"][0]["cases"]
        self.assertGreater(cases["base"]["fills"], 0)
        self.assertLess(cases["doubleCosts"]["equity"], cases["base"]["equity"])
        for name in ("dayLater", "both"):
            self.assertIsNone(cases[name]["signalDay"])
            self.assertEqual(cases[name]["fills"], 0)
            self.assertEqual(cases[name]["equity"], 10000)
            self.assertFalse(any(cases[name]["targets"].values()))

    def test_delay_crosses_month_and_issue_boundary(self):
        second = self.later(1)
        third = issue(self.root, second, START + 4 * DAY, batch(START + DAY, 3), [])
        days = exercise(self.root, third)["days"]
        self.assertEqual(days[1]["day"], "2027-01-01")
        for before, after in zip(days, days[1:]):
            for name in ("dayLater", "both"):
                old = before["cases"]["base"]
                actual = after["cases"][name]
                for key in ("signalDay", "targets", "rule"):
                    self.assertEqual(actual[key], old[key])
        self.assertGreater(days[1]["cases"]["dayLater"]["fills"], 0)

    def test_daily_results_independent_of_issue_and_replay_chunking(self):
        full = exercise(self.root, self.later(35))
        other = self.root / "split"
        last = issue(other, None, START, self.warm, [candidate(GENE)])
        for i, j in [(0, 1), (1, 9), (9, 34), (34, 35)]:
            last = issue(
                other, last, START + j * DAY, batch(START + i * DAY, j - i), []
            )
        with patch.object(ledger, "BLOCK", 3):
            split = exercise(other, last)
        for field in ("cases", "months", "days", "dailySha256", "variants"):
            self.assertEqual(full[field], split[field], field)

    def test_continuous_monthly_balances_fees_and_compounded_return(self):
        data = exercise(self.root, self.later())
        self.assertEqual([w["days"] for w in data["months"]], [1, 31, 3])
        for name, record in data["cases"].items():
            capital = 10000
            aggregate = 1
            counters = dict.fromkeys(stress.TOTALS, 0)
            for window in data["months"]:
                m = window["cases"][name]
                self.assertEqual(m["opening"], capital)
                capital = m["equity"]
                aggregate *= 1 + m["netPct"] / 100
                for key in counters:
                    counters[key] += m[key]
            self.assertEqual(capital, record["equity"])
            self.assertAlmostEqual((aggregate - 1) * 100, record["netPct"])
            for key, amount in counters.items():
                self.assertAlmostEqual(amount, record[key])

    def test_future_price_and_new_candidate_do_not_change_preceding_closes(self):
        data = exercise(self.root, self.later(31))
        other = self.root / "future"
        prev = issue(other, None, START, self.warm, [candidate(GENE)])
        bars = batch(START, 31)
        bars["BTC"][-1]["close"] = "50000"
        fresh = candidate(["rotation", 5, 1, 1, 0, 5, 2000])
        last = issue(other, prev, START + 31 * DAY, bars, [fresh])
        changed = exercise(other, last)
        self.assertEqual(changed["days"][:-1], data["days"][:-1])
        for name, record in data["days"][-1]["cases"].items():
            self.assertEqual(
                changed["days"][-1]["cases"][name]["targets"], record["targets"]
            )
            self.assertNotEqual(
                changed["days"][-1]["cases"][name]["rule"], fresh["key"]
            )

    def test_blocked_fill_still_enters_delay_line(self):
        bars = batch(START, 2)
        for rows in bars.values():
            rows[0]["tradable"] = "false"
        last = issue(self.root, self.first, START + 2 * DAY, bars, [])
        first, second = exercise(self.root, last)["days"]
        self.assertEqual(first["cases"]["base"]["fills"], 0)
        self.assertTrue(any(first["cases"]["base"]["targets"].values()))
        self.assertFalse(any(second["cases"]["base"]["targets"].values()))
        self.assertGreater(second["cases"]["dayLater"]["fills"], 0)

    def test_cash_only_series_and_no_fictitious_neighbors(self):
        root = self.root / "cash"
        warm = issue(root, None, START, self.warm, [])
        later = issue(root, warm, START + 5 * DAY, batch(START, 5), [candidate(GENE)])
        summary = exercise(root, later)
        self.assertEqual(summary["variants"], {})
        self.assertEqual(summary["steps"], 5)
        for record in summary["cases"].values():
            self.assertEqual(record["fills"], 0)
            self.assertEqual(record["netPct"], 0)

    def test_edge_window_counts_only_distinct_perturbations(self):
        root = self.root / "edge"
        key = ["strength", 5, 1, 1, 0, 1000]
        warm = issue(root, None, START, self.warm, [candidate(key)])
        later = issue(root, warm, START + 14 * DAY, batch(START, 14), [])
        data = exercise(root, later)
        self.assertEqual(data["variantCount"], 1)
        self.assertEqual(list(data["variants"].values()), [GENE])
        self.assertEqual(data["cases"]["shorter"], data["cases"]["base"])

    def test_wrong_hash_missing_previous_or_inconsistent_account(self):
        last = self.later()
        with self.assertRaisesRegex(ledger.Difference, "HEAD"):
            exercise(self.root, (last[0], self.first[1]))
        folder = self.root / "director" / "reports" / last[0]["day"]
        fake = deepcopy(last[0])
        fake["paper"]["account"]["cash"] += 1
        raw = compact(fake)
        (folder / "report.json").write_bytes(raw)
        (folder / "sha256").write_text(sha(raw))
        with self.assertRaisesRegex(ledger.Difference, "REPLAY"):
            exercise(self.root, (fake, sha(raw)))
        (
            self.root / "director" / "reports" / START.isoformat() / "report.json"
        ).unlink()
        with self.assertRaises(FileNotFoundError):
            exercise(self.root, (fake, sha(raw)))

    def test_wrong_pending_targets_abort_before_releasing_results(self):
        last = self.later(3)
        prior = deepcopy(self.first[0]["paper"])
        prior["pending"]["BTC"] += 1
        with self.assertRaisesRegex(ledger.Difference, "PENDING"):
            list(
                stress.frames(
                    prior, last[0]["paper"], [{"rule": prior["active"]}] * 3, {}
                )
            )

    def test_drawdown_signal_can_exit_later_without_reselecting_on_stress_results(self):
        bars = batch(START, 4)
        exposure = self.first[0]["paper"]["pending"]
        short = next(a for a, w in exposure.items() if w < 0)
        # Revalue a short into a loss large enough to trigger the cash rule.
        for i in range(1, 4):
            bars[short][i]["close"] = "14000"
        data = issue(self.root, self.first, START + 4 * DAY, bars, [])
        report = data[0]["paper"]
        self.assertEqual(report["decisions"][-1]["reason"], "drawdown")
        self.assertIsNone(report["active"])
        days = exercise(self.root, data)["days"]
        active = self.first[0]["paper"]["active"]
        self.assertEqual(days[1]["cases"]["base"]["rule"], active)
        for k in ("base", "shorter", "longer", "doubleCosts"):
            self.assertIsNone(days[2]["cases"][k]["rule"])
        for k in ("dayLater", "both"):
            self.assertEqual(days[2]["cases"][k]["rule"], active)
            self.assertIsNone(days[3]["cases"][k]["rule"])

    def test_insolvent_case_cannot_reopen_at_month_start(self):
        bars = batch(START, 35)
        exposure = self.first[0]["paper"]["pending"]
        short = next(a for a, w in exposure.items() if w < 0)
        bars[short][1]["close"] = "120000"
        data = issue(self.root, self.first, START + 35 * DAY, bars, [])
        result = exercise(self.root, data)
        base = result["cases"]["base"]
        self.assertTrue(base["insolvent"])
        self.assertGreater(base["deficit"], 0)
        self.assertEqual(base["netPct"], -100)
        self.assertEqual(result["months"][1]["cases"]["base"]["netPct"], -100)
        self.assertIsNone(result["months"][2]["cases"]["base"]["netPct"])
        self.assertIsNone(result["months"][2]["cases"]["dayLater"]["deltaPp"])
        self.assertTrue(
            all(d["cases"]["base"]["equity"] == 0 for d in result["days"][1:])
        )
        self.assertTrue(
            all(not d["cases"]["base"]["fills"] for d in result["days"][1:])
        )

    def test_wrong_rule_or_incorrect_fill_stream_is_refused(self):
        last = self.later(5)
        original = ledger.advance

        def wrong_fills(state, report, account, rows):
            result = original(state, report, account, rows)
            if rows:
                rows[0]["fills"] = []
            return result

        with patch.object(ledger, "advance", side_effect=wrong_fills):
            with self.assertRaisesRegex(ledger.Difference, "BASE_FILLS"):
                exercise(self.root, last)
        prior = deepcopy(self.first[0]["paper"])
        prior["pool"][prior["active"]]["gene"][1] = 20
        with self.assertRaisesRegex(ledger.Difference, "RULE"):
            list(
                stress.frames(
                    prior, last[0]["paper"], [{"rule": prior["active"]}] * 5, {}
                )
            )

    def test_short_output_retains_same_daily_digest_and_no_files_are_written(self):
        last = self.later(8)
        out, err = StringIO(), StringIO()
        args = ["--root", str(self.root), last[0]["day"]]
        before = {p: sha(p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(stress.main([*args, last[1]]), 0)
            self.assertEqual(stress.main([*args, "private"]), 2)
        summary = json.loads(out.getvalue())
        full = exercise(self.root, last)
        self.assertEqual(sha(compact(full.pop("days"))), summary["dailySha256"])
        self.assertEqual(summary, full)
        self.assertEqual(err.getvalue().strip(), "DIRECTOR_STRESS_FAILED INVALID_INPUT")
        self.assertEqual(
            before,
            {p: sha(p.read_bytes()) for p in self.root.rglob("*") if p.is_file()},
        )
