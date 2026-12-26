"""A purely synthetic case can reach human review without granting any access."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import candidate_rehearsal as case  # noqa: E402
import decision_journal  # noqa: E402
import vision  # noqa: E402


class CandidateRehearsal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        cls.root = cls.base / "проверка"
        for module, name in ((vision, "Client"), (case.dataset, "download"),
                             (case.independent_review, "record"), (decision_journal, "record")):
            cls.enterClassContext(patch.object(module, name, side_effect=AssertionError(name)))
        out = StringIO()
        with redirect_stdout(out):
            if case.main(["--destination", str(cls.root)]):
                raise AssertionError("candidate rehearsal failed")
        cls.record = json.loads(out.getvalue())

    def test_one_eligible_candidate_bound_to_both_replays_and_two_neighbours(self):
        r = self.record
        self.assertEqual((r["status"], r["candidate"]), ("PENDING_REVIEW", "BTC-momentum-60"))
        self.assertEqual(r["neighbours"], ["BTC-momentum-45", "BTC-momentum-75"])
        self.assertEqual((r["variants"], r["scenarios"], r["checkedBars"]), (36, 108, 39420))
        for key in ("accepted", "disclosureAuthorized", "holdoutRead"):
            self.assertIs(r[key], False)
        report = self.root / "reports/review" / r["protocol"] / "packet.json"
        self.assertEqual(vision.sha(report.read_bytes()), r["packet"])
        packet = json.loads(report.read_bytes())
        self.assertEqual(packet["eligible"], [r["candidate"]])
        self.assertEqual(packet["selected"]["cycles"], 39)
        self.assertIsNone(packet["independent_review"])
        self.assertIs(packet["disclosure_authorized"], False)
        self.assertFalse(case.independent_review.path_for(self.root).exists())
        evidence = case.independent_review.inspect(self.root, r["packet"], "demo")
        for key in ("protocol", "dataset", "search", "comparison", "lean", "candidate"):
            self.assertEqual(evidence[key], r[key])
        for folder in (self.root, self.root / "validation"):
            self.assertTrue(case.dataset._marked(folder))
        with self.assertRaisesRegex(vision.DataError, "DECISION_SCOPE"):
            case.independent_review.inspect(self.root, r["packet"], "research")
        with self.assertRaises(vision.DataError):
            decision_journal.refusal(self.root, r["packet"], "demo")

    def test_refuse_an_existing_destination_before_generation(self):
        err = StringIO()
        with patch.object(case, "rehearse", side_effect=AssertionError("replaced")), redirect_stderr(err):
            self.assertEqual(case.main(["--destination", str(self.root)]), 3)
        self.assertEqual(json.loads(err.getvalue()), {"error": "DEMO_DESTINATION", "scope": "demo"})

    def test_disagreement_stops_before_lean_and_removes_staging_area(self):
        dest = self.base / "disagreement"
        def generated(root, **kwargs):
            self.assertIs(kwargs["review_case"], True)
            root.mkdir()
            return {"validation": {"dataset": "x"}}
        with (patch.object(case.demo_history, "create", side_effect=generated),
              patch.object(case.search, "search", return_value="pinned"),
              patch.object(case.validation_audit, "audit", return_value={
                  "scope": "demo", "dataset": "x", "decision": "NO_CANDIDATE"}),
              patch.object(case.lean_replay, "replay", side_effect=AssertionError("called")),
              self.assertRaisesRegex(vision.DataError, "DEMO_SELECTION")):
            case.create(dest)
        self.assertFalse(dest.exists())
        self.assertFalse(list(self.base.glob(".candidate-*")))
