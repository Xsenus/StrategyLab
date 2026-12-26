"""Run the platform unittest modules and surface individual failures in GitHub Checks."""
from pathlib import Path
import os
import sys
import unittest


def escape(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main():
    # The tests use the same sibling imports as 'python -m unittest' in tests/.
    sys.path.insert(0, str(Path.cwd()))
    suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for test, detail in result.failures + result.errors:
            message = f"{test.id()}\n{detail[-4000:]}"
            print(f"::error::{escape(message)}")
    return 0 if result.wasSuccessful() and result.testsRun else 1


if __name__ == "__main__":
    raise SystemExit(main())
