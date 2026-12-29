"""Offline intraday matrix checks. Only the numerical study itself is stubbed."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import intraday as lab
import intraday_market as market
from search_checkpoint import compact
from test_verify_evolution_matrix import snapshot
import verify_intraday_matrix as matrix
from vision import encode, sha


def report(plan):
    def candidate(period, source="initial"):
        return dict(candidate=["ema", period, "all"], source=source)

    # Two islands, four individuals and two generations. Elites are retained.
    population = [candidate(i) for i in range(5, 13)]
    children = [candidate(5, "elite"), candidate(9, "elite")] + [candidate(i) for i in range(13, 19)]
    folds = []
    for i, month in enumerate(("2020-10", "2020-11", "2020-12")):
        mode = "all" if i == 0 else "up"
        selection = dict(
            winner=["ema", 5, mode], evaluated=14, randomEvaluated=14,
            history=[dict(candidates=population), dict(candidates=children)],
            randomCandidates=[candidate(p) for p in range(15, 29)],
        )
        folds.append(dict(month=month, selection=selection, results=dict(
            genetic=dict(netPct=[2, 1, 0][i], stressPct=[1, 0, -1][i]),
            random=dict(netPct=1, stressPct=0),
            unfiltered=dict(netPct=2, stressPct=1),
            hold=dict(netPct=0, stressPct=-1),
        )))
    return dict(plan=plan, folds=folds)


class IntradayMatrixTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / "local history"
        self.folder = self.root / "intraday"
        self.index = self.work / "series.json"
        self.short = self.release("2020-07")
        self.long = self.release("2020-02")
        self.ids = {frame: self.study(frame) for frame in lab.FRAMES}
        self.calc = self.enterContext(patch.object(lab, "evaluate", side_effect=lambda _, p: report(p)))
        for module, name in ((lab, "sync"), (lab, "run"), (market, "_get")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))

    def release(self, start, *, change=None):
        pages, files = [], {}
        for month in market.months("BTC/USDT", start, "2020-12"):
            name = f"BTCUSDT-5m-{month}.zip"
            raw = (month + (" amended" if month == change else "")).encode()
            proof = f"{sha(raw)}  {name}\n".encode()
            files[name] = raw
            files[name + ".CHECKSUM"] = proof
            pages.append(dict(sha256=sha(raw), proof_sha256=sha(proof)))
        data = encode(dict(symbol="BTC/USDT", start=start, end="2020-12", pages=pages))
        files["manifest.json"] = data
        lab.publish(self.folder / "markets" / sha(data), files)
        return sha(data)

    def study(self, frame, *, release=None, modify=None, **options):
        config = dict(symbol="BTC/USDT", through="2020-12", frame=frame, seed=7,
                      snapshot=release or (self.long if frame == "1d" else self.short),
                      population=4, islands=2, generations=2)
        plan = lab.plan(**dict(config, **options))
        data = compact(plan)
        lab.publish(self.folder / "plans" / sha(data), {"plan.json": data})
        result = report(plan)
        if modify:
            modify(result)
        raw = compact(result)
        lab.publish(self.folder / "studies" / sha(raw), {"report.json": raw})
        return sha(raw)

    def invoke(self, *, raw=None, pin=None, error=None, calls=0):
        raw = compact(self.ids) if raw is None else raw
        self.index.write_bytes(raw)
        before = snapshot(self.work)
        self.calc.reset_mock()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = matrix.main(["--root", str(self.root), str(self.index), pin or sha(raw)])
        self.assertEqual(snapshot(self.work), before)
        self.assertEqual(self.calc.call_count, calls if error else 6)
        if error:
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertEqual(err.getvalue().strip(), "INTRADAY_MATRIX_FAILED " + error)
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = json.loads(out.getvalue())
        self.assertEqual(result["indexSha256"], sha(raw))
        return result

    def test_orders_all_frames_and_counts_fresh_attempts_and_comparisons(self):
        result = self.invoke(raw=json.dumps(dict(reversed(self.ids.items()))).encode("utf-16"))
        self.assertEqual(result["status"], "INTRADAY_MATRIX_VERIFIED")
        self.assertFalse(result["accepted"])
        self.assertEqual([s["frame"] for s in result["studies"]], list(lab.FRAMES))
        self.assertEqual([s["digest"] for s in result["studies"]], list(self.ids.values()))
        self.assertEqual((result["verifiedStudies"], result["pairedWindows"]), (6, 18))
        self.assertEqual((result["evaluationsPerArm"], result["sharedCandidates"]), (252, 72))
        self.assertEqual(result["filteredWinners"], 12)
        self.assertEqual(result["testMonths"], ["2020-10", "2020-11", "2020-12"])
        scores = result["geneticVs"]
        for field in ("netPct", "stressPct"):
            self.assertEqual(scores["random"][field], dict(wins=6, ties=6, losses=6))
            self.assertEqual(scores["unfiltered"][field], dict(wins=0, ties=6, losses=12))
            self.assertEqual(result["filteredVsUnfiltered"][field], dict(wins=0, ties=0, losses=12))
            self.assertEqual(scores["hold"][field], dict(wins=12, ties=6, losses=0))

    def test_daily_extension_can_differ_outside_shared_months(self):
        self.ids["1d"] = self.study("1d", release=self.release("2020-02", change="2020-06"))
        result = self.invoke()
        self.assertEqual(result["commonMonths"], [f"2020-{i:02}" for i in range(7, 13)])

    def test_reissued_training_or_test_month_stops_before_replay(self):
        for month in ("2020-07", "2020-09", "2020-12"):
            self.ids["1d"] = self.study("1d", release=self.release("2020-02", change=month))
            self.invoke(error="MONTH_MISMATCH " + month)

    def test_short_frames_must_share_a_single_release(self):
        self.ids["4h"] = self.study("4h", release=self.release("2020-07", change="2020-12"))
        self.invoke(error="SNAPSHOT_MISMATCH 4h")

    def test_rejects_mixed_instrument_calendar_seed_and_search_settings(self):
        for change in (dict(symbol="ETH/USDT"), dict(through="2020-11"), dict(seed=8),
                       dict(population=5), dict(generations=3), dict(islands=3)):
            self.ids["1d"] = self.study("1d", **change)
            self.invoke(error="SETTINGS_MISMATCH 1d")

    def test_missing_index_entry_duplicate_field_unexpected_field_and_wrong_pin(self):
        self.invoke(pin="b" * 64, error="INDEX_DIGEST")
        self.invoke(raw=b" " * 4097, error="INVALID_INPUT")
        self.invoke(raw=b'{"5m":"a","5m":"b"}', error="DUPLICATE_FIELD")
        self.invoke(raw=compact(dict(self.ids, unexpected=True)), error="INDEX_FRAMES")
        self.ids.pop("4h")
        self.invoke(error="INDEX_FRAMES")

    def test_duplicate_and_swapped_reports(self):
        first, last = self.ids["5m"], self.ids["1d"]
        self.ids["5m"] = last
        self.invoke(error="DUPLICATE_STUDY")
        self.ids["1d"] = first
        self.invoke(error="PLAN_MISMATCH 5m")

    def test_damaged_daily_report_is_rejected_before_first_recalculation(self):
        path = self.folder / "studies" / self.ids["1d"] / "report.json"
        path.write_bytes(b"{}")
        self.invoke(error="REPORT_DIGEST 1d")

    def test_missing_plan_of_last_study_stops_before_work(self):
        path = self.folder / "studies" / self.ids["1d"] / "report.json"
        plan = json.loads(path.read_bytes())["plan"]
        (self.folder / "plans" / sha(compact(plan)) / "plan.json").unlink()
        self.invoke(error="PLAN_INVALID 1d")

    def test_daily_snapshot_must_cover_the_full_training_calendar(self):
        self.ids["1d"] = self.study("1d", release=self.short)
        self.invoke(error="MARKET_SCOPE 1d")

    def test_corrupt_or_missing_final_archive_is_not_silently_substituted(self):
        path = self.folder / "markets" / self.long / "BTCUSDT-5m-2020-12.zip"
        path.write_bytes(b"changed")
        self.invoke(error="ARCHIVE_DIGEST 1d 2020-12")
        path.unlink()
        self.invoke(error="ARCHIVE_INVALID 1d 2020-12")

    def test_manifest_digest_checked_before_any_work(self):
        (self.folder / "markets" / self.long / "manifest.json").write_bytes(b"{}")
        self.invoke(error="MANIFEST_DIGEST 1d")

    def test_repeated_candidate_cannot_count_as_a_fresh_evaluation(self):
        def duplicate(data):
            picks = data["folds"][0]["selection"]["randomCandidates"]
            picks[0] = picks[1]

        self.ids["1d"] = self.study("1d", modify=duplicate)

        def recalc(_, plan):
            data = report(plan)
            if plan["frame"] == "1d":
                duplicate(data)
            return data

        self.calc.side_effect = recalc
        self.invoke(error="UNEQUAL_BUDGET 1d", calls=6)

    def test_missing_proof_identifies_the_month_without_exposing_a_path(self):
        path = self.folder / "markets" / self.short / "BTCUSDT-5m-2020-08.zip.CHECKSUM"
        path.unlink()
        self.invoke(error="ARCHIVE_INVALID 5m 2020-08")

    def test_control_must_match_when_winner_has_no_filter(self):
        def change(data):
            data["folds"][0]["results"]["unfiltered"]["netPct"] += 1

        self.ids["5m"] = self.study("5m", modify=change)

        def recalc(_, plan):
            data = report(plan)
            change(data)
            return data

        self.calc.side_effect = recalc
        self.invoke(error="FILTER_CONTROL 2020-10 5m", calls=1)

    def test_real_island_optimizer_counts_only_new_candidates(self):
        def score(_family, period, _mode):
            return dict(netPct=period, stressPct=period - 1, ddPct=1, cycles=5)

        selected = lab.optimize(score, 7, population=5, generations=3, islands=3)
        fresh = {tuple(row["candidate"]) for g in selected["history"] for row in g["candidates"]}
        baseline = {tuple(row["candidate"]) for row in selected["randomCandidates"]}
        self.assertEqual(len(fresh), 39)
        self.assertEqual(len(baseline), 39)
        self.assertEqual(matrix.shared_candidates(selected, 39), len(fresh & baseline))

    def test_final_replay_failure_has_no_partial_totals_or_raw_paths(self):
        def changed(_, plan):
            if plan["frame"] == "1d":
                raise ValueError("private path")
            return report(plan)

        self.calc.side_effect = changed
        self.invoke(error="REPLAY_FAILED 1d", calls=6)


if __name__ == "__main__":
    unittest.main()
