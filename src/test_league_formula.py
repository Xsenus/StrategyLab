"""Offline synthetic checks for the grammar and strictly historical factors."""

from copy import deepcopy
import json
import unittest

import numpy as np

import league_formula as lab
from search_checkpoint import compact


def bars(size=800):
    rng = np.random.default_rng(92131)
    close = 1000 + rng.normal(size=size).cumsum()
    return dict(
        close=close,
        low=close - 0.4,
        high=close + 0.4,
        volume=rng.uniform(5, 40, size=size),
    )


class ProposalTests(unittest.TestCase):
    def test_model_uses_two_constrained_calls_and_replays_without_decoder(self):
        calls = []

        def answer(prompt, grammar, seed):
            self.assertTrue(grammar.startswith('root ::= s0 "," s1'))
            self.assertIn("верни", prompt.lower())
            calls.append(seed)
            options = [
                [json.loads(v) for v in row.split(" ::= ")[1].split(" | ")]
                for row in grammar.splitlines()[1:]
            ]
            self.assertEqual(len(options), 8)
            if seed == 87:
                return ",".join(row[-1] for row in options)
            return ",".join(row[i % 3] for i, row in enumerate(options))

        p = lab.propose(answer, 87)
        self.assertEqual(calls, [87, 88])
        self.assertEqual([a["mode"] for a in p["log"]], ["model", "model"])
        for i, f in enumerate(p["formulas"]):
            self.assertEqual(f["weight"], 80 if i % 3 == 1 else 65)
            self.assertEqual(f["code"] == p["log"][0]["choices"][i], i % 3 != 2)
        self.assertEqual(len({f["code"] for f in p["formulas"]}), 8)
        saved = compact(p)
        replay = lab.propose(self.fail, 87, replay=json.loads(saved))
        self.assertEqual(saved, compact(replay))

    def test_fallback_is_deterministic_and_ignores_untrusted_text(self):
        expected = lab.propose(None, 42)
        self.assertEqual(len({f["label"] for f in expected["formulas"]}), 8)
        self.assertNotEqual(expected["formulas"], lab.propose(None, 43)["formulas"])

        def offline(*_):
            raise TimeoutError()

        for decoder in (
            offline,
            lambda *_: "keep," * 8,
            lambda *_: ["keep"] * 8,
            lambda *_: "T6+T6",
            lambda *_: "bad" * 256,
        ):
            self.assertEqual(lab.propose(decoder, 42), expected)
        self.assertEqual(lab.propose(self.fail, 42, replay=expected), expected)

    def test_replay_rejects_corruption(self):
        expected = lab.propose(None, 7)
        for altered in ({}, dict(log=[None, None]), dict(log=[{}, {}])):
            with self.assertRaisesRegex(ValueError, "LEAGUE_REPLAY"):
                lab.propose(None, 7, replay=altered)
        for key in ("promptHash", "choices", "mode", "seed", "role"):
            altered = deepcopy(expected)
            altered["log"][0][key] = "wrong"
            with self.assertRaisesRegex(ValueError, "LEAGUE_REPLAY"):
                lab.propose(None, 7, replay=altered)
        altered = deepcopy(expected)
        altered["formulas"][1]["label"] = "wrong"
        with self.assertRaisesRegex(ValueError, "LEAGUE_REPLAY"):
            lab.propose(None, 7, replay=altered)
        for seed in (-1, True, 2**31):
            with self.assertRaisesRegex(ValueError, "LEAGUE_SEED"):
                lab.propose(None, seed)


class SignalTests(unittest.TestCase):
    def test_future_hours_cannot_modify_previous_signals_or_incumbents(self):
        f = lab.propose(None, 77)["formulas"]
        data = bars()
        ids = np.arange(240, 740, 12)
        full = lab.signals(data, ids, f)
        self.assertEqual(full.shape, (8, len(ids)))
        self.assertTrue(np.all(np.isfinite(full) & (np.abs(full) <= 1)))
        self.assertTrue(np.all((np.abs(full) > 0.1).any(axis=1)))
        self.assertTrue(np.all((full < 0).any(axis=1) & (full > 0).any(axis=1)))
        for i, one in enumerate(f):
            np.testing.assert_array_equal(lab.signals(data, ids, [one])[0], full[i])
        cut = ids[17]
        limited = {k: v[:cut] for k, v in data.items()}
        before = lab.signals(limited, ids[:18], f)
        np.testing.assert_array_equal(before, full[:, :18])
        for column in data.values():
            column[cut:] *= 1.5
        after = lab.signals(data, ids, f)
        np.testing.assert_array_equal(before, after[:, :18])
        self.assertFalse(np.array_equal(full[:, 18:], after[:, 18:]))

    def test_flat_decimal_and_zero_volume_return_neutral(self):
        f = lab.propose(None, 100)["formulas"]
        data = {k: np.full(300, 0.1) for k in ("high", "low", "close")}
        data["volume"] = np.zeros(300)
        out = lab.signals(data, [240, 252, 264], f)
        np.testing.assert_array_equal(out, np.zeros((8, 3)))

    def test_trend_and_channel_use_the_right_scale_and_sign(self):
        values = np.arange(1, 302, dtype=float)
        data = dict(
            high=values + 1, low=values - 1, close=values, volume=np.ones_like(values)
        )
        f = [
            dict(
                code="T6-P48",
                weight=65,
                label="65% Тренд (6 ч) - 35% Положение в канале (48 ч)",
            )
        ]
        observed = lab.signals(data, [240], f)[0, 0]
        self.assertAlmostEqual(observed, 0.65 * np.tanh(np.sqrt(6)) - 0.35 * 47 / 49)

    def test_invalid_formula_or_slot_cannot_be_used(self):
        f = lab.propose(None, 21)["formulas"]
        data = bars()
        for key, value in (
            ("weight", 65.0),
            ("label", "invalid"),
            ("code", "T6-R6"),
            ("code", "P6-P48"),
            ("code", "T6+V48()"),
            ("code", None),
        ):
            invalid = dict(f[0])
            invalid[key] = value
            with self.assertRaises(ValueError):
                lab.signals(data, [240], [invalid])
        for impossible in ([], f + [f[0]], None):
            with self.assertRaises(ValueError):
                lab.signals(data, [240], impossible)
        for invalid in ([-1], [239], [801], [240.5], [[240]]):
            with self.assertRaisesRegex(ValueError, "LEAGUE_SLOTS"):
                lab.signals(data, invalid, f)
