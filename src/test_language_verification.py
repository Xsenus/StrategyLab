"""An explicit request to replay a language study must never start a new one."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import language_lab as lab


class VerificationModeTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder) / "missing"
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def invoke(self, *args):
        with patch.object(lab.sys, "argv", ["language_lab.py", "--root", str(self.root), *args]):
            return lab.main()

    def test_empty_or_repeated_verify_never_starts_an_experiment(self):
        for args in (
            ["--verify="],
            ["--verify", ""],
            ["--verify"],
            ["--verify", "2020-02-29", "--verify", ""],
            ["--verify", "2020-02-29", "--verify", "2020-03-01"],
        ):
            with self.subTest(args=args), patch.object(lab, "run", return_value={}) as run:
                with self.assertRaises(SystemExit) as exc:
                    self.invoke(*args)
                self.assertEqual(exc.exception.code, 2)
                run.assert_not_called()

    def test_only_omitting_verify_selects_a_new_experiment(self):
        with patch.object(lab, "run", return_value={}) as run:
            self.assertEqual(self.invoke("--verify", "2020-02-29"), 0)
            run.assert_called_once_with(self.root, "2020-02-29", verify_only=True)
            run.reset_mock()
            self.assertEqual(self.invoke(), 0)
            run.assert_called_once()
            self.assertIs(run.call_args.kwargs["verify_only"], False)

    def test_absent_report_and_invalid_dates_cannot_create_a_workspace(self):
        with patch.object(lab, "latest", side_effect=AssertionError):
            for day in ("2021-02-29", "20200229", "2020-W09-6", "2020-02-29"):
                with self.subTest(day=day):
                    self.assertEqual(self.invoke("--verify", day), 3)
                    self.assertFalse(self.root.exists())
