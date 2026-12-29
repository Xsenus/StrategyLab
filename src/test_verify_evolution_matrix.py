"""Verify complete matrix identities and cross-study invariants without remote data."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import evolution as lab
from search_checkpoint import compact
import verify_evolution_matrix as matrix
from vision import sha


def report(plan):
    genetic = [["ema", period] for period in range(5, 12)]
    control = [["ema", period] for period in range(10, 17)]
    folds = []
    for i in range(4):
        picks = dict(
            winner=genetic[-1], randomWinner=control[i], evaluated=7, randomEvaluated=7,
            history=[
                dict(candidates=[dict(candidate=c, source="initial") for c in genetic[:4]]),
                dict(candidates=[dict(candidate=genetic[2], source="elite")] + [
                    dict(candidate=c, source="crossover") for c in genetic[4:]
                ]),
            ],
            randomCandidates=[dict(candidate=c) for c in control],
        )
        folds.append(dict(selection=picks, result=dict(
            genetic=dict(netPct=[1, 0, 0, -1][i], stressPct=-1),
            random=dict(netPct=0, stressPct=[-2, -2, -1, 0][i]),
        )))
    return dict(plan=plan, summary=dict(genetic=dict(wins=1)), folds=folds)


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, sha(p.read_bytes()) if p.is_file() else None)
            for p in root.rglob("*")}


class MatrixTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / "local history"
        self.index = self.work / "matrix.jsonl"
        self.rows = [self.study(s, f) for s in lab.SYMBOLS for f in lab.FRAMES]
        self.assertEqual(len(self.rows), 18)
        for name in ("sync", "load", "run", "default_root"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))
        self.recalc = self.enterContext(patch.object(lab, "evaluate", side_effect=lambda _, p: report(p)))

    def study(self, symbol, frame, *, seed=7321, population=4, generations=2, snapshot=None):
        config = lab.plan(symbol, frame, snapshot or sha(symbol.encode()), seed, population, generations)
        raw = compact(config)
        base = self.root / "evolution"
        lab.publish(base / "plans" / sha(raw), {"plan.json": raw})
        result = report(config)
        data = compact(result)
        digest = sha(data)
        lab.publish(base / "studies" / digest, {"report.json": data})
        return dict(symbol=symbol, frame=frame, digest=digest, summary=result["summary"])

    def invoke(self, *, index=None, pin=None, error=None, calls=0):
        raw = self.lines() if index is None else index
        self.index.write_bytes(raw)
        before = snapshot(self.work)
        self.recalc.reset_mock()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = matrix.main(["--root", str(self.root), str(self.index), pin or sha(raw)])
        self.assertEqual(snapshot(self.work), before)
        self.assertEqual(self.recalc.call_count, calls if error else 18)
        if error:
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertEqual(err.getvalue().strip(), "MATRIX_FAILED " + error)
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = json.loads(out.getvalue())
        self.assertEqual(result["indexSha256"], sha(raw))
        return result

    def lines(self):
        return b"\r\n".join(compact(row) for row in self.rows) + b"\r\n"

    def test_complete_replay_counts_fresh_evaluations_and_matches_within_quarters(self):
        result = self.invoke()
        self.assertEqual(result["status"], "MATRIX_VERIFIED")
        self.assertFalse(result["accepted"])
        self.assertEqual((result["verifiedStudies"], result["pairedQuarters"]), (18, 72))
        self.assertEqual((result["evaluationsPerArm"], result["sharedCandidates"]), (504, 144))
        self.assertEqual(result["sameWinner"], 18)
        self.assertEqual(result["geneticVsRandom"], dict(
            netPct=dict(wins=18, losses=18, ties=36),
            stressPct=dict(wins=36, losses=18, ties=18),
        ))
        self.assertEqual([x["digest"] for x in result["studies"]], [x["digest"] for x in self.rows])

    def test_powershell_encodings_and_reordered_input_use_canonical_market_order(self):
        self.rows.reverse()
        for encoding in ("utf-8-sig", "utf-16"):
            result = self.invoke(index=self.lines().decode().encode(encoding))
            self.assertEqual(result["studies"][0]["digest"], self.rows[-1]["digest"])

    def test_empty_short_and_appended_files_fail_before_replay(self):
        for raw in (b"", self.lines().split(b"\n", 1)[1], self.lines() + self.lines()):
            self.invoke(index=raw, error="INDEX_COUNT")

    def test_index_requires_a_separate_digest_and_bounded_input(self):
        self.invoke(pin="b" * 64, error="INDEX_DIGEST")
        self.invoke(pin="INVALID", error="INVALID_INPUT")
        self.invoke(index=b" " * (matrix.INDEX_LIMIT + 1), error="INVALID_INPUT")

    def test_duplicated_fields_and_unrecognized_labels_are_not_accepted(self):
        self.invoke(index=self.lines().replace(b'{"wins":1}', b'{"wins":2,"wins":1}', 1),
                    error="DUPLICATE_FIELD")
        self.rows[-1]["symbol"] = "private-path"
        self.invoke(error="UNKNOWN_CELL")
        self.rows[-1]["extra"] = 1
        self.invoke(error="INDEX_FIELDS")

    def test_duplicated_study_and_repeated_market_cell(self):
        last = self.rows[-1].copy()
        self.rows[-1]["digest"] = self.rows[0]["digest"]
        self.invoke(error="DUPLICATE_ENTRY ADA/USDT 1d")
        self.rows[-1] = dict(last, symbol="BTC/USDT")
        self.invoke(error="DUPLICATE_ENTRY BTC/USDT 1d")

    def test_swapped_digests_cannot_change_cell_identity(self):
        a, b = self.rows[:2]
        a["digest"], b["digest"] = b["digest"], a["digest"]
        self.invoke(error="PLAN_MISMATCH BTC/USDT 1h")

    def test_rewritten_summary_with_fresh_index_pin_is_rejected(self):
        self.rows[-1]["summary"]["genetic"]["wins"] = True
        self.invoke(error="SUMMARY_MISMATCH ADA/USDT 1d")

    def test_last_study_must_share_seed_population_and_generations(self):
        for change in (dict(seed=7), dict(population=5), dict(generations=3)):
            self.rows[-1] = self.study("ADA/USDT", "1d", **change)
            self.invoke(error="SETTINGS_MISMATCH ADA/USDT 1d")

    def test_all_intervals_of_a_symbol_share_one_snapshot(self):
        self.rows[-1] = self.study("ADA/USDT", "1d", snapshot="a" * 64)
        self.invoke(error="SNAPSHOT_MISMATCH ADA/USDT 1d")

    def test_damaged_last_report_fails_before_first_recalculation(self):
        path = self.root / "evolution" / "studies" / self.rows[-1]["digest"] / "report.json"
        path.write_bytes(b"{}")
        self.invoke(error="REPORT_INVALID ADA/USDT 1d")

    def test_missing_or_changed_last_plan_fails_before_first_recalculation(self):
        folder = self.root / "evolution"
        data = (folder / "studies" / self.rows[-1]["digest"] / "report.json").read_bytes()
        plan = compact(json.loads(data)["plan"])
        path = folder / "plans" / sha(plan) / "plan.json"
        path.unlink()
        self.invoke(error="PLAN_INVALID ADA/USDT 1d")
        for changed in (plan + b"\n", b"x" * 4097):
            path.write_bytes(changed)
            self.invoke(error="PLAN_INVALID ADA/USDT 1d")

    def test_last_replay_mismatch_never_prints_partial_totals(self):
        def changed(_, plan):
            value = report(plan)
            if plan["symbol"] == "ADA/USDT" and plan["frame"] == "1d":
                value["folds"][0]["result"]["genetic"]["netPct"] += 1
            return value

        self.recalc.side_effect = changed
        self.invoke(error="REPLAY_FAILED ADA/USDT 1d", calls=18)

    def test_declared_budget_must_match_unique_candidates_in_each_arm(self):
        for arm in ("history", "randomCandidates"):
            picks = report({})["folds"][0]["selection"]
            candidates = picks[arm][0]["candidates"] if arm == "history" else picks[arm]
            candidates[1] = candidates[0]
            with self.assertRaisesRegex(matrix.MatrixError, "UNEQUAL_BUDGET"):
                matrix.shared_candidates(picks, 7)


if __name__ == "__main__":
    unittest.main()
