"""Offline causal, calibration and optional real-booster integration tests."""

from importlib.util import find_spec
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import team_ml as ml


def sample(n=137):
    i = np.arange(n)
    return np.column_stack((i, 2 * i, i % 2)), i % 2 == 1


def score_rows(libs, x, y, future, seed):
    # Synthetic row-local scores. No information is shared across predictions.
    del libs, x, y, seed
    return dict(cat=0.25 + 0.50 * future[:, 2], light=0.45 + 0.10 * future[:, 2])


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.x, self.y = sample()
        self.libs = (SimpleNamespace(__version__="test"),) * 2

    def test_disjoint_training_calibration_prediction_and_two_purges(self):
        with (
            patch.object(ml, "_libraries", return_value=self.libs),
            patch.object(ml, "_train", side_effect=score_rows) as fit,
        ):
            result = ml.predict(self.x, self.y, first=60, block=32)
        self.assertEqual(fit.call_count, 3)
        self.assertEqual(
            [(d["start"], d["stop"]) for d in result["folds"]],
            [(60, 92), (92, 124), (124, 137)],
        )
        self.assertEqual(result["folds"][0]["purged"], [46, 59])
        for call, fold in zip(fit.call_args_list, result["folds"], strict=True):
            _, x, y, future, _ = call.args
            start, stop = fold["start"], fold["stop"]
            before, after = fold["purged"]
            self.assertEqual((before, after), (fold["fitStop"], start - 1))
            np.testing.assert_array_equal(x[:, 0], np.arange(before))
            np.testing.assert_array_equal(y, self.y[:before])
            expected = list(range(before + 1, after)) + list(range(start, stop))
            np.testing.assert_array_equal(future[:, 0], expected)
            self.assertEqual(fold["calibration"]["light"]["method"], "sigmoid")
        json.dumps(result["folds"], allow_nan=False)
        for name in ("cat", "light", "mean"):
            values = result[name]
            self.assertTrue(np.isnan(values[:60]).all())
            self.assertTrue(((values[60:] > 0) & (values[60:] < 1)).all())
        np.testing.assert_array_equal(
            (result["cat"] + result["light"]) / 2, result["mean"]
        )

    def test_purged_and_future_labels_and_later_prices_do_not_change_forecast(self):
        with (
            patch.object(ml, "_libraries", return_value=self.libs),
            patch.object(ml, "_train", side_effect=score_rows),
        ):
            first = ml.predict(self.x, self.y, first=60)
            self.y[46] ^= True
            self.y[59:] ^= True
            self.x[61:, 2] = 1 - self.x[61:, 2]
            second = ml.predict(self.x, self.y, first=60)
        self.assertEqual(first["folds"], second["folds"])
        for name in ("cat", "light", "mean"):
            self.assertEqual(first[name][60], second[name][60])
            self.assertNotEqual(first[name][61], second[name][61])

    def test_constant_labels_and_features_have_explicit_priors(self):
        for x, y, mode in (
            (self.x, np.zeros_like(self.y), "prior_labels"),
            (np.ones_like(self.x), self.y, "prior_features"),
        ):
            with (
                self.subTest(mode=mode),
                patch.object(ml, "_libraries", return_value=self.libs),
                patch.object(ml, "_train", side_effect=AssertionError),
            ):
                result = ml.predict(x, y, first=60)
                fold = result["folds"][0]
                self.assertEqual(fold["mode"], mode)
                self.assertEqual(
                    fold["probability"], (1 + y[:46].sum() + y[47:59].sum()) / 60
                )
                self.assertTrue((result["mean"][60:] == fold["probability"]).all())

    def test_absent_booster_never_fakes_predictions(self):
        with patch.dict(sys.modules, {"catboost": None}):
            with self.assertRaisesRegex(RuntimeError, "TEAM_ML_UNAVAILABLE"):
                ml.predict(self.x, self.y, first=60)

    def test_bad_input_is_rejected_before_library_import(self):
        x, y = self.x, self.y
        with patch.object(ml, "_libraries", side_effect=AssertionError):
            for a, b in (
                (x[:, 0], y),
                (x[:, :0], y),
                (x, y[1:]),
                (x, 2 * y),
                (x, y.astype(str)),
                (np.full_like(x, 1e60, dtype=float), y),
                (np.full_like(x, np.inf, dtype=float), y),
            ):
                with self.assertRaisesRegex(ValueError, "TEAM_ML_INPUT"):
                    ml.predict(a, b, first=60)
            for args in ((47,), (len(y),), (60, False), (60, -1), (60, 20, -10)):
                with self.assertRaisesRegex(ValueError, "TEAM_ML_WINDOW"):
                    ml.predict(x, y, *args)

    def test_calibration_detects_degenerate_and_invalid_scores(self):
        for raw, labels, reason in (
            ([0.3] * 9, self.y[:6], "constant_score"),
            ([0.2, 0.7, 0.1, 0.8, 0.3], np.zeros(2), "single_class"),
            ([0.95, 0.05] * 12 + [0.3] * 3, self.y[:24], "nonpositive_slope"),
        ):
            output, detail = ml._calibrate(raw, labels, 3)
            self.assertEqual(detail["method"], reason)
            self.assertTrue((output == (1 + labels.sum()) / (2 + len(labels))).all())
        for raw in ([0.5] * 7, [np.nan] * 9, [-0.01] * 9, [1.01] * 9):
            with self.assertRaisesRegex(ValueError, "TEAM_ML_PROBABILITY"):
                ml._calibrate(raw, self.y[:6], 3)

    @unittest.skipUnless(
        find_spec("catboost") is not None and find_spec("lightgbm") is not None,
        "Optional CatBoost + LightGBM wheels",
    )
    def test_native_cpu_replay_and_prefix(self):
        x = np.random.default_rng(62).normal(size=(280, 5))
        y = x[:, 1] > x[:, 2]
        a = ml.predict(x, y, first=150, block=60)
        b = ml.predict(x.copy(), y.copy(), first=150, block=60)
        self.assertEqual(a["folds"], b["folds"])
        self.assertTrue(all(d["mode"] == "models" for d in a["folds"]))
        # Ending the calendar inside a fold cannot affect existing predictions.
        short = ml.predict(x[:175], y[:175], first=150, block=60)
        for name in ("cat", "light", "mean"):
            np.testing.assert_array_equal(a[name], b[name])
            np.testing.assert_array_equal(a[name][:175], short[name])
            self.assertGreater(np.ptp(a[name][150:]), 0)
