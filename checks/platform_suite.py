"""Run unittest discovery or selected platform modules and surface individual failures in GitHub Checks."""
from collections import Counter
import json
from pathlib import Path
import os
import sys
import unittest


def escape(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


class EvidenceResult(unittest.TextTestResult):
    """Count actual outcomes instead of inferring success from discovery."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = Counter()

    def addSuccess(self, test):
        self.passed[type(test).__module__] += 1
        super().addSuccess(test)

    def evidence(self, folder):
        counts = {key: {"passed": count, "skipped": 0, "failures": 0}
                  for key, count in self.passed.items()}
        # A class/module setup error may not have an associated TestCase.
        # Keep such errors in the overall result even if no test started.
        def record(test, key):
            module = type(getattr(test, "test_case", test)).__module__
            counts.setdefault(module, dict(passed=0, skipped=0, failures=0))[key] += 1

        for test, _ in self.skipped + self.expectedFailures:
            record(test, "skipped")
        for test, _ in self.failures + self.errors:
            record(test, "failures")
        for test in self.unexpectedSuccesses:
            record(test, "failures")
        return dict(run=self.testsRun, successful=self.wasSuccessful() and self.testsRun > 0,
                    modules={f"{folder}/{name}.py": count for name, count in counts.items()})


def main():
    # Keep project-root discovery and the platform jobs' sibling imports.
    sys.path.insert(0, str(Path.cwd()))
    summary = None
    if len(sys.argv) == 5 and sys.argv[1] == "--discover" and sys.argv[3] == "--summary":
        summary = Path(sys.argv[4])
    if summary is not None or (len(sys.argv) == 3 and sys.argv[1] == "--discover"):
        suite = unittest.defaultTestLoader.discover(sys.argv[2])
    else:
        suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
    runner = unittest.TextTestRunner(verbosity=2, resultclass=EvidenceResult if summary else None)
    result = runner.run(suite)
    if summary:
        with summary.open("x", encoding="utf-8") as stream:
            json.dump(result.evidence(sys.argv[2]), stream, sort_keys=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for test, detail in result.failures + result.errors:
            message = f"{test.id()}\n{detail[-4000:]}"
            print(f"::error::{escape(message)}")
    return 0 if result.wasSuccessful() and result.testsRun else 1


if __name__ == "__main__":
    raise SystemExit(main())
