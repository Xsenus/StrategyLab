"""A real offline search and a one-use fictional window. No live sources or owner decision."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import selection_rehearsal as case  # noqa: E402
import vision  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402


def records(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return (db.execute("SELECT * FROM frozen").fetchall(),
                db.execute("SELECT attempt,event FROM receipt ORDER BY seq").fetchall())


class SelectionRehearsal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.enterClassContext(patch.object(case.dataset, "download", side_effect=AssertionError("download")))
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = cls.base / "отбор DEMO"
        cls.before = []
        prepare = case.demo_history.prepare_profile

        def observe(root, validation, **options):
            # Read from a separate connection before generating even the first validation ZIP.
            if validation:
                selection = (root.parent / "selection.json").read_bytes()
                cls.before.append((selection, records(root.parent / "gate.sqlite3")))
            return prepare(root, validation, **options)

        out = io.StringIO()
        with patch.object(case.demo_history, "prepare_profile", observe), redirect_stdout(out):
            if case.main(["--destination", str(cls.root)]):
                raise AssertionError("Selection rehearsal failed")
        cls.result = json.loads(out.getvalue())
        cls.pin = cls.result["sha256"]

    def test_reservation_and_six_scores_precede_the_only_validation_profile(self):
        choice = self.result["development"]
        raw = (self.root / "selection.json").read_bytes()
        self.assertEqual(self.result["selectionSha256"], sha(raw))
        self.assertEqual(raw, encode(choice))
        rows = choice["rows"]
        self.assertEqual({row["id"] for row in rows}, {
            "BTC-sma-20", "BTC-sma-50", "BTC-sma-100",
            "BTC-momentum-20", "BTC-momentum-60", "BTC-momentum-120"})
        self.assertEqual(len({row["search"] for row in rows}), 6)
        self.assertEqual([r["edge"] for r in rows], sorted((r["edge"] for r in rows), reverse=True))
        self.assertEqual(choice["winner"], rows[0]["id"])
        self.assertEqual(choice["winner"], "BTC-sma-20")
        self.assertAlmostEqual(rows[0]["edge"], 21.96810784)
        frozen = (case.mock.WINDOW, choice["winner"], case.search.PLAN_SHA, sha(raw))
        self.assertEqual(self.before, [(raw, ([frozen], [("first", "POSSIBLY_DISCLOSED")]))])
        self.assertEqual(records(self.root / "gate.sqlite3"), ([frozen], [
            ("first", "POSSIBLY_DISCLOSED"), ("first", "COMPLETED"), ("retry", "ALREADY_CONSUMED")]))

    def test_original_winner_is_rejected_by_the_protocol_on_independent_artificial_candles(self):
        r = self.result
        self.assertEqual((r["status"], r["scope"]), ("DEMO_REJECTED", "demo"))
        self.assertEqual((r["gate"]["first"], r["gate"]["retry"]), ("COMPLETED", "ALREADY_CONSUMED"))
        for field in ("holdoutRead", "disclosureAuthorized", "accepted"):
            self.assertIs(r[field], False)
        self.assertEqual(r["audit"]["decision"], "NO_CANDIDATE")
        self.assertEqual((r["audit"]["variants"], r["audit"]["scenarios"]), (36, 108))
        tested = r["tested"]
        self.assertEqual(tested["id"], r["development"]["winner"])
        self.assertEqual((tested["status"], tested["cycles"], tested["wins"]), ("REJECTED", 38, 0))
        self.assertAlmostEqual(tested["edge"], -42.74013894)
        self.assertIn("Нет преимущества над удержанием", tested["reasons"])
        for validation, data in ((False, r["development"]), (True, r["audit"])):
            root = self.root / "validation" if validation else self.root
            series = case.dataset.read_dataset(root, data["dataset"], validation=validation)
            self.assertIs(series.demo, True)
            for bars in series.values():
                self.assertEqual(bars[-1]["day_utc"], "2023-12-31" if validation else "2020-12-31")
                self.assertEqual([int(row["close"]) for row in bars], [
                    100 + (i % 29 if validation else min(i % 65, 64 - i % 65)) for i in range(len(bars))])

    def test_retry_refused_with_only_the_consumed_journal_and_no_selection_or_snapshot(self):
        root = self.base / "retry"
        root.mkdir()
        shutil.copyfile(self.root / "gate.sqlite3", root / "gate.sqlite3")
        gate = self.result["gate"]
        frozen = case.mock.Freeze(gate["candidate"], gate["protocol"], gate["snapshot"])
        self.assertEqual(case.attempt(root, frozen, "third"), {"status": "ALREADY_CONSUMED"})
        self.assertEqual([p.name for p in root.iterdir()], ["gate.sqlite3"])
        self.assertEqual(records(root / "gate.sqlite3")[1][-1], ("third", "ALREADY_CONSUMED"))

    def test_read_only_after_transfer_without_reopening_or_recalculating(self):
        root = shutil.copytree(self.root, self.base / "перенос")

        def hashes():
            return {p.relative_to(root): sha(p.read_bytes()) for p in root.rglob("*") if p.is_file()}

        before = hashes()
        with (patch.object(case.mock, "reservation", side_effect=AssertionError),
              patch.object(case.search, "search", side_effect=AssertionError),
              patch.object(case.demo_history, "prepare_profile", side_effect=AssertionError),
              patch.object(case.validation_audit, "audit", side_effect=AssertionError)):
            self.assertEqual(case.verify(root, self.pin), self.result)
        self.assertEqual(before, hashes())
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            case.verify(root, "0" * 64)

    def test_damaged_inputs_fail_even_for_unselected_rules(self):
        losing = self.result["development"]["rows"][-1]
        develop = self.root / "search" / losing["search"]
        validation = self.root / "search" / self.result["audit"]["digest"]
        for path in (self.root / "selection.json", self.root / "gate.sqlite3",
                     develop / "summary.json", develop / (losing["id"] + ".json"),
                     validation / "bootstrap.json", validation / "ETH-momentum-120.json",
                     next((self.root / "snapshots").glob("*/bars.csv")),
                     next((self.root / "validation/archives").glob("*/*.zip"))):
            raw = path.read_bytes()
            try:
                path.write_bytes(raw + b"!")
                with self.subTest(path=path.name), self.assertRaises(DataError):
                    case.verify(self.root, self.pin)
            finally:
                path.write_bytes(raw)

    def test_reissued_receipt_must_match_the_recorded_result_and_event_log(self):
        target = self.root / "rehearsal.json"
        original = target.read_bytes()
        for group, changes in (("tested", dict(status="REVIEW")), ("gate", dict(retry="COMPLETED")),
                               ("audit", dict(selected="BTC-sma-20")), ("development", dict(winner="other"))):
            data = json.loads(original)
            data[group].update(changes)
            raw = encode(data)
            try:
                target.write_bytes(raw)
                with self.subTest(group=group), self.assertRaises(DataError):
                    case.verify(self.root, sha(raw))
            finally:
                target.write_bytes(original)

    def test_sidecar_and_rehashed_sqlite_changes_are_rejected(self):
        for suffix in ("-wal", "-shm", "-journal"):
            path = self.root / ("gate.sqlite3" + suffix)
            try:
                path.touch()
                with self.subTest(suffix=suffix), self.assertRaisesRegex(DataError, "DEMO_JOURNAL"):
                    case.verify(self.root, self.pin)
            finally:
                path.unlink()
        root = self.base / "changed"
        root.mkdir()
        path = root / "gate.sqlite3"
        shutil.copyfile(self.root / path.name, path)
        shutil.copyfile(self.root / "selection.json", root / "selection.json")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM receipt WHERE seq=3")
        data = deepcopy(self.result)
        del data["sha256"]
        data["gate"]["journalSha256"] = sha(path.read_bytes())
        data["gate"]["events"].pop()
        body = encode(data)
        (root / "rehearsal.json").write_bytes(body)
        with self.assertRaisesRegex(DataError, "DEMO_JOURNAL"):
            case.verify(root, sha(body))

    def test_extra_trial_and_hardlinked_journal_do_not_verify(self):
        extra = self.root / "search" / ("a" * 64)
        extra.mkdir()
        try:
            with self.assertRaisesRegex(DataError, "DEMO_SERIES"):
                case.verify(self.root, self.pin)
        finally:
            extra.rmdir()
        alias = self.base / "journal-link"
        try:
            alias.hardlink_to(self.root / "gate.sqlite3")
        except (NotImplementedError, OSError):
            self.skipTest("Volume does not support hard links")
        try:
            with self.assertRaisesRegex(DataError, "BUNDLE_PATH"):
                case.verify(self.root, self.pin)
        finally:
            alias.unlink()

    def test_refuse_existing_destination_and_publish_nothing_on_corrupted_freeze(self):
        with self.assertRaisesRegex(DataError, "DEMO_DESTINATION"):
            case.create(self.root)
        destination = self.base / "failed"
        prepare = case.mock.prepare

        def corrupt(path, frozen):
            prepare(path, frozen)
            (path.parent / "selection.json").write_bytes(b"{}")

        err = io.StringIO()
        with patch.object(case.mock, "prepare", corrupt), redirect_stderr(err):
            self.assertEqual(case.main(["--destination", str(destination)]), 3)
        self.assertEqual(json.loads(err.getvalue()), dict(error="DIGEST_MISMATCH", scope="demo"))
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.base.glob(".selection-*")))
