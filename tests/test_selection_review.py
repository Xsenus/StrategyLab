"""Offline selection report, including its historical gate and both trade journals."""
from contextlib import redirect_stderr, redirect_stdout
from html.parser import HTMLParser
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import selection_review as view  # noqa: E402
from vision import sha  # noqa: E402


class Inspect(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = {}
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.nodes.setdefault(tag, []).append(dict(attrs))


class SelectionReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parent = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = cls.parent / "Проверка"
        cls.report = view.rehearsal.create(cls.root)
        cls.pin = cls.report["sha256"]

    def run_review(self, output=None, *, pin=None, expected=0):
        args = ["--root", str(self.root), "--sha256", pin or self.pin]
        if output is not None:
            args += ["--html", str(output)]
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, \
                patch.object(view.rehearsal, "attempt", side_effect=AssertionError("new gate")):
            code = view.main(args)
        self.assertEqual(code, expected, err.getvalue())
        self.assertEqual((out if code else err).getvalue(), "")
        return json.loads((err if code else out).getvalue())

    def test_saved_selection_is_read_without_a_new_attempt(self):
        html = self.parent / "Выбор.html"
        checked = self.run_review()
        self.assertEqual(checked["decision"], "REJECTED")
        self.assertEqual(checked["retry"], "ALREADY_CONSUMED")
        self.assertFalse(checked["holdoutRead"])
        self.assertFalse(checked["disclosureAuthorized"])
        self.assertFalse(checked["accepted"])
        saved = self.run_review(html)
        self.assertEqual(saved.pop("htmlSha256"), sha(html.read_bytes()))
        self.assertEqual(saved, checked)
        body = html.read_text(encoding="utf-8")
        page = Inspect(body).nodes
        self.assertNotIn("script", page)
        self.assertFalse(any("src" in attrs for entries in page.values() for attrs in entries))
        self.assertTrue(all(link["href"].startswith("#") for link in page["a"]))
        self.assertIn("default-src 'none'", body)
        self.assertNotIn(str(self.parent), body)
        self.assertEqual([len(node["points"].split()) for node in page["polyline"]], [731, 731, 1095, 1095])
        self.assertEqual(len(page["tr"]), 2 + 23 + 76)
        self.assertEqual(len(page["details"]), 3)
        self.assertIn(self.pin, body)
        self.assertIn("−42,74", body)
        for entry in self.report["development"]["rows"]:
            self.assertIn(entry["search"], body)
        for event in self.report["gate"]["events"]:
            self.assertIn(event["event"], body)
        for reason in self.report["tested"]["reasons"]:
            self.assertIn(reason, body)

    def test_bad_pin_and_output_conflicts_leave_no_partial_html(self):
        output = self.parent / "occupied.html"
        self.run_review(output, pin="a" * 64, expected=2)
        self.assertFalse(output.exists())
        output.write_bytes(b"other")
        self.assertEqual(self.run_review(output, expected=2), {"error": "SELECTION_HTML_EXISTS"})
        self.assertEqual(output.read_bytes(), b"other")
        inside = self.root / "page.html"
        self.assertEqual(self.run_review(inside, expected=2), {"error": "SELECTION_HTML_PATH"})
        self.assertFalse(inside.exists())
