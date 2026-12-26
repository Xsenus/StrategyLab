import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import decision_journal as journal
from lean_replay import rules_for
from search import FIXED, PLAN_SHA, folds, protocol
from test_review_packet import fixed_rows
from vision import DAY, SYMBOLS, DataError, encode, sha


class DecisionFixture:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plan = protocol()
        self.packet = dict(schema=1, protocol=PLAN_SHA, status="NO_CANDIDATE",
                           dataset="a" * 64, eligible=[], selected=None, lean="b" * 64,
                           independent_review=None, disclosure_authorized=False,
                           criteria=plan["criteria"], metric=plan["primary"], order=plan["sort"])
        self.summary = dict(spec=FIXED.copy(), protocol=PLAN_SHA, dataset="a" * 64,
                            fingerprint="c" * 64, bootstrap="d" * 64, days=1095, capital=10000.0,
                            windows=[[str(a), str(b), str(c - DAY)] for a, b, c in folds()],
                            rows=fixed_rows(False), first="2021-01-01", last="2023-12-31")
        self.check = dict(dataset="a" * 64, mode="validation", differences=0, status="MATCH",
                          first_error=None, tolerance_usdt=0.01,
                          replay="b" * 64, scenarios=36, bars=39420,
                          cases=[dict(symbol=s, rule=r, bars=1095, issues=[])
                                 for s in SYMBOLS for r in rules_for(s, True)])

    def publish(self, edit_file=None, old=None, new=None):
        def artifact(name, obj):
            body = encode(obj)
            if name == edit_file:
                self.assertIn(old, body)
                return body.replace(old, new, 1)
            return body

        for key, base, obj, name in (
            ("search", "search", self.summary, "summary.json"),
            ("comparison", "reports/comparison", self.check, "comparison.json")
        ):
            body = artifact(name, obj)
            self.packet[key] = sha(body)
            path = self.root / base / sha(body)
            path.mkdir(parents=True, exist_ok=True)
            (path / name).write_bytes(body)
        folder = self.root / "reports" / "review" / PLAN_SHA
        folder.mkdir(parents=True, exist_ok=True)
        body = artifact("packet.json", self.packet)
        (folder / "packet.json").write_bytes(body)
        return sha(body)


