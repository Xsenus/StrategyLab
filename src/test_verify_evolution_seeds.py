"""Paired seed checks on local, synthetic matrices with deterministic scores."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

import test_verify_evolution_matrix as fixture
import verify_evolution_seeds as seeds
from search_checkpoint import compact
from vision import sha


def shifted(plan, base=fixture.report):
    data = base(plan)
    if (plan["seed"], plan["symbol"], plan["frame"]) == (7322, "BTC/USDT", "1h"):
        first, second = data["folds"][:2]
        first["selection"]["winner"] = ["ema", 10]
        first["result"]["genetic"].update(netPct=-1, stressPct=-2)
        second["result"]["genetic"]["netPct"] = 1
        data["folds"][3]["result"]["genetic"]["stressPct"] = 1
    return data


class SeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        case = fixture.MatrixTest()
        cls.addClassCleanup(case.doCleanups)
        case.setUp()
        cls.case = case
        cls.path = case.work / "planned seeds.json"
        cls.other = case.work / "second matrix.jsonl"
        case.index.write_bytes(case.lines())
        with patch.object(fixture, "report", shifted):
            rows = [case.study(s, f, seed=7322) for s, f in seeds.matrix.CELLS]
        cls.other.write_bytes("\n".join(json.dumps(row) for row in reversed(rows)).encode("utf-16"))
        cls.first = (case.index, sha(case.index.read_bytes()))
        cls.second = (cls.other, sha(cls.other.read_bytes()))
        cls.last = rows[-1]

    def setUp(self):
        self.plan = dict(seeds=[7321, 7322], population=4, generations=2,
                         snapshots={s: sha(s.encode()) for s in seeds.lab.SYMBOLS})
        self.case.recalc.side_effect = lambda _, p: shifted(p)

    def invoke(self, *, files=None, raw=None, pin=None, error=None, calls=0):
        self.path.write_bytes(compact(self.plan) if raw is None else raw)
        args = ["--root", str(self.case.root), "--plan", str(self.path), pin or sha(self.path.read_bytes())]
        for path, digest in files or [self.first, self.second]:
            args.extend(["--matrix", str(path), digest])
        before = fixture.snapshot(self.case.work)
        self.case.recalc.reset_mock()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = seeds.main(args)
        self.assertEqual(fixture.snapshot(self.case.work), before)
        self.assertEqual(self.case.recalc.call_count, calls if error else 36)
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()), (2, "", "SEEDS_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = json.loads(out.getvalue())
        self.assertEqual(result["planSha256"], sha(self.path.read_bytes()))
        return result

    def test_pairs_by_market_frame_and_quarter_in_declared_seed_order(self):
        result = self.invoke(files=[self.second, self.first])
        self.assertEqual(result["status"], "SEEDS_VERIFIED")
        self.assertFalse(result["accepted"])
        self.assertEqual(result["seeds"], [7321, 7322])
        self.assertEqual(result["quarterSeedReuses"], 3)
        self.assertEqual((result["verifiedStudies"], result["pairedQuarters"]), (36, 72))
        self.assertEqual(result["evaluationsPerArm"], 1008)
        self.assertEqual([x["indexSha256"] for x in result["matrices"]], [self.first[1], self.second[1]])
        stability = result["stability"]
        self.assertEqual(stability["unchangedWinner"], dict(genetic=71, random=72))
        self.assertEqual(stability["geneticVsRandom"], dict(
            netPct=dict(wins=17, ties=35, losses=18, mixed=2, reversals=1),
            stressPct=dict(wins=35, ties=18, losses=17, mixed=2, reversals=1),
        ))
        self.assertEqual(len(stability["cells"]), 72)
        self.assertEqual(stability["cells"][0], dict(
            symbol="BTC/USDT", frame="1h", quarter=1,
            netPct=["wins", "losses"], stressPct=["wins", "ties"],
        ))
        self.assertEqual(stability["cells"][3]["stressPct"], ["losses", "wins"])

    def test_three_seeds_count_each_cell_only_once_even_with_a_tie(self):
        def run(outcome):
            pick = dict(netPct=outcome, stressPct="ties", genetic=("ema", 7), random=("ema", 10))
            return {(s, f, q): pick for s, f in seeds.matrix.CELLS for q in range(1, 5)}

        result = seeds.stability([run("ties"), run("losses"), run("wins")])
        self.assertEqual(result["geneticVsRandom"]["netPct"]["reversals"], 72)
        self.assertEqual(result["geneticVsRandom"]["netPct"]["mixed"], 72)
        self.assertEqual(result["geneticVsRandom"]["stressPct"]["ties"], 72)

    def test_independent_plan_and_index_pins_checked_before_replay(self):
        self.invoke(pin="b" * 64, error="SEED_PLAN_DIGEST")
        self.invoke(files=[self.first, (self.other, "b" * 64)], error="INDEX_DIGEST")

    def test_invalid_plan_does_not_run_first_series(self):
        self.invoke(raw=b'{"seeds":[1],"seeds":[2]}', error="DUPLICATE_FIELD")
        self.invoke(raw=b" " * 4097, error="INVALID_INPUT")
        for change in (dict(extra=0), dict(population=True), dict(generations=0),
                       dict(snapshots={}), dict(seeds=[0, True]), dict(seeds=[1]),
                       dict(seeds=list(range(9))), dict(seeds=[1, 1]), dict(seeds=[0, 2**31])):
            self.invoke(raw=compact(dict(self.plan, **change)), error="SEED_PLAN")

    def test_cannot_omit_or_duplicate_a_run(self):
        self.invoke(files=[self.first], error="SEED_COUNT")
        self.invoke(files=[self.first, self.second, self.first], error="SEED_COUNT")
        self.invoke(files=[self.first, self.first], error="SEED_SET 7321")
        self.plan["seeds"] = [7321, 7323]
        self.invoke(error="SEED_SET 7322")

    def test_first_matrix_must_use_declared_budget_and_snapshots(self):
        self.plan["population"] = 5
        self.invoke(error="SEED_BUDGET 7321")
        self.plan["population"] = 4
        self.plan["snapshots"]["ADA/USDT"] = "2" * 64
        self.invoke(error="SEED_SNAPSHOTS 7321")

    def test_changed_budget_or_one_snapshot_only_in_second_series_stops_before_replay(self):
        path = self.case.work / "different.jsonl"
        for changed, error in ((True, "SEED_BUDGET 7322"), (False, "SEED_SNAPSHOTS 7322")):
            rows = [
                self.case.study(s, f, seed=7322, population=5 if changed else 4,
                                snapshot="a" * 64 if not changed and s == "ADA/USDT" else None)
                for s, f in seeds.matrix.CELLS
            ]
            raw = b"\n".join(compact(row) for row in rows)
            path.write_bytes(raw)
            self.invoke(files=[self.first, (path, sha(raw))], error=error)

    def test_missing_last_plan_in_second_matrix_blocks_first_replay(self):
        folder = self.case.root / "evolution"
        data = (folder / "studies" / self.last["digest"] / "report.json").read_bytes()
        path = folder / "plans" / sha(compact(json.loads(data)["plan"])) / "plan.json"
        original = path.rename(path.with_suffix(".missing"))
        self.addCleanup(original.rename, path)
        self.invoke(error="PLAN_INVALID ADA/USDT 1d")

    def test_final_replay_error_never_publishes_partial_totals_or_paths(self):
        def changed(_, plan):
            if (plan["seed"], plan["symbol"], plan["frame"]) == (7322, "ADA/USDT", "1d"):
                raise ValueError("private path")
            return shifted(plan)

        self.case.recalc.side_effect = changed
        self.invoke(error="REPLAY_FAILED ADA/USDT 1d 7322", calls=36)


if __name__ == "__main__":
    unittest.main()
