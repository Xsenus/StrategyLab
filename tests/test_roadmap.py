"""A successful offline run is distinct from completion of the release gates."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import platform_suite  # noqa: E402
import roadmap  # noqa: E402
import roadmap_view  # noqa: E402


class RoadmapTests(unittest.TestCase):
    def setUp(self):
        self.templates = roadmap.read(roadmap.ROOT / "plan/verification.json")

    def test_index_is_complete_but_does_not_imply_a_run_or_acceptance(self):
        with patch.object(roadmap, "run_suite", side_effect=AssertionError("run")):
            report = roadmap.audit()
        self.assertEqual(report["counts"], {"NOT_RUN": 48})
        self.assertFalse(report["accepted"])
        self.assertNotIn("commit", report)
        self.assertEqual(report["tasks"][34]["id"], "L35")
        self.assertEqual(report["tasks"][-1]["requires"], "pilot")
        self.assertGreater(report["external"], 0)

    def test_bad_map_fails_closed(self):
        source = roadmap.read(roadmap.ROOT / "plan/backlog.json")
        for change in ({"id": "L02"}, {"requires": "unknown"}, {"code": ["../outside"]},
                       {"tests": ["src/lab.py"]}, {"tests": ["src/test_unknown_1234.py"]},
                       {"tests": ["src/test_lab.py"] * 2}, {"guide": "docs/absent.md"}):
            rows = [dict(self.templates[0], **change), *self.templates[1:]]
            with (self.subTest(change=change), patch.object(roadmap, "read", side_effect=[source, rows]),
                  self.assertRaises(roadmap.AuditError)):
                roadmap.audit()
        with self.assertRaisesRegex(roadmap.AuditError, "ROADMAP_DUPLICATE"):
            json.loads('{"id":"L01","id":"L02"}', object_pairs_hook=roadmap.unique)

    def test_collects_success_failure_and_skip_without_names_or_tracebacks(self):
        class Example(unittest.TestCase):
            def test_ok(self):
                pass

            def test_skip(self):
                self.skipTest("private reason")

            def test_failed(self):
                with self.subTest(case=2):
                    self.fail("private reason")

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Example)
        result = unittest.TextTestRunner(stream=StringIO(), resultclass=platform_suite.EvidenceResult).run(suite)
        info = result.evidence("tests")
        self.assertFalse(info["successful"])
        self.assertEqual(info["run"], 3)
        self.assertEqual(roadmap.aggregate(info["modules"]), dict(passed=1, skipped=1, failures=1))
        self.assertNotIn("private", json.dumps(info))

    def test_fixture_error_without_started_tests_is_not_green(self):
        class Setup(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("fixture")

            def test_never(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Setup)
        result = unittest.TextTestRunner(stream=StringIO(), resultclass=platform_suite.EvidenceResult).run(suite)
        self.assertFalse(result.evidence("tests")["successful"])

    def test_a_setup_failure_belongs_to_the_same_module_as_its_successful_peer(self):
        class Healthy(unittest.TestCase):
            def test_ok(self):
                pass

        class Broken(Healthy):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("private")

        suite = unittest.TestSuite([Healthy("test_ok"), Broken("test_ok")])
        result = unittest.TextTestRunner(stream=StringIO(), resultclass=platform_suite.EvidenceResult).run(suite)
        rows = result.evidence("tests")["modules"]
        self.assertEqual(rows, {f"tests/{__name__}.py": dict(passed=1, skipped=0, failures=1)})
        self.assertEqual(roadmap.classify(list(rows), rows)["status"], "FAILED")

    def test_missing_skipped_and_failing_modules_are_distinct(self):
        modules = {"a": dict(passed=1, skipped=0, failures=0), "b": dict(passed=0, skipped=2, failures=0),
                   "c": dict(passed=1, skipped=0, failures=1)}
        for files, status in (("a", "PASSED"), ("b", "SKIPPED"), ("ab", "PARTIAL"),
                              ("abc", "FAILED"), ("az", "MISSING")):
            self.assertEqual(roadmap.classify(list(files), modules)["status"], status)

    def test_shared_modules_count_once_failure_outside_map_and_changed_tree(self):
        stats = dict(passed=2, skipped=0, failures=0)
        modules = {key: stats for row in self.templates for key in row["tests"]}
        pin = dict(commit="a" * 40, tree="b" * 40)

        def results(folder):
            subset = {key: stats for key in modules if key.startswith(folder + "/")}
            return dict(run=2 * len(subset), successful=folder == "src", modules=subset)

        with patch.object(roadmap, "run_suite", results):
            with patch.object(roadmap, "revision", return_value=pin):
                report = roadmap.audit(run=True)
                self.assertEqual(report["counts"], {"PASSED": 48})
                self.assertEqual(report["passed"], 2 * len(modules))
                self.assertEqual(report["status"], "FAILED")
                self.assertFalse(report["accepted"])
            with (patch.object(roadmap, "revision", side_effect=[pin, dict(pin, tree="c" * 40)]),
                  self.assertRaisesRegex(roadmap.AuditError, "ROADMAP_CHANGED")):
                roadmap.audit(run=True)

    def test_report_is_offline_escaped_and_never_overwrites(self):
        data = roadmap.audit()
        data["tasks"][0]["title"] = "<script>bad()</script>"
        page = roadmap_view.render(data).decode()
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertEqual(page.count("<details "), 48)
        with TemporaryDirectory() as temp:
            target = Path(temp).resolve() / "карта.html"
            args = ["--html", str(target)]
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                self.assertEqual(roadmap.main(args), 0)
                self.assertEqual(json.loads(out.getvalue())["status"], "NOT_RUN")
                first = target.read_bytes()
                self.assertEqual(roadmap.main(args), 2)
                self.assertEqual(first, target.read_bytes())

    def test_summary_cli_supports_fresh_unittest_discovery(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "tests/test_sample.py").write_text(
                "import unittest\nclass Sample(unittest.TestCase):\n    def test_ok(self): pass\n")
            output = root / "numbers.json"
            command = [sys.executable, "-B", platform_suite.__file__, "--discover", "tests", "--summary", str(output)]
            result = subprocess.run(command, cwd=root, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(roadmap.read(output)["modules"],
                             {"tests/test_sample.py": dict(passed=1, failures=0, skipped=0)})
