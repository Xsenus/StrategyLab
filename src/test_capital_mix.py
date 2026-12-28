"""Synthetic tests for regime-conditioned strategy selection and netting."""

from copy import deepcopy
import json
import unittest

from capital_mix import fit, combine
from intraday_regimes import LABELS


def metrics(stress=2, dd=1, cycles=3):
    return dict(
        netPct=stress + 1, stressPct=stress, ddPct=dd, cycles=cycles, fills=2 * cycles
    )


def record(family, gate="all", score=5, period=20, cycles=3, size=10000):
    return dict(
        candidate=[family, period, gate, size, 200, 50],
        metrics=metrics(cycles=cycles),
        score=score,
    )


def profitable(candidate, state):
    return metrics()


class CapitalMix(unittest.TestCase):
    def test_cash_only_when_no_evidence(self):
        def never(*args):
            self.fail("Unexpected simulation")

        for records in ([], [record("ema", cycles=0)]):
            allocation = fit(records, never)
            self.assertEqual(set(allocation), set(LABELS))
            for row in allocation.values():
                self.assertEqual(
                    row, dict(cashBps=10000, members=[], evaluated=0, eligible=0)
                )
            self.assertEqual(combine(allocation, list(LABELS), {}), [0] * len(LABELS))

    def test_only_compatible_regimes_and_unique_candidates_on_shortlist(self):
        rows = [
            record("sma", "up"),
            record("sma", "up"),
            record("atr", "calm"),
            record("ema", "range"),
            record("rsi", "all"),
            record("obv", "no_down"),
            record("volume", "all", cycles=0),
        ]
        calls = []

        def evaluate(gene, state):
            calls.append((gene[0], state))
            return metrics()

        plan = fit(rows, evaluate)
        self.assertCountEqual(
            calls,
            [
                (family, state)
                for family, gates in {
                    "sma": ["up"],
                    "atr": ["up", "down", "range"],
                    "ema": ["range"],
                    "rsi": ["up", "range", "volatile", "down"],
                    "obv": ["up", "range"],
                }.items()
                for state in gates
            ],
        )
        self.assertEqual(plan["unknown"]["cashBps"], 10000)
        self.assertEqual(plan["volatile"]["evaluated"], 1)
        self.assertEqual(plan["volatile"]["cashBps"], 5000)
        self.assertEqual(plan["down"]["cashBps"], 0)

    def test_shortlist_preserves_coverage_and_diversity_within_budget(self):
        pool = [record("sma", "up", 100 - n, n) for n in range(5, 20)]
        pool += [record("ema", "up", 12), record("volume", "all", 1)]
        calls = []

        def evaluate(gene, state):
            calls.append((gene[0], state))
            return metrics()

        plan = fit(pool, evaluate, limit=3)
        self.assertLessEqual(len(calls), 3 * 4)
        self.assertCountEqual(
            [name for name, state in calls if state == "up"], ["sma", "ema", "volume"]
        )
        self.assertEqual(plan["volatile"]["members"][0]["candidate"][0], "volume")
        self.assertEqual(
            fit(pool, profitable, limit=1)["up"]["members"][0]["candidate"][1], 5
        )

    def test_stress_loss_empty_cycle_and_inactive_do_not_allocate(self):
        pool = [
            record("sma"),
            record("ema"),
            record("rsi"),
            record("volume"),
            record("atr"),
        ]

        def evaluate(gene, state):
            return {
                "sma": metrics(0),
                "ema": metrics(-0.5),
                "rsi": metrics(cycles=1),
                "volume": metrics(cycles=0),
                "atr": dict(metrics(), netPct=0),
            }[gene[0]]

        plan = fit(pool, evaluate)
        self.assertEqual(
            plan["up"], dict(members=[], cashBps=10000, evaluated=5, eligible=0)
        )

    def test_different_weights_by_regime_and_rounding_after_netting(self):
        records = [record("ema"), record("sma"), record("rsi")]

        def evaluate(gene, state):
            return metrics(
                {
                    "up": {"ema": 3, "rsi": 2, "sma": 1},
                    "down": {"ema": 1, "rsi": 2, "sma": 3},
                }.get(state, {}).get(gene[0], 0)
            )

        plan = fit(records, evaluate)
        states = ["up", "down", "up", "volatile", "unknown", "range"]
        targets = {
            tuple(records[0]["candidate"]): [10000, 10000, 1, 10000, 10000, 10000],
            tuple(records[1]["candidate"]): [5000, 5000, 1, 10000, 10000, 10000],
            tuple(records[2]["candidate"]): [0, 0, 1, 10000, 10000, 10000],
        }
        result = combine(plan, states, targets)
        self.assertEqual(result, [6000, 4500, 1, 0, 0, 0])
        for k in range(1, len(states)):
            self.assertEqual(
                combine(plan, states[:k], {g: v[:k] for g, v in targets.items()}),
                result[:k],
            )

    def test_risk_adjustment_and_no_family_duplication(self):
        records = [
            record("sma"),
            record("sma", period=10),
            record("atr"),
            record("rsi"),
            record("ema"),
        ]

        def evaluate(gene, state):
            if gene[0] == "sma":
                return metrics(gene[1], 1, 4)
            return {
                "atr": metrics(12, 19, 4),
                "rsi": metrics(6, 1, 2),
                "ema": metrics(5, 1, 4),
            }[gene[0]]

        row = fit(records, evaluate)["up"]
        self.assertEqual(row["eligible"], 5)
        self.assertEqual(
            [(r["candidate"][0], r["weightBps"]) for r in row["members"]],
            [("sma", 5000), ("ema", 3000), ("rsi", 2000)],
        )
        self.assertEqual(row["members"][0]["candidate"][1], 20)
        self.assertEqual(row["cashBps"], 0)

    def test_json_replay_is_deterministic_and_no_input_mutation(self):
        records = [record("atr"), record("ema"), record("rsi"), record("volume")]
        before = deepcopy(records)
        plan = fit(records, profitable)
        self.assertEqual(records, before)
        self.assertEqual(plan, fit(records[::-1], profitable))
        loaded = json.loads(json.dumps(plan, allow_nan=False))
        targets = {tuple(row["candidate"]): [10000] * 5 for row in records}
        self.assertEqual(
            combine(loaded, list(LABELS), targets), [10000, 10000, 10000, 10000, 0]
        )

    def test_invalid_settings_records_and_metrics_fail_closed(self):
        row = record("sma")
        for limit in (True, 0, 1.5, 130):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                fit([row], profitable, limit=limit)
        for invalid in (
            None,
            {},
            dict(row, score=float("inf")),
            dict(row, candidate=["sma"]),
            dict(row, candidate=["sma", 20, "up", 12500, 0, 0]),
            dict(row, candidate=["ema", 20, "missing", 10000, 0, 0]),
            dict(row, candidate=["ema", 20, "up", 10000, False, 0]),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                fit([row, invalid], profitable)
        for patch in (
            dict(stressPct=float("nan")),
            dict(ddPct=102),
            dict(netPct=-102),
            dict(cycles=True),
            dict(cycles=3, fills=1),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                fit([row], lambda *args: dict(metrics(), **patch))

    def test_reject_bad_budget_targets_and_unknown_allocations(self):
        rec = record("sma", size=5000)
        key = tuple(rec["candidate"])
        plan = fit([rec], profitable)
        self.assertEqual(combine(plan, ["up"], {key: [5000]}), [2500])
        for targets in (
            {},
            {key: [True]},
            {key: [5001]},
            {key: [-1]},
            {key: [0, 12]},
            {key: [0.5]},
        ):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                combine(plan, ["up"], targets)
        for state in ("missing", False):
            with self.assertRaises(ValueError):
                combine(plan, [state], {key: [1000]})
        invalid = deepcopy(plan)
        invalid["unknown"] = plan["up"]
        with self.assertRaises(ValueError):
            combine(invalid, ["unknown"], {key: [5000]})
        invalid = deepcopy(plan)
        invalid["up"]["cashBps"] = 0
        with self.assertRaises(ValueError):
            combine(invalid, ["up"], {key: [5000]})
        invalid["up"]["members"].append(invalid["up"]["members"][0])
        with self.assertRaises(ValueError):
            combine(invalid, ["up"], {key: [5000]})
        invalid = deepcopy(plan)
        invalid["up"]["cashBps"] = 4000
        invalid["up"]["members"][0]["weightBps"] = 6000
        with self.assertRaises(ValueError):
            combine(invalid, ["up"], {key: [5000]})
