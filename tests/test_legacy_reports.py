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
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
from lab_view import read_series, render  # noqa: E402
from morning import prepare, verify_observation  # noqa: E402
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

    def reissue(self, report):
        body = compact(report)
        key = sha(body)
        folder = self.folder.parent / key
        shutil.copytree(self.folder, folder)
        (folder / "summary.json").write_bytes(body)
        return key

    def export(self, day, *series):
        pins = (day, self.state, sha(self.state.read_bytes()))
        result = render(self.root, series, morning=pins)
        page = Path(result["html"]).read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), page)
        self.assertNotIn("private-canary", page)
        data = json.loads(page.split('id="data">')[1].split("</script>")[0])
        self.assertIs(data["demo"], True)
        self.assertEqual(sha(data["morning"]["receipt"].encode()), data["morning"]["digest"])
        return data, json.loads(data["morning"]["receipt"])

    def test_evening_and_missed_job_use_only_selected_state(self):
        state = json.loads(self.state.read_bytes())
        state["private"] = "private-canary"
        self.state.write_bytes(compact(state))
        data, note = self.export("2026-12-22")
        self.assertEqual(note["status"], "COMPLETE")
        self.assertEqual(len(note["ideas"]), 6)
        self.assertEqual(data["series"][0]["digest"], self.key)
        self.assertEqual(len(data["series"]), 1)
        missed, note = self.export("2026-12-23")
        self.assertEqual(note["status"], "absent")
        self.assertIsNone(note["paidCalls"])
        self.assertEqual(missed["series"], [])
        self.assertIsNone(missed["decision"])

    @unittest.skipUnless(shutil.which("node"), "Node.js required for the offline morning fixture")
    def test_morning_numbers_link_to_exact_idea_and_job_summary(self):
        pages = []
        for day, ids in (("2026-12-22", []), ("2026-12-23", []), ("2026-12-23", [self.key])):
            pins = (day, self.state, sha(self.state.read_bytes()))
            pages.append(render(self.root, ids, morning=pins)["html"])
        subprocess.run(["node", str(HERE / "lab_night_trace.cjs"), *pages], check=True, timeout=15)

    def test_missed_test_night_can_only_compare_bound_legacy_reports(self):
        data, note = self.export("2026-12-23", self.key)
        self.assertIsNone(note["job"])
        self.assertEqual(data["series"][0]["digest"], self.key)
        saved = json.loads(self.state.read_bytes())
        for field, value in (("digest", "0" * 64), ("dataset", "0" * 64), ("variants", 3)):
            altered = dict(saved, jobs=[dict(saved["jobs"][0], **{field: value})])
            self.state.write_bytes(compact(altered))
            with self.subTest(field=field), self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
                self.export("2026-12-23", self.key)
        self.state.write_bytes(compact(dict(saved, test=False)))
        with self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
            pins = ("2026-12-23", self.state, sha(self.state.read_bytes()))
            render(self.root, [self.key], True, morning=pins)

    def test_demo_flag_cannot_mix_non_test_night_with_synthetic_results(self):
        state = json.loads(self.state.read_bytes())
        self.state.write_bytes(compact(dict(state, test=False)))
        pins = ("2026-12-22", self.state, sha(self.state.read_bytes()))
        self.assertTrue(render(self.root, [], True, morning=pins)["demo"])
        report = json.loads((self.folder / "summary.json").read_bytes())
        for row in report["rows"]:
            row["proposal"]["source"] = "DEMO · indicators.py · 2019"
        demo = self.reissue(dict(report, source="DEMO · StrategyLab"))
        self.assertTrue(render(self.root, [demo])["demo"])
        for flag in (False, True):
            with self.subTest(flag=flag), self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
                render(self.root, [demo], flag, morning=pins)

    def test_morning_and_view_reject_conflicting_source_labels_even_with_fresh_pins(self):
        state = json.loads(self.state.read_bytes())
        state["test"] = False
        for field, change in (
            ("proposal", dict(source="DEMO · indicators.py · 2019")),
            ("proposal", dict(source="  demo · indicators.py")),
            ("proposal", dict(demo=True)),
            ("proposal", dict(demo=0)),
            ("summary", dict(source="DEMO · StrategyLab")),
            ("summary", dict(demo=True)),
        ):
            report = json.loads((self.folder / "summary.json").read_bytes())
            target = report if field == "summary" else report["rows"][-1]["proposal"]
            target.update(change)
            key = self.reissue(report)
            state["jobs"][0]["digest"] = key
            raw = compact(state)
            self.state.write_bytes(raw)
            with self.subTest(field=field, change=change):
                with self.assertRaisesRegex(DataError, "MORNING_SOURCE"):
                    prepare(self.root, self.state, sha(raw), date(2026, 12, 22), False)
                with self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
                    render(self.root, [key])
                with self.assertRaisesRegex(DataError, "MORNING_SOURCE"):
                    render(self.root, [], True, morning=("2026-12-22", self.state, sha(raw)))
        self.assertFalse((self.root / "views").exists())

    def test_refuse_wrong_pin_or_mismatched_idea_identity(self):
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            render(self.root, [], morning=("2026-12-22", self.state, "a" * 64))
        summary = json.loads((self.folder / "summary.json").read_bytes())
        summary["rows"][0]["proposal"]["passport"]["semanticKey"] = "0" * 64
        body = compact(summary)
        key = sha(body)
        self.folder.rename(self.folder.parent / key)
        (self.folder.parent / key / "summary.json").write_bytes(body)
        with self.assertRaisesRegex(DataError, "TRIAL_KEY"):
            render(self.root, [key])
        self.assertFalse((self.root / "views").exists())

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
