"""Cross-engine checks using only synthetic daily candles."""

from copy import deepcopy
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

import audit_methods as audit
import compare_methods as methods
from indicators import COMBOS
from vision import DAY, START, STOP, SYMBOLS, DataError, sha


def series():
    rng = random.Random(132)
    bars = []
    price = 10000
    for i in range((STOP - START).days):
        price += rng.randrange(-90, 100)
        bars.append(dict(day_utc=str(START + i * DAY), high=str(price + 7), low=str(price - 3),
                         close=str(price), volume="1", tradable="true"))
    return bars


class IndependentEngineTests(unittest.TestCase):
    def test_components_and_delay_for_all_21_combinations(self):
        bars = series()
        rules = [dict(family="hold", period=0)] + [dict(family=f, period=12) for f in COMBOS]
        runs = audit.invoke(SYMBOLS[0], bars, rules)
        self.assertEqual(len(runs), 65)
        for run in runs[2:]:
            name = run["rule"]["family"]
            with self.subTest(family=name, lag=run["lag"], bps=run["bps"]):
                targets = methods.strategy(bars, name, 12)
                first = methods.TRAIN_END - run["lag"]
                observed = [r["signal"] for r in run["rows"]]
                self.assertEqual(observed, targets[first:first + 366])
                self.assertEqual(set(observed), {0, 1})

    def test_exact_ties_no_trade_on_zero_volume_or_final_day(self):
        bars = series()
        first = methods.TRAIN_END
        for i, b in enumerate(bars):
            p = "1000000.000000000001" if i in (first - 1, len(bars) - 2) else "1000000"
            b.update(high=p, low=p, close=p, volume="0" if i == first else "1")
        rules = [dict(family="hold", period=0), dict(family="sma-and-momentum", period=5),
                 dict(family="bollinger-and-breakout", period=5)]
        runs = audit.invoke(SYMBOLS[0], bars, rules)
        self.assertEqual([r["action"] for r in runs[0]["rows"][:2]], ["BLOCKED", "BUY"])
        for i in (2, 5):
            rows = runs[i]["rows"]
            self.assertEqual(rows[0]["action"], "BLOCKED")
            self.assertEqual(rows[1]["action"], "NONE")
            self.assertEqual((rows[-1]["signal"], rows[-1]["action"]), (1, "MARK"))
            self.assertTrue(all(r["equity"] == 10_000 for r in rows))
            late = runs[i + 2]["rows"]
            self.assertEqual((late[0]["action"], late[1]["action"]), ("NONE", "BUY"))
            self.assertEqual(late[1]["signalDay"], "2019-12-31")

    def test_rejects_wrong_calendar_or_out_of_catalog_rule(self):
        bars = series()
        hold = dict(family="hold", period=0)
        for bad in ([hold, dict(family="sma-and-atr", period=121)],
                    [hold, dict(family="atr-and-sma", period=20)]):
            with self.assertRaisesRegex(DataError, "METHODS_AUDIT_ENGINE"):
                audit.invoke(SYMBOLS[0], bars, bad)
        bars[-1]["day_utc"] = "2021-01-01"
        with self.assertRaisesRegex(DataError, "METHODS_AUDIT_ENGINE"):
            audit.invoke(SYMBOLS[0], bars, [hold])

    def test_money_boundary_and_types(self):
        row = dict(day="2020-01-01", signalDay="2019-12-31", action="BUY", signal=1, held=0,
                   cost=1, cash=0, notional=10, quantity=1, equity=10)
        for sign in (-1, 1):
            for field in ("cost", "cash", "notional", "quantity", "equity"):
                step = Decimal(".001" if field == "quantity" else ".01")
                value = row[field] + sign * step
                self.assertEqual(audit.differences(row, dict(row, **{field: value}), "10"), [])
                outside = value + sign * Decimal("1e-25")
                self.assertEqual(audit.differences(row, dict(row, **{field: outside}), "10"), [field])
        for bad in (True, "1", float("nan")):
            with self.assertRaisesRegex(DataError, "METHODS_AUDIT_NUMBER"):
                audit.differences(row, dict(row, cost=bad), "10")
        self.assertEqual(audit.differences(row, dict(row, signal=True), "10"), ["signal"])

    def test_mismatch_located_and_wrong_run_or_incomplete_ledger_refused(self):
        bars = series()
        symbol = SYMBOLS[0]
        ledgers = [sha(methods.compact(methods.run_case(bars, [1] * len(bars), bps)[1]))
                   for bps in (10, 20)]
        evidence = dict(benchmarks={symbol: ledgers}, planned=[], researcher=[])
        runs = audit.invoke(symbol, bars, [dict(family="hold", period=0)])

        def compare(output):
            with patch.object(audit, "invoke", return_value=output):
                return list(audit.reconcile(symbol, bars, evidence))

        self.assertTrue(all(not r["differences"] for r in compare(runs)))
        corrupt = deepcopy(runs)
        corrupt[1]["rows"][59].update(day="2020-03-01", signalDay="2020-02-29", action="BUY",
                                      held=0, signal=0, cost=7)
        self.assertEqual(compare(corrupt)[1]["differences"], [
            dict(day="2020-02-29", fields=["day", "signalDay", "signal", "held", "action", "cost"])])
        for wrong in (runs[::-1], runs[:1], runs + runs):
            with self.assertRaises(DataError):
                compare(wrong)
        corrupt[1]["rows"].pop()
        with self.assertRaisesRegex(DataError, "METHODS_AUDIT_CALENDAR"):
            compare(corrupt)
        ledgers[0] = "0" * 64
        with self.assertRaisesRegex(DataError, "METHODS_AUDIT_LEDGER"):
            compare(runs)


