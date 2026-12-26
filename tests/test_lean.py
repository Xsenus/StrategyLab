"""Offline integration with the actual Release build and invented price series."""

import json
import re
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import lean_replay as lean  # noqa: E402
from compare_lean import compare, diagnose, differences, fits_decimal, ledger_fee, reconcile  # noqa: E402
from portfolio import simulate  # noqa: E402
from vision import DAY, SCORE, START, STOP, SYMBOLS, VALIDATION_END, DataError, sha  # noqa: E402


def sample():
    return dict(
        dataset="a" * 64, mode="fixture", symbol="BTC/USDT",
        bars=[dict(day=str(START + i * DAY), close=str(p), volume="1")
              for i, p in enumerate((100, 150, 165, 330))],
        rules=[dict(family="fixture", period=0, bps=10)],
    )


def artificial(stop=STOP):
    return {s: [dict(day_utc=str(START + i * DAY), close=str(100 + (i * n) % 23),
                     volume="0" if i == 130 else "1", tradable="false" if i == 130 else "true")
                for i in range((stop - START).days)] for n, s in enumerate(SYMBOLS, 1)}


class LeanTests(unittest.TestCase):
    def test_inclusive_cent_boundary_and_marked_quantities(self):
        expected = dict(day="2019-01-03", signalDay="2019-01-02", signal=0, action="NONE",
                        cost=10.0, cash=10000.0, equity=10000.0, quantity=1.0)
        for direction in (-1, 1):
            for value, blocked in (("0.0099", False), ("0.0100", False), ("0.0101", True),
                                   ("0.010000000000000000001", True)):
                for key in ("cost", "cash", "quantity", "equity"):
                    delta = Decimal(value) * direction
                    if key == "quantity":
                        delta /= 100
                    amount = Decimal(str(expected[key])) + delta
                    with localcontext() as context:
                        context.prec = 5
                        actual = dict(expected, **{key: amount})
                        self.assertEqual(differences(expected, actual, "100"), [key] if blocked else [])
        self.assertEqual(differences(expected, dict(expected, cash=10000.01, equity=9999.99), 1), [])
        actual = dict(expected, quantity=Decimal("1.00000001"))
        self.assertEqual(differences(expected, actual, "1000000.000000000001"), ["quantity"])
        for invalid in (True, "10000", float("nan"), Decimal("Infinity")):
            with self.assertRaisesRegex(DataError, "LEAN_NUMERIC"):
                differences(expected, dict(expected, cash=invalid), "1")

    def test_cent_tolerance_never_changes_the_fill_or_position(self):
        buy = dict(day="2019-01-03", signalDay="2019-01-02", signal=1, action="BUY",
                   cost=0.004, cash=0.0, quantity=0.000004, equity=4.0)
        flat = dict(buy, signal=0, action="NONE", cost=0, cash=4.0, quantity=0)
        for row, field, invalid in [
            (buy, "signal", [True, 1.0, Decimal("1.0")]),
            (flat, "signal", [False, 0.0, Decimal("0.0")]),
            (buy, "cost", [0, -0.004]),
            (flat, "cost", [0.001, -0.001]),
            (flat, "quantity", [Decimal("1e-10"), Decimal("-1e-10")]),
            (buy, "cash", [Decimal("-0.000000010000000001")]),
        ]:
            for value in invalid:
                with self.subTest(field=field, value=value):
                    self.assertEqual(differences(row, dict(row, **{field: value}), "1000000"), [field])
        # A tiny position can be worth less than a cent. Losing it is still an error.
        small = dict(buy, quantity=0.000000004, equity=0.004, cost=0.000004)
        self.assertEqual(differences(small, dict(small, quantity=0, equity=0), "1000000"),
                         ["quantity", "equity"])
        self.assertEqual(differences(buy, dict(buy, cash=Decimal("-1e-8")), "1000000"), [])
        self.assertEqual(differences(buy, dict(buy, cost=Decimal("0.014")), "1000000"), [])

    def test_only_exact_clr_values_are_admissible_in_saved_balances(self):
        row = dict(day="2019-01-03", signalDay="2019-01-02", signal=1, action="NONE",
                   cost=0, cash=10, quantity=10, equity=10)
        with localcontext() as ctx:
            ctx.prec = 5
            for valid in ("0", "-0e-200", "1e-28", "10.000000000000000000000000000000",
                          "7.9228162514264337593543950335", str(2**96 - 1)):
                self.assertTrue(fits_decimal(Decimal(valid)), valid)
            for invalid in ("1e-29", "7.9228162514264337593543950336",
                            str(2**96), "1e1000000", "-1e-1000000"):
                self.assertFalse(fits_decimal(Decimal(invalid)), invalid)
            for key in ("cost", "cash", "quantity", "equity"):
                for value in ("10.0000000000000000000000000001", "10.00000000000000000000000000001"):
                    expected = dict(row, cost=10)
                    self.assertEqual(differences(expected, dict(expected, **{key: Decimal(value)}), 1),
                                     [key])

    def test_units_survive_nonfills_and_define_the_next_sale_fee(self):
        bars = artificial()["BTC/USDT"]
        first = (SCORE - START).days
        for bar in bars:
            bar.update(close="100", volume="1", tradable="true")
        for i, price in ((first - 1, "150"), (first, "160"), (first + 1, "60"),
                         (first + 2, "50"), (first + 3, "50"), (-3, "160"), (-2, "160")):
            bars[i]["close"] = price
        bars[first + 2].update(volume="0", tradable="false")
        request = dict(dataset="b" * 64, mode="development", symbol="BTC/USDT",
                       bars=[dict(day=b["day_utc"], close=b["close"], volume=b["volume"]) for b in bars],
                       rules=lean.rules_for("BTC/USDT", False))
        scenarios = json.loads(lean.invoke(request, raw=True), parse_float=Decimal)["scenarios"]
        rows = scenarios[0]["rows"]
        self.assertEqual([r["action"] for r in rows[:4]], ["BUY", "NONE", "BLOCKED", "SELL"])
        self.assertEqual(rows[-1]["action"], "MARK")
        self.assertGreater(rows[-1]["quantity"], 0)

        def fields():
            cases = reconcile("BTC/USDT", bars, False, scenarios)
            return [(r["index"] - first, r["fields"]) for c in cases for r in c["issues"]]

        self.assertEqual(fields(), [])
        for i in (1, 2, len(rows) - 1):
            with self.subTest(day=rows[i]["day"]), localcontext() as ctx:
                ctx.prec = 60
                original = rows[i]["quantity"]
                rows[i]["quantity"] += Decimal("0.000001")
                self.assertEqual(fields(), [(i, ["quantity"])])
                if i == 2:
                    # Even a fee adjusted to match the changed balance must fail.
                    old = rows[3]["cost"]
                    rows[3]["cost"] = ledger_fee(rows[3], rows[i]["quantity"], "50", 10)
                    self.assertLess(abs(old - rows[3]["cost"]), Decimal("0.01"))
                    self.assertEqual(fields(), [(2, ["quantity"]), (3, ["cost"])])
                    rows[3]["cost"] = old
                rows[i]["quantity"] = original

    def test_two_stage_clr_fee_rounding_and_sale_balance(self):
        # .NET 10 decimal results for qty * close * (bps / 10000m).
        # Rounding only the final product ends the first example in 227.
        cases = [
            ("2037.5914018550477240597511529", "120.25", 20, "490.04073214613897763637015228"),
            ("1e-25", "2.5", 10, "2e-28"),
            ("1e-25", "3.5", 10, "4e-28"),
        ]
        with localcontext() as ctx:
            ctx.prec = 6
            for units, price, bps, result in cases:
                buy = dict(action="BUY", quantity=Decimal(units))
                sell = dict(action="SELL", quantity=0)
                self.assertEqual(ledger_fee(buy, 0, price, bps), Decimal(result))
                self.assertEqual(ledger_fee(sell, buy["quantity"], price, bps), Decimal(result))
            with self.assertRaisesRegex(DataError, "LEAN_NUMERIC"):
                ledger_fee(dict(action="SELL"), 2**96 - 1, "2", 10)

    def test_archived_rows_reject_ambiguous_evidence_and_locate_bad_values(self):
        data = artificial()
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data)):
            root = Path(work)
            source = root / "reports" / "lean" / lean.replay(root, "b" * 64)
            btc = (source / "BTC.json").read_bytes()
            manifest = json.loads((source / "manifest.json").read_bytes())

            def edited(old, new):
                # Publish a separate synthetic version, preserving all other decimal literals.
                self.assertIn(old, btc)
                raw = btc.replace(old, new, 1)
                files = {**manifest["files"], "BTC.json": sha(raw)}
                body = json.dumps(dict(manifest, files=files)).encode()
                folder = source.parent / sha(body)
                folder.mkdir()
                (folder / "manifest.json").write_bytes(body)
                (folder / "BTC.json").write_bytes(raw)
                (folder / "ETH.json").write_bytes((source / "ETH.json").read_bytes())
                return folder.name

            for old, new, error in [
                (b'"signal":', b'"signal":0,"signal":', "LEAN_DUPLICATE"),
                (b'"period":20,', b'"period":20.0,', "LEAN_RULES"),
                (b'"bps":10}', b'"bps":10.0}', "LEAN_RULES"),
                (b'"smaPrecisionLoss":false,', b'', "LEAN_PRECISION"),
            ]:
                with self.subTest(change=new), self.assertRaisesRegex(DataError, error):
                    compare(root, edited(old, new))
            for old, new, field in [
                (b'"signal":0,', b'"signal":false,', "signal"),
                (b'"cost":0,', b'"cost":0.001,', "cost"),
            ]:
                result = compare(root, edited(old, new))
                self.assertEqual((result["status"], result["differences"]), ("BLOCKED", 1))
                path = root / "reports" / "comparison" / result["digest"] / "comparison.json"
                saved = json.loads(path.read_bytes())
                issue, = [r for case in saved["cases"] for r in case["issues"]]
                self.assertEqual(issue["fields"], [field])
                self.assertEqual(issue["python"]["day"], result["first_error"])
            # Keep the fee positive and within a cent of Python. The stored
            # LEAN operation must still obey its own price, size and rate.
            for action in (b"BUY", b"SELL"):
                match = re.search(rb'"action":"' + action + rb'","cost":([0-9.]+),', btc)
                self.assertIsNotNone(match)
                with localcontext() as ctx:
                    ctx.prec = 50
                    wrong = Decimal(match[1].decode()) + Decimal("0.001")
                replacement = match[0].replace(match[1], str(wrong).encode())
                result = compare(root, edited(match[0], replacement))
                self.assertEqual((result["status"], result["differences"]), ("BLOCKED", 1))
                path = root / "reports" / "comparison" / result["digest"] / "comparison.json"
                issue, = [r for case in json.loads(path.read_bytes())["cases"] for r in case["issues"]]
                self.assertEqual(issue["fields"], ["cost"])
                self.assertEqual(issue["lean"]["action"], action.decode())
            self.assertEqual(compare(root, source.name)["status"], "MATCH")

    def test_replay_preserves_clr_decimal_text(self):
        request = sample()
        raw = lean.invoke(request, raw=True)
        row = json.loads(raw, parse_float=Decimal)["scenarios"][0]["rows"][0]
        self.assertNotEqual(row["quantity"], Decimal(str(float(row["quantity"]))))

    def test_exact_snapshot_both_pairs_no_latest(self):
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=artificial()) as read):
            root, version = Path(work), "b" * 64
            digest = lean.replay(root, version)
            read.assert_called_once_with(root, version, validation=False)
            folder = root / "reports" / "lean" / digest
            manifest = (folder / "manifest.json").read_bytes()
            self.assertEqual(sha(manifest), digest)
            self.assertEqual(json.loads(manifest)["dataset"], version)
            for name in ("BTC.json", "ETH.json"):
                raw = (folder / name).read_bytes()
                self.assertEqual(sha(raw), json.loads(manifest)["files"][name])
                data = json.loads(raw)
                self.assertEqual(data["engine"], "QuantConnect")
                self.assertEqual(len(data["scenarios"]), 16)
                for case in data["scenarios"]:
                    self.assertEqual(len(case["rows"]), 731)
                    self.assertEqual(case["rows"][-1]["day"], "2020-12-31")
                    self.assertEqual(case["rows"][-1]["action"], "MARK")
            self.assertFalse((root / "latest").exists())
            with patch("compare_lean.read_dataset", return_value=artificial()):
                result = compare(root, digest)
                self.assertEqual(result["status"], "MATCH")
                self.assertEqual(result["bars"], 32 * 731)
                (folder / "ETH.json").write_bytes(b"changed")
                with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                    compare(root, digest)

    def test_six_folds_same_signals_and_accounting(self):
        data = artificial(VALIDATION_END)
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data) as read):
            root, version = Path(work), "b" * 64
            digest = lean.replay(root, version, validation=True)
            result = compare(root, digest)
            read.assert_called_once_with(root / "validation", version, validation=True)
            self.assertEqual(result["status"], "MATCH", result)
            self.assertEqual(result["bars"], 36 * 1095)

    def test_high_growth_round_trips_match_the_unmodified_lean_ledger(self):
        # The previous cash calculation crossed the absolute cent limit on
        # 138 days per symbol for momentum 20 on this invented 18-day cycle.
        cycle = (200, 219, 235, 248, 254, 254, 248, 235, 219,
                 200, 181, 165, 152, 146, 146, 152, 165, 181)
        offset = (START - date(1970, 1, 1)).days
        data = artificial(VALIDATION_END)
        for series in data.values():
            for i, bar in enumerate(series):
                bar["close"] = str(cycle[(offset + i) % len(cycle)])
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data)):
            root = Path(work)
            digest = lean.replay(root, "b" * 64, validation=True)
            result = compare(root, digest)
            self.assertEqual(result["tolerance_usdt"], 0.01)
            self.assertEqual(result["bars"], 39420)
            self.assertEqual(result["differences"], 0, result)
            self.assertEqual(result["status"], "MATCH")

    def test_known_round_trip_and_blocked_entry(self):
        for volume in ("1", "0"):
            request = sample()
            request["bars"][1]["volume"] = volume
            actual = lean.invoke(request)["scenarios"][0]["rows"]
            _, rows = simulate([100, 150, 165, 330], [1, 0, 1, 0],
                               [True, volume == "1", True, True], 1, 10)
            self.assertEqual([r["action"] for r in actual],
                             ["BUY", "SELL", "MARK"] if volume == "1"
                             else ["BLOCKED", "NONE", "MARK"])
            for i, (row, observed) in enumerate(zip(rows, actual, strict=True), 1):
                expected = dict(row, day=str(START + i * DAY), signalDay=str(START + (i - 1) * DAY))
                price = float(request["bars"][i]["close"])
                self.assertEqual(differences(expected, observed, price), [])
            value = 10000 * 1.1 * 0.999 / 1.001 if volume == "1" else 10000
            self.assertAlmostEqual(actual[-1]["equity"], value, places=8)

    def test_strict_sma_boundary_and_sub_float_tick_match_lean(self):
        data = artificial()
        for b in data["BTC/USDT"]:
            b["close"] = "0.30"
        for b in data["ETH/USDT"]:
            b["close"] = "1000000.000000000000"
        data["ETH/USDT"][140]["close"] = "1000000.000000000001"
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data)):
            root = Path(work)
            replay = lean.replay(root, "b" * 64)
            result = compare(root, replay)
            self.assertEqual(result["differences"], 0, result)

    def test_forbidden_date_bad_volume_and_unknown_input(self):
        cases = [dict(sample(), url="other"), dict(sample(), mode="live")]
        bad_day = sample()
        bad_day["bars"][-1]["day"] = "2024-01-01"
        bad_volume = sample()
        bad_volume["bars"][1]["volume"] = "-1"
        for request in [*cases, bad_day, bad_volume]:
            with self.assertRaisesRegex(DataError, "LEAN_INPUT"):
                lean.invoke(request)

    def test_native_full_range_sma_rounding_remains_blocked(self):
        data = artificial()
        bars = data["BTC/USDT"]
        for bar in bars:
            bar["close"] = "9999999999999998.000000000000"
        bars[128]["close"] = "9999999999999997.999999999999"
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data)):
            root = Path(work)
            key = lean.replay(root, "d" * 64)
            result = compare(root, key)
            self.assertEqual(result["status"], "BLOCKED")
            self.assertEqual(result["first_error"], "2019-01-01")
            path = root / "reports" / "comparison" / result["digest"] / "comparison.json"
            first = json.loads(path.read_bytes())["cases"][0]["issues"][0]
            self.assertEqual(first["python"]["signal"], 1)
            self.assertEqual(first["lean"]["signal"], 0)
            self.assertTrue(first["lean"]["smaPrecisionLoss"])
            self.assertIn("smaPrecisionLoss", first["fields"])
            self.assertIn("signal", first["fields"])
            self.assertEqual(differences(first["python"], dict(first["python"], smaPrecisionLoss=True),
                                         bars[130]["close"]), ["smaPrecisionLoss"])

    def test_no_path_or_implicit_snapshot(self):
        with patch.object(lean, "read_dataset", side_effect=AssertionError):
            for version in (None, "latest", "../history", "a" * 63):
                with self.assertRaisesRegex(DataError, "INVALID_ID"):
                    lean.replay(Path("."), version)

    def test_isolate_mismatch_and_keep_original_blocked(self):
        data = artificial()
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=data),
              patch("compare_lean.read_dataset", return_value=data)):
            root = Path(work)
            digest = lean.replay(root, "b" * 64)
            from compare_lean import decisions

            def faulty(prices, family, period, validation):
                result = decisions(prices, family, period, validation)
                if family == "sma" and period == 20:
                    result[129] = 1 - result[129]
                return result

            with patch("compare_lean.decisions", faulty):
                result = compare(root, digest)
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["first_error"], "2019-01-01")
                issue = diagnose(root, result["digest"], 1, "2019-01-01")
                self.assertTrue(issue["reproduced"])
                self.assertIn("signal", issue["current_fields"])
                self.assertTrue(issue["same_build"] and issue["same_python"])
                self.assertEqual(issue["changed_modules"], [])

                # The same LEAN files can accompany a different Python build.
                reports = root / "reports" / "comparison"
                raw = (reports / result["digest"] / "comparison.json").read_bytes()
                earlier = json.loads(raw)
                earlier["python"] = "older"
                earlier["code"]["portfolio"] = "0" * 64
                original = earlier["cases"][0]["issues"][0]["python"]
                original["signal"] = bool(original["signal"])
                body = json.dumps(earlier).encode()
                folder = reports / sha(body)
                folder.mkdir()
                (folder / "comparison.json").write_bytes(body)
                checked = diagnose(root, folder.name, 1, "2019-01-01")
                self.assertTrue(checked["same_build"])
                self.assertFalse(checked["same_python"])
                self.assertEqual(checked["changed_modules"], ["portfolio"])
                self.assertFalse(checked["reproduced"])
                self.assertEqual(checked["status"], "BLOCKED")
                self.assertEqual((folder / "comparison.json").read_bytes(), body)
            replayed = diagnose(root, result["digest"], 1, "2019-01-01")
            self.assertEqual(replayed["status"], "BLOCKED")
            self.assertFalse(replayed["reproduced"])
            self.assertEqual(replayed["current_fields"], [])
            with self.assertRaisesRegex(DataError, "LEAN_CASE"):
                diagnose(root, result["digest"], 0, "2019-01-01")
