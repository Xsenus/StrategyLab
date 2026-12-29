"""L20 checks must reject deliberate leaks as well as pass the production path."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import forward_causality as check  # noqa: E402


class Causality(unittest.TestCase):
    def test_all_boundaries_and_controls_work_without_optional_libraries(self):
        with (
            patch.object(check.team_ml, "_libraries", side_effect=AssertionError) as libs,
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(check.main([]), 0)
            self.assertIs(check.team_ml._libraries, libs)
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "FORWARD_CAUSALITY_VERIFIED")
        self.assertEqual(report["engine"], "synthetic_scores")
        self.assertTrue(report["synthetic"])
        self.assertEqual(report["hours"], 11256)
        self.assertEqual(report["decisions"], 744)
        self.assertEqual(len(report["fills"]), 16)
        self.assertGreater(min(report["fills"].values()), 0)
        self.assertEqual(report["folds"], [
            dict(start=180, stop=540, purged=[143, 179]),
            dict(start=540, stop=900, purged=[431, 539]),
            dict(start=900, stop=924, purged=[719, 899]),
        ])
        self.assertEqual([c["row"] for c in report["checks"]],
                         [180, 539, 540, 541, 899, 900, 901])
        for entry in report["checks"]:
            self.assertEqual(entry["detected"], ["futureLabel", "entryVolume"])
            self.assertEqual(entry["priorSlots"], entry["row"] - 180)

    def test_uninformative_shock_is_not_a_successful_audit(self):
        with (
            patch.object(check, "shock", side_effect=lambda bars, _: bars),
            self.assertRaisesRegex(check.Violation, "MISSED_futureLabel@180"),
        ):
            check.audit()

    def test_future_close_in_unused_feature_still_fails(self):
        prepare = check.ev._prepare

        def leaky(bars, predict, seed):
            if predict is None:
                return prepare(bars, predict, seed)

            def bad_feature(x, y, **kwargs):
                bad = x.copy()
                bad[:, 5] = y
                return predict(bad, y, **kwargs)

            return prepare(bars, bad_feature, seed)

        with (
            patch.object(check.ev, "_prepare", leaky),
            self.assertRaisesRegex(check.Violation, "FEATURE@180"),
        ):
            check.audit()

    def test_future_target_as_forecast_is_localized(self):
        predict = check.team_ml.predict

        def leaky(x, y, first, block, seed):
            result = predict(x, y, first, block, seed)
            result["cat"][first:] = y[first:]
            return result

        with (
            patch.object(check.team_ml, "predict", leaky),
            self.assertRaisesRegex(check.Violation, "PURGE_180_cat@180"),
        ):
            check.audit()

    def test_forecast_sees_excluded_row_despite_correct_metadata(self):
        predict = check.team_ml.predict

        def leaky(x, y, first, block, seed):
            result = predict(x, y, first, block, seed)
            result["light"][first] = y[143]
            return result

        with (
            patch.object(check.team_ml, "predict", leaky),
            self.assertRaisesRegex(check.Violation, "PURGE_143_light@180"),
        ):
            check.audit()

    def test_entry_volume_leak_in_public_rule_is_detected(self):
        evaluate = check.ev.evaluate

        def leaky(bars, *args):
            result = evaluate(bars, *args)
            result["mask"] = bars["volume"][result["indices"]] > 0
            return result

        with (
            patch.object(check.ev, "evaluate", leaky),
            self.assertRaisesRegex(check.Violation, r"cat\.trend\.1@180"),
        ):
            check.audit()

    def test_execution_must_not_depend_on_snapshot_length(self):
        simulate = check.simulate

        def leaky(bars, *args):
            result = simulate(bars, *args)
            result["net"] += 1 / len(bars["time"])
            return result

        with (
            patch.object(check, "simulate", leaky),
            self.assertRaisesRegex(check.Violation, r"\.net@"),
        ):
            check.audit()

    def test_explicit_native_mode_never_substitutes_test_scores(self):
        with (
            patch.object(check.team_ml, "_libraries", side_effect=RuntimeError("TEAM_ML_UNAVAILABLE")),
            redirect_stderr(StringIO()) as errors,
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(check.main(["--boosters"]), 3)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue()), dict(
            status="FORWARD_CAUSALITY_FAILED", error="TEAM_ML_UNAVAILABLE"
        ))

    @unittest.skipUnless(
        find_spec("catboost") is not None and find_spec("lightgbm") is not None,
        "Optional CatBoost + LightGBM",
    )
    def test_native_folds_and_execution(self):
        report = check.audit(True)
        self.assertEqual(report["engine"], "boosters")
        self.assertEqual(report["status"], "FORWARD_CAUSALITY_VERIFIED")
        self.assertEqual(len(report["checks"]), 7)
        self.assertNotIn("synthetic", report["versions"].values())