class AuditCommandTests(unittest.TestCase):
    def test_difference_in_the_final_run_blocks_the_whole_comparison(self):
        proof = dict(evidenceSha256="a" * 64)
        runs = [dict(days=366, differences=[]) for _ in range(76)]
        runs[-1]["differences"].append(dict(day="2020-12-31", fields=["equity"]))
        args = ["--root", ".", "--dataset", "b" * 64, "--reports", ".", "--sha256", "c" * 64]
        with patch.object(audit, "verify", return_value=proof), \
                patch.object(audit, "artifact", return_value=b"{}"), \
                patch.object(audit, "read_dataset", return_value=dict.fromkeys(SYMBOLS)), \
                patch.object(audit, "reconcile", side_effect=[runs[:38], runs[38:]]), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(audit.main(args), 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["status"], result["differingDays"]), ("BLOCKED", 1))

    def test_pinned_cli_and_corrupt_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(vision.Client, "get", side_effect=response):
                version = dataset.sync(root)
            primary, timings = methods.trial(root, version, reverse=False)
            body = methods.compact(primary)
            summary = dict(**methods.compare(primary, primary), dataset=version,
                           protocol=methods.PLAN_SHA, timings=[timings, timings])
            raw = methods.compact(summary)
            digest = sha(raw)
            folder = root / digest
            dataset.publish(folder, {"summary.json": raw, "primary.json": body, "repeat.json": body})
            cmd = [sys.executable, "-B", audit.__file__, "--root", str(root), "--dataset", version,
                   "--reports", str(root), "--sha256", digest]
            inventory = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
            run = subprocess.run(cmd, capture_output=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual((report["status"], report["scenarios"], report["days"],
                              report["differingDays"]), ("MATCH", 76, 27816, 0))
            self.assertEqual(report["summarySha256"], digest)
            self.assertEqual(inventory, {p.name: p.stat().st_mtime_ns for p in folder.iterdir()})
            (folder / "repeat.json").write_bytes(b"{}")
            run = subprocess.run(cmd, capture_output=True, timeout=120)
            self.assertEqual((run.returncode, run.stdout, run.stderr.strip()), (2, b"", b"DIGEST_MISMATCH"))
            self.assertEqual((folder / "repeat.json").read_bytes(), b"{}")
