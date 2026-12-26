"""Run unittest discovery or selected platform modules and surface individual failures in GitHub Checks."""
from pathlib import Path
import os
import sys
import unittest


def escape(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main():
    # Keep project-root discovery and the platform jobs' sibling imports.
    sys.path.insert(0, str(Path.cwd()))
    if len(sys.argv) == 3 and sys.argv[1] == "--discover":
        suite = unittest.defaultTestLoader.discover(sys.argv[2])
    else:
        suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for test, detail in result.failures + result.errors:
            message = f"{test.id()}\n{detail[-4000:]}"
            print(f"::error::{escape(message)}")
    return 0 if result.wasSuccessful() and result.testsRun else 1


if __name__ == "__main__":
    raise SystemExit(main())
