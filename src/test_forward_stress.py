"""Sensitivity checks run on training hours only."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import forward
import forward_evolution as evolution
import forward_rules as rules
import forward_stress as stress
from search_checkpoint import compact
from test_forward_evolution import hours, predict, RULE
from vision import sha


class Sensitivity(unittest.TestCase):
    def test_immediate_neighbors_cannot_wrap_or_switch_predictor(self):
        gene = dict(RULE, model="off", probability=0.0, hold=1, lookback=168)
        variants = list(stress.neighbors(gene))
        self.assertEqual(len({compact(g) for _, g in variants}), len(variants))
        self.assertEqual([g["lookback"] for k, g in variants if k == "lookback"], [96])
        self.assertEqual([g["hold"] for k, g in variants if k == "hold"], [2])
        self.assertNotIn("probability", [k for k, _ in variants])
        for axis, other in variants:
            self.assertEqual([k for k in gene if other[k] != gene[k]], [axis])
            self.assertIn(other[axis], evolution.SPACE[axis])

    def test_delay_uses_new_volume_but_keeps_original_signal_and_expiry(self):
        bars = hours(3000)
        gene = dict(RULE, model="off", probability=0.0)
        data = evolution._prepare(bars, None, 5)
        data["momentum"][gene["lookback"]][:] = 1
        data["traded"][:] = True
        ids = data["indices"].copy()
        bars["volume"][ids[0]] = 0
        bars["volume"][ids[1] + 1] = 0
        with patch.object(rules, "simulate", wraps=rules.simulate) as sim:
            late = stress.delayed(bars, data, gene)
        self.assertEqual(late["trades"], len(ids) - 1)
        self.assertEqual([call.kwargs["cost"] for call in sim.call_args_list], [1, 2])
        for call in sim.call_args_list:
            self.assertEqual(call.args[-1], 11)
            np.testing.assert_array_equal(call.args[1], np.delete(ids, 1) + 1)
            np.testing.assert_array_equal(call.args[2], np.delete(data["atr"], 1))
        self.assertEqual(gene["hold"], 12)
        np.testing.assert_array_equal(data["indices"], ids)
        with patch.object(rules, "simulate", return_value={"bars": np.array([12])}):
            with self.assertRaisesRegex(ValueError, "FORWARD_LATE_OVERLAP"):
                stress.delayed(bars, data, gene)

    def test_reproduce_baseline_and_publish_all_cases_without_reselection(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        output = root / "sensitivity"
        self.enterContext(patch.dict(rules.CONFIG, population=4, generations=2))
        self.enterContext(patch.object(rules, "predict", predict))
        bars = hours((rules.CUT - rules.START).days * 24)
        seed = rules.CONFIG["seed"]
        result = evolution.evolve(
            bars, rules.simulate, predict, seed, population=4, generations=2
        )
        item = dict(
            **result,
            key=sha(compact(["BTC", result["winner"]])),
            training="b" * 64,
            prefix=rules.fingerprint(bars, rules.CUT),
            seed=seed,
        )
        plan = {"rows": {"BTC": item}}
        self.enterContext(patch.object(stress.attempts, "_plan", return_value=plan))
        scope = self.enterContext(patch.object(stress.attempts, "_training_only"))
        self.enterContext(patch.object(rules.feed, "load", return_value=bars))
        self.enterContext(patch.object(rules, "validate"))
        self.enterContext(
            patch.object(evolution, "evolve", side_effect=AssertionError())
        )
        self.enterContext(patch.object(rules, "review", side_effect=AssertionError()))
        log = io.StringIO()
        with redirect_stdout(log):
            code = stress.main(
                ["--root", str(root), "--plan", "a" * 64, "--destination", str(output)]
            )
        self.assertEqual(code, 0)
        scope.assert_called_once_with(root, plan["rows"])
        stored, digest = forward.read(output)
        self.assertEqual(json.loads(log.getvalue())["sha256"], digest)
        self.assertFalse(stored["selection"])
        self.assertEqual(stored["assessments"], 2 + stored["neighbors"])
        row = stored["rows"]["BTC"]
        self.assertEqual(row["baseline"], item["train"])
        self.assertEqual(len(row["baseline"]["periodsPct"]), 3)
        self.assertEqual(
            row["worstStressPct"],
            min(
                m["stressPct"]
                for m in [
                    row["baseline"],
                    row["delayed"],
                    *(r["metrics"] for r in row["neighbors"]),
                ]
            ),
        )
        item["train"]["wins"] += 1
        with self.assertRaisesRegex(ValueError, "FORWARD_STRESS_BASE"):
            stress.report(root, "a" * 64)
        item["prefix"] = "bad"
        with self.assertRaisesRegex(ValueError, "FORWARD_TRAINING_CHANGED"):
            stress.report(root, "a" * 64)
