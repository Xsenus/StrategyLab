"""Read a pre-decimal synthetic publication without executing archived code.

Fixture provenance: dd7fdeca60f18e9eafb4d3614477f0e762c2a0c3 (LF sources),
Python 3.11.18 and NumPy 2.4.4. Use that revision's test_morning.MorningTests
job for 2026-12-22. In each test_night.candles() series add 75 to close, high
and low at indices TRAIN_END::29 to exercise repeated entries and exits.
Save compact({"test": True, "jobs": [job]}) as state.json, run morning.generate
and observe_receipt at 03:00 UTC that day. The gzip payload is compact JSON
mapping each .json and .md relative POSIX path to its original UTF-8 text.
"""

from datetime import date
import gzip
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
from lab_view import read_series  # noqa: E402
from morning import verify_observation  # noqa: E402
from search import compact  # noqa: E402
from vision import DataError, sha  # noqa: E402

FIXTURE = HERE / "fixtures" / "legacy-research-dd7fdec.json.gz"
PAYLOAD_SHA = "afa61715f8b64d0439d3aaa85eebb185ff0491c3c0ab20edd361d12e0abdfaa5"


class LegacyReports(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        payload = gzip.decompress(FIXTURE.read_bytes())
        self.assertEqual(sha(payload), PAYLOAD_SHA)
        for name, text in json.loads(payload).items():
            path = self.root / name
            self.assertTrue(path.resolve().is_relative_to(self.root))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        self.state = self.root / "state.json"
        self.key = json.loads(self.state.read_bytes())["jobs"][0]["digest"]
        self.folder = self.root / "search" / self.key
        self.proof, = (self.root / "morning-observations").iterdir()

    def verify(self):
        return verify_observation(self.root, self.state, sha(self.state.read_bytes()),
                                  date(2026, 12, 22), False, self.proof.name)

    def test_original_series_and_observation(self):
        series = read_series(self.root, self.key)
        self.assertEqual(sha(series["summary"].encode()), self.key)
        self.assertEqual(len(series["variants"]), 6)
        for name, body in series["variants"].items():
            self.assertEqual(body.encode(), (self.folder / (name + ".json")).read_bytes())
        checked = self.verify()
        self.assertIs(checked["verified"], True)
        self.assertEqual(checked["status"], "COMPLETE")
        self.assertEqual(checked["receipt"], json.loads((self.proof / "observed.json").read_bytes())["receipt"])

    def test_rehashed_fingerprint_or_ledger_cannot_relax_reconciliation(self):
        # Preserve the archived arithmetic only for its original producer.
        # Even a one-ULP edit must fail before the morning receipt comparison.
        for field in ("fingerprint", "fee", "quantity", "cash"):
            with self.subTest(field=field):
                report = json.loads((self.folder / "summary.json").read_bytes())
                row = report["rows"][0]
                name = row["id"] + ".json"
                detail = json.loads((self.folder / name).read_bytes())
                if field == "fingerprint":
                    report[field] = "0" * 64
                else:
                    trade = detail["trades"][1 if field == "cash" else 0]
                    trade[field] = math.nextafter(trade[field], math.inf)
                    row["hash"] = sha(compact(detail))
                key = sha(compact(report))
                changed = shutil.copytree(self.folder, self.folder.parent / key)
                (changed / "summary.json").write_bytes(compact(report))
                (changed / name).write_bytes(compact(detail))
                state = json.loads(self.state.read_bytes())
                state["jobs"][0]["digest"] = key
                self.state.write_bytes(compact(state))
                with self.assertRaisesRegex(DataError, "VIEW_ACCOUNT"):
                    read_series(self.root, key)
                with self.assertRaisesRegex(DataError, "MORNING_ACCOUNT"):
                    self.verify()
