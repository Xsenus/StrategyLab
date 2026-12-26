"""Run the offline Web report selection and download regression probe."""

from pathlib import Path
import shutil
import subprocess
import unittest


class ReportSwitch(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for the Web fixture")
    def test_failed_open_retry_and_late_replies(self):
        subprocess.run(["node", str(Path(__file__).with_name("report_switch.cjs"))],
                       check=True, timeout=15)
