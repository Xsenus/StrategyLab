"""Real accounting, artificial prices and a deterministic model fixture. No downloads."""

from contextlib import contextmanager
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import language_lab as lab
import catalog_search
from catalog_search import batch
import language_model as model
from test_night import candles

DAY = "2026-12-28"
SEED = date.fromisoformat(DAY).toordinal()
VERSION = "2" * 64


def fixture():
    proposals = []
    for _, options, _ in model.menu(SEED, []):
        f = next(iter(options))
        proposals.append([f, options[f][0], "Покупатели возвращаются после спада."])
    return proposals, ["both", "fees", "lag"]


def fake(*answers):
    responses = iter(answers)

    def complete(prompt, grammar, seed):
        if (
            VERSION in prompt
            or "2020" in prompt
            or "2021" in prompt
            or "2024" in prompt
        ):
            raise AssertionError("unexpected data in prompt")
        if seed == SEED + 1 and "Покупатели возвращаются" in prompt:
            raise AssertionError("researcher text leaked into critique")
        return json.dumps(next(responses))

    return complete


@contextmanager
def inference(_):
    yield fake(*fixture())


class LanguageTests(unittest.TestCase):
    def test_manual_batch_budget(self):
        pairs = ["BTC/USDT", "ETH/USDT"]
        picks = batch(["ema", "volume-and-obv"], [10, 20], pairs)
        self.assertEqual(len(picks), 8)
        self.assertTrue(all(r["arm"] == "manual" for r in picks))
        for periods in ([], [False], [10, 10], [121], list(range(5, 86))):
            with self.assertRaisesRegex(ValueError, "INVALID_CATALOG_BATCH"):
                batch(["ema"], periods, pairs)
        with self.assertRaisesRegex(ValueError, "INVALID_CATALOG_BATCH"):
            batch(["obv-and-volume"], [10], pairs)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "latest").write_text(VERSION, encoding="ascii")

    def test_manual_cli_publishes_all_160_rows_without_raising_web_limit(self):
        argv = ["catalog_search", "--rules", "ema", "--periods"]
        argv.extend(str(n) for n in range(5, 85))
        output = io.StringIO()
        rows = [{"id": n, "detail": "ж" * 800} for n in range(160)]
        with (
            patch("sys.argv", argv),
            patch("sys.stdout", output),
            patch("catalog_search.default_root", return_value=self.root),
            patch("catalog_search.read_dataset"),
            patch("catalog_search.evaluate", return_value={"rows": rows}),
        ):
            catalog_search.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result["variants"], 160)
        path = Path(result["report"])
        self.assertGreater(path.stat().st_size, lab.size_limit("summary.json"))
        saved = lab.checked(path.parent, path.name, manual=True)
        self.assertEqual(saved, {"schema": "manual-results-v1", "rows": rows})

    def test_replay_without_model_and_no_double_spend(self):
        series = candles()
        for bars in series.values():
            for i, bar in enumerate(bars):
                bar["volume"] = str(7 + i % 29)

        def data(root, version, *, validation):
            self.assertFalse(validation)
            self.assertEqual(version, VERSION)
            self.assertTrue((root / "language" / "plans" / DAY / "plan.json").is_file())
            return series

        with patch("language_lab.read_dataset", side_effect=data) as read:
            result = lab.run(self.root, DAY, inference=inference)
            self.assertEqual(len(result["rows"]), 6)
            self.assertEqual(len({r["id"] for r in result["rows"]}), 6)
            self.assertEqual(sum(r["arm"] == "language" for r in result["rows"]), 3)
            self.assertTrue(all(r["audit"]["familySize"] == 18 for r in result["rows"]))
            self.assertTrue(all(len(r["stresses"]) == 3 for r in result["rows"]))

            def fail(_):
                self.fail("unexpected second request")

            self.assertEqual(lab.run(self.root, DAY, inference=fail), result)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(
                lab.run(self.root, DAY, inference=fail, verify_only=True), result
            )
            self.assertEqual(read.call_count, 2)
            (self.root / "language" / "reports" / DAY / "summary.json").write_bytes(
                b"{}"
            )
            with self.assertRaisesRegex(ValueError, "DAMAGED_REPORT"):
                lab.run(self.root, DAY, inference=fail)

    def test_freeze_rejects_edited_controls(self):
        plan = lab.freeze(DAY, VERSION, [], fake(*fixture()))
        lab.validate_plan(plan)
        plan["picks"][1]["period"] += 1
        with self.assertRaisesRegex(ValueError, "PLAN_OR_CODE_CHANGED"):
            lab.validate_plan(plan)

    def test_skip_prior_picks_and_distinct_neighbors(self):
        plan = lab.freeze(DAY, VERSION, [], fake(*fixture()))
        used = {r["id"] for r in plan["picks"]}
        for symbol, choices, (family, n) in model.menu(SEED, used):
            self.assertNotIn(model.key(symbol, family, n), used)
            for f, ns in choices.items():
                self.assertTrue(used.isdisjoint(model.key(symbol, f, w) for w in ns))
        for n in range(5, 121):
            pair = lab.neighbors(n)
            self.assertEqual(len({n, *pair}), 3)
            self.assertTrue(5 <= min(pair) < max(pair) <= 120)
            if 5 < n < 120:
                self.assertTrue(pair[0] < n < pair[1])
        self.assertEqual(lab.neighbors(110), [99, 120])

    def test_full_exclusion_history_fits_plan_but_not_summary(self):
        ids = [
            model.key(s, f, n)
            for s in model.SYMBOLS
            for f in model.FAMILIES
            for n in range(5, 121)
        ]
        value = {"excluded": ids}
        lab.package(self.root / "test", "plan.json", value)
        self.assertEqual(lab.checked(self.root / "test", "plan.json"), value)
        with self.assertRaisesRegex(ValueError, "LANGUAGE_PACKAGE_LIMIT"):
            lab.package(self.root / "result", "summary.json", value)
        self.assertFalse((self.root / "result").exists())

    def test_decoder_length_and_alphabet(self):
        proposals, risks = fixture()
        proposals[0][2] = "Длинная" + " проверкадлины" * 10 + "."
        lab.freeze(DAY, VERSION, [], fake(proposals, risks))
        for text in ["Да.", "Длинная" + " проверкадлины" * 11 + "."]:
            proposals[0][2] = text
            with self.assertRaisesRegex(ValueError, "INVALID_HYPOTHESIS"):
                lab.freeze(DAY, VERSION, [], fake(proposals, risks))

    def test_bad_proposal_or_critic_cannot_run(self):
        for pos, value in (
            (0, "../file"),
            (1, True),
            (1, 121),
            (2, "<img>"),
            (2, "A" * 500),
        ):
            proposals, risks = fixture()
            proposals[0][pos] = value
            with self.assertRaisesRegex(ValueError, "INVALID_HYPOTHESIS"):
                lab.freeze(DAY, VERSION, [], fake(proposals, risks))
        with self.assertRaisesRegex(ValueError, "INVALID_CHALLENGE"):
            lab.freeze(DAY, VERSION, [], fake(fixture()[0], ["pass"] * 3))
        with self.assertRaisesRegex(ValueError, "PROPOSAL_BUDGET"):
            lab.freeze(DAY, VERSION, [], fake([]))

    def test_no_unverified_binary_or_history(self):
        (self.root / "llama.zip").write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "RUNTIME_HASH"):
            model.stage(self.root, self.root)
        with patch("language_lab.read_dataset") as read:
            with self.assertRaisesRegex(ValueError, "NO_REPORT"):
                lab.run(self.root, DAY, verify_only=True)
            read.assert_not_called()

    def test_recover_after_snapshot_failure(self):
        with patch("language_lab.read_dataset", side_effect=ValueError("SNAPSHOT")):
            with self.assertRaisesRegex(ValueError, "SNAPSHOT"):
                lab.run(self.root, DAY, inference=inference)
            with self.assertRaisesRegex(ValueError, "SNAPSHOT"):
                lab.run(
                    self.root, DAY, inference=lambda _: self.fail("plan must survive")
                )
        self.assertFalse((self.root / "language" / "reports" / DAY).exists())
