"""L35. Distinguish the archived journal from a new run on the same synthetic bars."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_history  # noqa: E402
import lean_diagnosis as audit  # noqa: E402
import compare_lean  # noqa: E402
import dataset  # noqa: E402
import lean_replay  # noqa: E402
from vision import encode, sha  # noqa: E402


class LeanDiagnosis(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(dataset, "download", side_effect=AssertionError("download")))
        base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = base / "архив LEAN"
        profiles = demo_history.create(cls.root)
        cls.version = profiles["validation"]["dataset"]
        cls.dev = profiles["development"]["dataset"]
        cls.lean = cls.root / "reports" / "lean"
        cls.reports = cls.root / "reports" / "comparison"
        cls.clean = lean_replay.replay(cls.root, cls.version, validation=True)
        good = cls.lean / cls.clean
        manifest = json.loads((good / "manifest.json").read_bytes())
        # A second pinned archive with one bad signal on the last day of
        # the last scenario. Do not round-trip CLR balances through float.
        raw = (good / "ETH.json").read_bytes()
        start = raw.rindex(b'"signal":') + len(b'"signal":')
        edited = raw[:start] + (b"false" if raw[start] == ord("0") else b"true") + raw[start + 1:]
        manifest["files"]["ETH.json"] = sha(edited)
        body = encode(manifest)
        cls.original = sha(body)
        dataset.publish(cls.lean / cls.original, {
            "manifest.json": body, "BTC.json": (good / "BTC.json").read_bytes(), "ETH.json": edited,
        })
        result = compare_lean.compare(cls.root, cls.original)
        if (result["status"], result["differences"]) != ("BLOCKED", 1):
            raise AssertionError(result)
        cls.comparison = result["digest"]
        cls.saved = cls.reports / cls.comparison / "comparison.json"
        (cls.root / "validation/latest").write_bytes(b"ignore me")

    def flags(self, digest=None, case=36, day="2023-12-31"):
        return ["--root", str(self.root), "--comparison", digest or self.comparison,
                "--case", str(case), "--day", day]

    def reject(self, code, **changes):
        with (patch.object(compare_lean, "diagnose", side_effect=AssertionError("new engine run")),
              patch.object(compare_lean, "publish", side_effect=AssertionError("publication")),
              patch.object(lean_replay, "publish", side_effect=AssertionError("publication")),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            status = audit.main(self.flags(**changes))
        self.assertEqual((status, out.getvalue(), json.loads(err.getvalue())), (3, "", {"error": code}))

    def test_archived_signal_persists_but_a_new_lean_run_is_clean(self):
        paths = [self.saved, *(self.lean / self.original).iterdir()]
        before = [(sha(p.read_bytes()), p.stat().st_mtime_ns) for p in paths]
        p = subprocess.run([sys.executable, "-I", "-B", audit.__file__, *self.flags()],
                           capture_output=True, text=True, timeout=90)
        self.assertEqual((p.returncode, p.stderr), (4, ""))
        result = json.loads(p.stdout)
        self.assertEqual((result["status"], result["demo"], result["disclosure_authorized"]),
                         ("BLOCKED", True, False))
        self.assertEqual((result["archived_replay"], result["dataset"], result["original"]),
                         (self.original, self.version, self.comparison))
        self.assertEqual((result["case"], result["index"], result["day"], result["symbol"]),
                         (36, 1955, "2023-12-31", "ETH/USDT"))
        self.assertEqual(result["archived_fields"], ["signal"])
        self.assertTrue(result["archived_reproduced"])
        self.assertFalse(result["same_build"] or result["reproduced"])
        self.assertEqual(result["current_fields"], [])
        fresh = json.loads((self.reports / result["current"] / "comparison.json").read_bytes())
        self.assertEqual((fresh["status"], fresh["replay"]), ("MATCH", self.clean))
        self.assertEqual([(sha(p.read_bytes()), p.stat().st_mtime_ns) for p in paths], before)

    def test_previous_python_error_disappears_even_on_archived_journal(self):
        replay = lean_replay.replay(self.root, self.dev)
        real = compare_lean.decisions

        def changed(prices, family, period, validation):
            signals = real(prices, family, period, validation)
            if family == "sma" and period == 20:
                signals[129] = 1 - signals[129]
            return signals

        with patch.object(compare_lean, "decisions", changed):
            old = compare_lean.compare(self.root, replay)
        result = audit.diagnose(self.root, old["digest"], 1, "2019-01-01")
        self.assertTrue(result["same_build"])
        self.assertIn("signal", result["original_fields"])
        self.assertFalse(result["archived_reproduced"] or result["reproduced"])
        self.assertEqual((result["status"], result["archived_fields"]), ("BLOCKED", []))

    def test_missing_archive_bad_hash_or_shared_file_never_runs_lean(self):
        folder = self.lean / self.original
        hidden = folder.rename(self.lean / "away")
        try:
            self.reject("LEAN_DIAGNOSIS_INVALID")
            self.assertFalse(folder.exists())
        finally:
            hidden.rename(folder)
        profile = self.root / "validation"
        version = profile / "versions" / self.version / "manifest.json"
        pair = json.loads(version.read_bytes())["series"]["ETH/USDT"]
        snapshot = profile / "snapshots" / pair["id"]
        for path in (self.saved, folder / "manifest.json", folder / "BTC.json", folder / "ETH.json",
                     version, snapshot / "source.csv", snapshot / "bars.csv"):
            with self.subTest(path=path.name):
                raw = path.read_bytes()
                try:
                    path.write_bytes(raw + b" ")
                    self.reject("DIGEST_MISMATCH")
                finally:
                    path.write_bytes(raw)
        other = self.root / "shared"
        other.hardlink_to(folder / "ETH.json")
        try:
            self.reject("RELEASE_CONFLICT")
        finally:
            other.unlink()

    def test_invalid_selection_or_changed_original_row_stops_before_replay(self):
        for case in (0, 1, 37):
            self.reject("LEAN_DAY" if case == 1 else "LEAN_CASE", case=case)
        for day in ("2023-12-30", "20231231", "2024-01-01"):
            self.reject("LEAN_DAY", day=day)
        for change in ({"index": 1955.0}, {"close": "0"}, {"lean": {}}):
            saved = json.loads(self.saved.read_bytes())
            saved["cases"][-1]["issues"][0].update(change)
            body = encode(saved)
            dataset.publish(self.reports / sha(body), {"comparison.json": body})
            self.reject("LEAN_BAR", digest=sha(body))

    def test_inconsistent_summary_cannot_start_a_fresh_run(self):
        original = json.loads(self.saved.read_bytes())
        for edits, code in (({"status": "MATCH"}, "LEAN_CASE"), ({"mode": "live"}, "LEAN_PROFILE"),
                            ({"differences": True}, "LEAN_COMPARISON_INVALID"),
                            ({"first_error": "2021-01-01"}, "LEAN_COMPARISON_INVALID"),
                            ({"bars": 39419}, "LEAN_COMPARISON_INVALID"),
                            ({"replay": "../latest"}, "INVALID_ID")):
            body = encode(dict(original, **edits))
            dataset.publish(self.reports / sha(body), {"comparison.json": body})
            self.reject(code, digest=sha(body))

    def test_all_covers_both_symbols_in_one_run_and_stays_blocked(self):
        folder = self.lean / self.original
        raw = (folder / "BTC.json").read_bytes()
        start = raw.rindex(b'"signal":') + len(b'"signal":')
        edited = raw[:start] + b"false" + raw[start + 1:]
        manifest = json.loads((folder / "manifest.json").read_bytes())
        manifest["files"]["BTC.json"] = sha(edited)
        body = encode(manifest)
        dataset.publish(self.lean / sha(body), {
            "manifest.json": body, "BTC.json": edited, "ETH.json": (folder / "ETH.json").read_bytes(),
        })
        digest = compare_lean.compare(self.root, sha(body))["digest"]
        with (patch.object(lean_replay, "replay", wraps=lean_replay.replay) as replay,
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(audit.main(self.flags(digest)[:4] + ["--all"]), 4)
        replay.assert_called_once_with(self.root, self.version, validation=True)
        result = json.loads(out.getvalue())
        self.assertEqual((result["status"], result["disclosure_authorized"]), ("BLOCKED", False))
        self.assertEqual((result["original_count"], result["archived_count"], result["current_count"]), (2, 2, 0))
        self.assertEqual([r["case"] for r in result["rows"]], [18, 36])
        for row in result["rows"]:
            self.assertEqual((row["archived"], row["current"]), ("REPRODUCED", "DISAPPEARED"))
            self.assertEqual(row["archived_fields"], ["signal"])

    def test_all_rejects_duplicate_bars_and_invalid_tail_before_replay(self):
        for duplicate in (True, False):
            saved = json.loads(self.saved.read_bytes())
            issues = saved["cases"][-1]["issues"]
            if duplicate:
                issues.append(issues[0])
                saved["differences"] += 1
            else:
                issues[0]["lean"]["signal"] = 1
            body = encode(saved)
            dataset.publish(self.reports / sha(body), {"comparison.json": body})
            with (patch.object(lean_replay, "replay", side_effect=AssertionError("rerun")),
                  self.assertRaisesRegex(audit.DataError, "LEAN_BAR")):
                audit.diagnose_all(self.root, sha(body))

    def test_all_keeps_new_issues_even_if_original_disappears(self):
        real = compare_lean.decisions

        def changed(prices, family, period, validation):
            signals = real(prices, family, period, validation)
            if family == "sma" and period == 20:
                signals[-2] = 1 - signals[-2]
            return signals

        with patch.object(compare_lean, "decisions", changed):
            result = audit.diagnose_all(self.root, self.comparison)
        self.assertTrue(any(row["current"] == "NEW" for row in result["rows"]))
        self.assertEqual(result["rows"][-1]["current"], "DISAPPEARED")
        self.assertEqual(result["current_count"], sum(bool(r["current_fields"]) for r in result["rows"]))
