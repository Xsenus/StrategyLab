import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import decision_journal as journal
from lean_replay import rules_for
from search import FIXED, PLAN_SHA, protocol
from test_review_packet import fixed_rows
from vision import SYMBOLS, DataError, encode, sha


class DecisionJournal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plan = protocol()
        self.packet = dict(schema=1, protocol=PLAN_SHA, status="NO_CANDIDATE",
                           dataset="a" * 64, eligible=[], selected=None, lean="b" * 64,
                           independent_review=None, disclosure_authorized=False,
                           criteria=plan["criteria"], metric=plan["primary"], order=plan["sort"])
        self.summary = dict(spec=FIXED, protocol=PLAN_SHA, dataset="a" * 64,
                            rows=fixed_rows(False), first="2021-01-01", last="2023-12-31")
        self.check = dict(dataset="a" * 64, mode="validation", differences=0, status="MATCH",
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
                        dict(disclosure_authorized=True), dict(independent_review="owner")):
            with patch.dict(self.packet, invalid), self.assertRaisesRegex(DataError, "DECISION_BLOCKED"):
                journal.record(self.root, self.publish(), "demo")
        self.summary["rows"] = fixed_rows(True)
        with self.assertRaisesRegex(DataError, "DECISION_SELECTION"):
            journal.record(self.root, self.publish(), "demo")
        self.assertFalse(journal.path_for(self.root).exists())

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

    def test_damaged_journal_is_not_overwritten(self):
        packet = self.publish()
        journal.record(self.root, packet, "demo")
        with closing(sqlite3.connect(journal.path_for(self.root))) as db, db:
            db.execute("UPDATE refusal SET body=?", (b"{}",))
        with self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
            journal.history(self.root)
        with self.assertRaisesRegex(DataError, "DECISION_CORRUPT"):
            journal.record(self.root, packet, "demo")
