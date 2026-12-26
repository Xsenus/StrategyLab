import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_packet as packet
from search import FIXED, PLAN_SHA, classify, grid
from vision import DataError, encode, sha


def fixed_rows(passes):
    rows = []
    for symbol, family, period, core in grid(FIXED):
        row = dict(id=f"{symbol[:3]}-{family}-{period}", symbol=symbol,
                   family=family, period=period, core=core, edge=1 if passes else -1,
                   turnover=4, cycles=40, fills=81, wins=5, stress=1, dd=4, holdDD=5,
                   windows=[1, 1, 1, 1, 1, -1], p={"14": .02, "7": .03, "28": .04})
        row["status"], row["reasons"] = classify(row)
        rows.append(row)
    return rows


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.summary = dict(spec=FIXED, protocol=PLAN_SHA, dataset="a" * 64, rows=fixed_rows(True))
        self.engines = dict(dataset="a" * 64, mode="validation", differences=0,
                            status="MATCH", replay="c" * 64)
        self.search = self.enterContext(patch.object(packet, "search"))
        self.lean = self.enterContext(patch.object(packet, "replay", return_value="c" * 64))
        self.compare = self.enterContext(patch.object(packet, "compare"))

    def run_packet(self):
        raw = encode(self.summary)
        source = self.root / "search" / sha(raw)
        source.mkdir(parents=True, exist_ok=True)
        (source / "summary.json").write_bytes(raw)
        other = encode(self.engines)
        dest = self.root / "reports" / "comparison" / sha(other)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "comparison.json").write_bytes(other)
        self.search.return_value = sha(raw)
        self.compare.return_value = dict(digest=sha(other))
        return packet.prepare(self.root, sha(raw), sha(other))

    def test_primary_then_turnover_then_id_neighbors_ineligible(self):
        for row in self.summary["rows"]:
            if not row["core"]:
                row["edge"] = 9999
            elif row["family"] == "sma":
                row["edge"] = 3
                if row["period"] == 50:
                    row["turnover"] = 1
        result = self.run_packet()
        self.assertEqual(result["candidate"], "BTC-sma-50")
        self.assertEqual(result["status"], "PENDING_REVIEW")
        self.assertFalse(result["disclosure_authorized"])
        self.assertEqual(result, self.run_packet())
        body = (self.root / "reports" / "review" / PLAN_SHA / "packet.json").read_bytes()
        self.assertEqual(sha(body), result["packet"])
        self.assertEqual(len(json.loads(body)["eligible"]), 12)

    def test_no_candidate_is_valid_but_never_replaced(self):
        self.summary["rows"] = fixed_rows(False)
        result = self.run_packet()
        self.assertEqual(result["status"], "NO_CANDIDATE")
        self.assertIsNone(result["candidate"])
        self.assertFalse(result["disclosure_authorized"])
        self.summary["rows"] = fixed_rows(True)
        with self.assertRaisesRegex(DataError, "RELEASE_CONFLICT"):
            self.run_packet()

    def test_frozen_packet_needs_complete_evidence_for_every_variant(self):
        for row in self.summary["rows"][:2]:
            for change in (dict(cycles=548, fills=1096), dict(fills=79), dict(fills=80.0),
                           dict(p={"14": .02}), dict(p={"14": .02, "7": .03, "28": .0401}),
                           dict(windows=[1] * 5)):
                with self.subTest(change=change, core=row["core"]), patch.dict(row, change):
                    with self.assertRaisesRegex(DataError, "^REVIEW_METRICS$"):
                        self.run_packet()
        self.search.assert_not_called()

    def test_wrong_profile_or_discrepancy_blocks_before_replay(self):
        for override in (dict(mode="development"), dict(dataset="b" * 64),
                         dict(status="BLOCKED"), dict(differences=1)):
            with patch.dict(self.engines, override), self.assertRaises(DataError):
                self.run_packet()
        self.search.assert_not_called()
        self.lean.assert_not_called()
        self.assertFalse((self.root / "reports" / "review").exists())

    def test_wrong_numeric_types_fail_before_any_replay(self):
        for field in ("min", "max", "step"):
            altered = dict(FIXED, **{field: float(FIXED[field])})
            with self.subTest(field=field), patch.dict(self.summary, spec=altered), \
                    self.assertRaisesRegex(DataError, "REVIEW_PROTOCOL"):
                self.run_packet()
        for value in (False, 0.0):
            with self.subTest(value=value), patch.dict(self.engines, differences=value), \
                    self.assertRaisesRegex(DataError, "REVIEW_BLOCKED"):
                self.run_packet()
        self.search.assert_not_called()
        self.lean.assert_not_called()

    def test_incomplete_or_relabelled_grid_rejected(self):
        self.summary["rows"][0]["status"] = "REVIEW"
        with self.assertRaisesRegex(DataError, "REVIEW_CLASSIFICATION"):
            self.run_packet()
        self.summary["rows"].pop()
        with self.assertRaisesRegex(DataError, "REVIEW_GRID"):
            self.run_packet()

    def test_different_lean_release_fails_closed(self):
        self.lean.return_value = "b" * 64
        with self.assertRaisesRegex(DataError, "REVIEW_ENGINES_CHANGED"):
            self.run_packet()
        self.compare.assert_not_called()
