"""Exercise the actual inspect CLI using the synthetic pending passport only."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import independent_review as review
import test_independent_review as fixture
from vision import DataError, sha


class ReviewSheet(unittest.TestCase):
    def setUp(self):
        self.case = fixture.IndependentReview()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.page = Path(self.enterContext(TemporaryDirectory())).resolve() / "Материалы 1.html"

    def inspect(self):
        result = self.case.cli("inspect", "--html", str(self.page))
        body = self.page.read_bytes()
        self.assertEqual(result.pop("view"), dict(html=str(self.page), sha256=sha(body)))
        data = json.loads(body.decode().split('id="data">', 1)[1].split("</script>", 1)[0])
        self.assertEqual(data["review"], result)
        return data

    def test_exports_the_pinned_evidence_without_input_paths_or_new_reads(self):
        case = self.case
        case.summary["source"] = 'DEMO · </script><script>private()</script>'
        case.pin = case.issue()
        original = case.inventory()
        expected = case.cli("inspect")
        with patch("dataset.read_dataset", side_effect=AssertionError("read prices")), \
                patch("review_packet.search", side_effect=AssertionError("ran search")), \
                patch("sqlite3.connect", side_effect=AssertionError("database")), \
                patch("vision.Client", side_effect=AssertionError("network")):
            result = self.inspect()
        self.assertEqual(case.inventory(), original)
        self.assertEqual(result["review"], expected)
        self.assertEqual(result["plan"], review.protocol())
        self.assertEqual(expected["candidate"], "BTC-sma-50")
        self.assertEqual([r["period"] for r in expected["evidence"]["neighbours"]], [38, 63])
        self.assertEqual(expected["evidence"]["selected"]["late"], -0.1)
        self.assertEqual(expected["status"], "PENDING_REVIEW")
        self.assertFalse(case.path.exists())
        text = self.page.read_text(encoding="utf-8")
        self.assertIn("default-src 'none'", text)
        self.assertNotIn("private()", text)
        self.assertNotIn(str(case.root), text)
        self.assertNotIn(str(self.page), text)
        self.assertNotIn("REVIEW_DATA", text)
        self.assertNotIn("<script src=", text)
        self.assertNotIn("fetch(", text)
        self.assertNotIn("<input", text)
        self.assertNotIn("innerHTML", text)
        copy = self.page.with_name("second.html")
        case.cli("inspect", "--html", str(copy))
        self.assertEqual(copy.read_bytes(), self.page.read_bytes())

    def test_form_contains_only_bindings_and_unanswered_questions(self):
        data = self.inspect()
        form = data["form"]
        self.assertEqual(form.keys(), review.OPINION | review.BINDING)
        for name in review.BINDING:
            self.assertEqual(form[name], data["review"][name])
        for name in ("reviewer", "reason", "decision"):
            self.assertEqual(form[name], "")
        self.assertIs(form["independent_human"], False)
        self.assertEqual(form["checks"], {k: {"result": "", "comment": ""} for k in review.CHECKS})
        with self.assertRaisesRegex(DataError, "REVIEW_DECLARATION"):
            review.human_input(form, data["review"])
        self.assertFalse(self.case.path.exists())
        # The pre-existing synthetic fixture supplies all five answers. No
        # review is recorded, even in this temporary directory.
        for name in review.OPINION:
            form[name] = self.case.form[name]
        self.assertEqual(review.human_input(form, data["review"]), {k: form[k] for k in review.OPINION})

    def test_fold_diagnostic_weights_days_and_keeps_zero_nonpositive(self):
        case = self.case
        row = next(r for r in case.summary["rows"] if r["id"] == "BTC-sma-50")
        # Two equally long first halves. Keep the calendar-weighted mean at 1.
        row.update(windows=[2, 1, 0, 1, 1, 1], wins=5)
        case.packet["selected"] = deepcopy(row)
        case.pin = case.issue()
        result = self.inspect()
        folds = result["calendar"]
        self.assertEqual([c["days"] for c in folds], [181, 184] * 3)
        self.assertEqual((folds[0]["trainEnd"], folds[-1]["trainEnd"]), ("2020-12-31", "2023-06-30"))
        self.assertEqual(folds[0]["remaining"], 914)
        self.assertAlmostEqual(folds[0]["without"][row["id"]], (1095 - 362) / 914)
        self.assertAlmostEqual(folds[2]["without"][row["id"]], 1095 / 914)
        for period in ("38", "63"):
            self.assertTrue(all(c["without"]["BTC-sma-" + period] == 1 for c in folds))
        self.assertEqual(result["review"]["evidence"]["selected"]["wins"], 5)

    def test_scope_is_bound_and_demo_cannot_be_relabelled(self):
        case = self.case
        args = ["--root", str(case.root), "inspect", "--packet", case.pin, "--scope", "research",
                "--html", str(self.page)]
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(review.main(args), 0)
        self.assertEqual(json.loads(out.getvalue())["scope"], "research")
        text = self.page.read_text(encoding="utf-8")
        form = json.loads(text.split('id="data">', 1)[1].split("</script>", 1)[0])["form"]
        self.assertEqual(form["scope"], "research")
        (case.root / "SYNTHETIC-DEMO.txt").touch()
        args[-1] = str(self.page.with_name("forbidden.html"))
        with redirect_stderr(StringIO()) as err:
            self.assertEqual(review.main(args), 3)
        self.assertEqual(json.loads(err.getvalue()), dict(error="DECISION_SCOPE"))
        self.assertFalse(Path(args[-1]).exists())

    def test_refusal_or_changed_bootstrap_cannot_issue_a_sheet(self):
        case = self.case
        with patch.dict(case.packet, status="NO_CANDIDATE"):
            case.pin = case.issue()
            self.assertEqual(case.cli("inspect", "--html", str(self.page), expected=3),
                             dict(error="REVIEW_BLOCKED"))
            self.assertFalse(self.page.exists())
        case.samples["7"][0] = 0
        case.pin = case.issue()
        self.assertEqual(case.cli("inspect", "--html", str(self.page), expected=3),
                         dict(error="REVIEW_BOOTSTRAP"))
        self.assertFalse(self.page.exists())

    def test_no_overwrite_or_output_in_inputs(self):
        case = self.case
        original = case.inventory()
        self.page.write_bytes(b"retain this")
        for target, error in ((self.page, "REVIEW_HTML_EXISTS"), (case.root / "sheet.html", "REVIEW_HTML_PATH"),
                              (self.page.with_suffix(".json"), "REVIEW_HTML_PATH"),
                              (self.page.parent / "missing" / "x.html", "REVIEW_HTML_PATH")):
            with self.subTest(path=target):
                self.assertEqual(case.cli("inspect", "--html", str(target), expected=3), dict(error=error))
        self.assertEqual(self.page.read_bytes(), b"retain this")
        self.assertEqual(case.inventory(), original)

    def test_html_is_inspect_only(self):
        for action, option in (("record", "--review"), ("verify", "--receipt")):
            with self.subTest(action=action), redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit):
                review.main(["--root", str(self.case.root), action, "--scope", "demo",
                             "--packet", self.case.pin, option, "unused", "--html", str(self.page)])
            self.assertIn("--html", err.getvalue())
        self.assertFalse(self.page.exists())
        self.assertFalse(self.case.path.exists())