class DecisionJournal(DecisionFixture, unittest.TestCase):
    def test_copied_demo_report_without_marker_cannot_be_recorded_as_research(self):
        self.summary["source"] = "DEMO · StrategyLab"
        packet = self.publish()
        with self.assertRaisesRegex(journal.DataError, "DECISION_SCOPE"):
            journal.record(self.root, packet, "research")
        self.assertEqual(journal.record(self.root, packet, "demo")["scope"], "demo")

    def test_marked_data_can_only_be_recorded_as_demo(self):
        packet = self.publish()
        (self.root / "SYNTHETIC-DEMO.txt").touch()
        with patch.object(journal.sqlite3, "connect", side_effect=AssertionError("opened journal")), \
                self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            journal.record(self.root, packet, "research")
        self.assertFalse(journal.path_for(self.root).exists())
        saved = journal.record(self.root, packet, "demo")
        self.assertEqual(journal.history(self.root), [saved])

    def test_research_history_rechecks_marker_without_changing_decision(self):
        packet = self.publish()
        saved = journal.record(self.root, packet, "research")
        path = journal.path_for(self.root)
        before = path.read_bytes()
        (self.root / "SYNTHETIC-DEMO.txt").touch()
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(journal.main(["--root", str(self.root), "history"]), 3)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue()), {"error": "DECISION_SCOPE"})
        with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            journal.verify(self.root, packet, "research", saved["receipt"])
        self.assertEqual(path.read_bytes(), before)

    def test_unreadable_marker_metadata_is_not_absence(self):
        packet = self.publish()
        with patch.object(Path, "lstat", side_effect=PermissionError), \
                self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            journal.record(self.root, packet, "research")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_dangling_marker_cannot_be_ignored(self):
        packet = self.publish()
        marker = self.root / "SYNTHETIC-DEMO.txt"
        try:
            marker.symlink_to("missing-note")
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating symlinks requires a Windows privilege")
            raise
        for scope in ("research", "demo"):
            with self.subTest(scope=scope), self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
                journal.record(self.root, packet, scope)
        self.assertFalse(journal.path_for(self.root).exists())

    def test_only_metadata_concurrent_idempotent_and_no_reclassification(self):
        self.assertEqual(journal.history(self.root), [])
        packet = self.publish()
        with patch("dataset.read_dataset", side_effect=AssertionError("prices")), \
                ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: journal.record(self.root, packet, "demo"), range(4)))
        self.assertEqual(journal.history(self.root), [rows[0]])
        self.assertEqual(rows, [rows[0]] * 4)
        self.assertEqual(len(rows[0]["rejected"]), 12)
        self.assertTrue(all(r["reasons"] for r in rows[0]["rejected"]))
        self.assertFalse(rows[0]["holdout_read_by_this_decision"])
        self.assertFalse(rows[0]["disclosure_authorized"])
        with self.assertRaisesRegex(DataError, "DECISION_CONFLICT"):
            journal.record(self.root, packet, "research")

    def test_packet_cannot_authorize_or_hide_an_eligible_rule(self):
        for invalid in (dict(status="PENDING_REVIEW"), dict(eligible=["BTC-sma-20"]),
                        dict(disclosure_authorized=True), dict(independent_review="owner"),
                        dict(disclosureAuthorized=True), dict(extra=None)):
            with patch.dict(self.packet, invalid), self.assertRaisesRegex(DataError, "DECISION_BLOCKED"):
                journal.record(self.root, self.publish(), "demo")
        self.summary["rows"] = fixed_rows(True)
        with self.assertRaisesRegex(DataError, "DECISION_SELECTION"):
            journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_reissued_pins_cannot_change_the_validation_period_or_mode(self):
        windows = self.summary["windows"]
        for target, changes in (
            (self.summary, dict(days=1)), (self.summary, dict(days=1095.0)),
            (self.summary, dict(capital=1)), (self.summary, dict(last="2024-01-01")),
            (self.summary, dict(windows=windows[1:])),
            (self.summary, dict(windows=[*windows[:-1], [*windows[-1][:2], "2024-01-01"]])),
            (self.summary, dict(windows=windows[::-1])), (self.summary, dict(research=None)),
            (self.summary["rows"][0], dict(proposal=None)), (self.summary["rows"][1], dict(critic={})),
        ):
            with self.subTest(change=changes), patch.dict(target, changes), \
                    self.assertRaisesRegex(DataError, "DECISION_SELECTION"):
                journal.record(self.root, self.publish(), "demo")
        for field in ("bootstrap", "fingerprint"):
            with self.subTest(field=field), patch.dict(self.summary, {field: "bad"}), \
                    self.assertRaisesRegex(DataError, "INVALID_ID"):
                journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_match_requires_null_first_error_and_exact_cent_tolerance(self):
        for field, value in (("first_error", "2023-01-03"), ("first_error", False),
                             ("tolerance_usdt", 1000), ("tolerance_usdt", "0.01"),
                             ("tolerance_usdt", 0.009)):
            with self.subTest(field=field, value=value), patch.dict(self.check, {field: value}), \
                    self.assertRaisesRegex(DataError, "DECISION_COMPARISON"):
                journal.record(self.root, self.publish(), "demo")
        for field in ("first_error", "tolerance_usdt"):
            with self.subTest(missing=field), patch.dict(self.check), \
                    self.assertRaisesRegex(DataError, "DECISION_COMPARISON"):
                del self.check[field]
                journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_historical_build_metadata_is_not_recalculated_on_replay(self):
        self.check.update(code={"search": "e" * 64}, python="3.11.1")
        self.summary.update(capital=10000, source="Binance Vision · CC BY-NC-SA 4.0")
        packet = self.publish()
        saved = journal.record(self.root, packet, "research")
        self.assertEqual(journal.verify(self.root, packet, "research", saved["receipt"])["status"], "VERIFIED")

    def test_unverified_files_and_repeated_case_cannot_decide(self):
        self.publish()
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            journal.record(self.root, "0" * 64, "demo")
        self.check["cases"][1] = self.check["cases"][0]
        with self.assertRaisesRegex(DataError, "DECISION_COMPARISON"):
            journal.record(self.root, self.publish(), "demo")
        self.assertEqual(journal.history(self.root), [])

    def test_packet_schema_must_be_an_exact_integer(self):
        for value in (True, 1.0, "1", 999, None):
            with self.subTest(value=value), patch.dict(self.packet, schema=value):
                with self.assertRaisesRegex(DataError, "DECISION_BLOCKED"):
                    journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_criteria_preserve_number_and_boolean_types(self):
        for change in (dict(positive_excess=1), dict(min_cycles=30.0)):
            with self.subTest(change=change), patch.dict(self.packet["criteria"], change):
                with self.assertRaisesRegex(DataError, "DECISION_BLOCKED"):
                    journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

    def test_duplicate_keys_block_rehashed_inputs_before_opening_journal(self):
        for name, old, new in (
            ("packet.json", b'"schema": 1', b'"schema":999,"schema":1'),
            ("packet.json", b'"schema": 1', b'"schema":1,"schema":999'),
            ("packet.json", b'"schema": 1', b'"sch\\u0065ma":1,"schema":1'),
            ("packet.json", b'"min_cycles": 30', b'"min_cycles":0,"min_cycles":30'),
            ("summary.json", b'"cycles": 40', b'"cycles":0,"cycles":40'),
            ("comparison.json", b'"issues": []', b'"issues":["error"],"issues":[]'),
        ):
            with self.subTest(name=name, new=new):
                packet = self.publish(name, old, new)
                with self.assertRaisesRegex(DataError, "DECISION_INVALID"):
                    journal.record(self.root, packet, "demo")
                self.assertFalse(journal.path_for(self.root).exists())

    def test_rehashed_but_incomplete_journal_entries_are_not_decisions(self):
        packet = self.publish()
        entry = journal.record(self.root, packet, "demo")
        del entry["receipt"]
        rejected = entry["rejected"]
        invalid = [{k: v for k, v in entry.items() if k != missing} for missing in entry]
        for update in (dict(schema=True), dict(schema=1.0), dict(schema=999), dict(extra=1),
                       dict(dataset="bad"), dict(lean=""), dict(recorded_utc="2026-03-01"),
                       dict(recorded_utc="2026-03-01T10:00:00+07:00"), dict(scope="unapproved"),
                       dict(disclosure_authorized=0), dict(holdout_read_by_this_decision=0),
                       dict(rejected=rejected[:1] * 12), dict(rejected=rejected[1:]),
                       dict(rejected=[dict(rejected[0], reasons=[" "])] + rejected[1:]),
                       dict(rejected=[dict(rejected[0], status="REVIEW")] + rejected[1:])):
            invalid.append({**entry, **update})
        for index, value in enumerate(invalid):
            body = encode(value)
            with closing(sqlite3.connect(journal.path_for(self.root))) as db, db:
                db.execute("UPDATE refusal SET body=?,digest=?", (body, sha(body)))
            with self.subTest(index=index), self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
                journal.history(self.root)
        with self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
            journal.record(self.root, packet, "demo")

    def test_exact_grid_and_case_tokens_required_even_after_rehash(self):
        for target, key, value, code in (
            (self.summary["spec"], "min", 20.0, "DECISION_SELECTION"),
            (self.summary["spec"], "max", 120.0, "DECISION_SELECTION"),
            (self.summary["spec"], "step", 10.0, "DECISION_SELECTION"),
            (self.summary["rows"][0], "core", 0, "REVIEW_GRID"),
            (self.summary["rows"][1], "core", 1, "REVIEW_GRID"),
            (self.check["cases"][-1], "bars", 1095.0, "DECISION_COMPARISON"),
            (self.check["cases"][0]["rule"], "bps", 10.0, "DECISION_COMPARISON"),
            (self.check["cases"][0]["rule"], "period", 15.0, "DECISION_COMPARISON"),
        ):
            self.assertEqual(target[key], value)
            self.assertIsNot(type(target[key]), type(value))
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}):
                with self.assertRaisesRegex(DataError, code):
                    journal.record(self.root, self.publish(), "demo")
                self.assertFalse(journal.path_for(self.root).exists())

    def test_numeric_fields_cannot_substitute_bools_or_fractional_counts(self):
        for update in (dict(wins=5.0), dict(cycles=40.0), dict(edge=False), dict(stress=True),
                       dict(turnover=False), dict(dd=False), dict(holdDD=True), dict(p={"14": True}),
                       dict(windows=[1, 1, 1, 1, 1, False]), dict(windows=[1.0] * 6),
                       dict(turnover=-1), dict(edge=float("inf")), dict(p={"14": 0})):
            for row in self.summary["rows"][:2]:
                with self.subTest(core=row["core"], **update), patch.dict(row, update):
                    with self.assertRaisesRegex(DataError, "REVIEW_METRICS"):
                        journal.record(self.root, self.publish(), "demo")
                    self.assertFalse(journal.path_for(self.root).exists())

    def test_verify_cli_reads_only_pinned_metadata_and_journal(self):
        packet = self.publish()
        saved = journal.record(self.root, packet, "demo")
        args = ["--root", str(self.root), "verify", "--scope", "demo",
                "--packet", packet, "--receipt", saved["receipt"]]

        def inventory():
            return {p.relative_to(self.root): (p.stat().st_mtime_ns, sha(p.read_bytes()))
                    for p in self.root.rglob("*") if p.is_file()}

        before = inventory()
        with patch("dataset.read_dataset", side_effect=AssertionError("prices")), \
                patch.object(journal, "record", side_effect=AssertionError("write")), \
                patch.object(journal.sqlite3, "connect", wraps=sqlite3.connect) as opening, \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(journal.main(args), 0)
        opening.assert_called_once()
        self.assertTrue(opening.call_args.args[0].endswith("?mode=ro"))
        self.assertEqual(json.loads(out.getvalue()), dict(saved, status="VERIFIED", checked_rules=12))
        self.assertEqual(inventory(), before)

    def test_verify_never_creates_or_repopulates_a_journal(self):
        packet = self.publish()
        path = journal.path_for(self.root)
        with self.assertRaisesRegex(DataError, "DECISION_MISSING"):
            journal.verify(self.root, packet, "demo", "0" * 64)
        self.assertFalse(path.exists())
        saved = journal.record(self.root, packet, "demo")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM refusal")
        with self.assertRaisesRegex(DataError, "DECISION_MISSING"):
            journal.verify(self.root, packet, "demo", saved["receipt"])
        self.assertEqual(journal.history(self.root), [])

    def test_verify_rejects_rewritten_reasons_even_with_new_local_receipt(self):
        packet = self.publish()
        entry = journal.record(self.root, packet, "demo")
        pinned = entry.pop("receipt")
        entry["rejected"][0]["reasons"] = ["changed locally"]
        body = encode(entry)
        path = journal.path_for(self.root)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE refusal SET body=?, digest=?", (body, sha(body)))
        before = path.read_bytes()
        for receipt, code in ((pinned, "DECISION_RECEIPT"), (sha(body), "DECISION_REPLAY")):
            with self.subTest(code=code), self.assertRaisesRegex(DataError, code):
                journal.verify(self.root, packet, "demo", receipt)
        self.assertEqual(path.read_bytes(), before)

    def test_verify_rejects_wrong_scope_packet_and_timestamp(self):
        packet = self.publish()
        entry = journal.record(self.root, packet, "demo")
        receipt = entry.pop("receipt")
        for key, scope in ((packet, "research"), ("0" * 64, "demo")):
            with self.assertRaisesRegex(DataError, "DECISION_CONFLICT"):
                journal.verify(self.root, key, scope, receipt)
        body = encode(dict(entry, recorded_utc="2020-01-01T00:00:00+00:00"))
        with closing(sqlite3.connect(journal.path_for(self.root))) as db, db:
            db.execute("UPDATE refusal SET body=?, digest=?", (body, sha(body)))
        with self.assertRaisesRegex(DataError, "DECISION_RECEIPT"):
            journal.verify(self.root, packet, "demo", receipt)

    def test_verify_cli_refuses_each_changed_input_without_repair(self):
        packet = self.publish()
        saved = journal.record(self.root, packet, "demo")
        args = ["--root", str(self.root), "verify", "--scope", "demo",
                "--packet", packet, "--receipt", saved["receipt"]]
        files = list(self.root.rglob("*.json"))
        self.assertEqual(len(files), 3)
        for path in files:
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.subTest(file=path.name), redirect_stderr(StringIO()) as err, \
                    redirect_stdout(StringIO()) as out:
                self.assertEqual(journal.main(args), 3)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("DIGEST_MISMATCH", json.loads(err.getvalue())["error"])
                self.assertEqual(path.read_bytes(), original + b" ")
            path.write_bytes(original)
        self.assertEqual(journal.history(self.root), [saved])

    def test_damaged_journal_is_not_overwritten(self):
        packet = self.publish()
        journal.record(self.root, packet, "demo")
        with closing(sqlite3.connect(journal.path_for(self.root))) as db, db:
            db.execute("UPDATE refusal SET body=?", (b"{}",))
        with self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
            journal.history(self.root)
        with self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
            journal.record(self.root, packet, "demo")
