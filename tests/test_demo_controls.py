"""Exercise the full offline handoff from a synthetic refusal to six restored accounts."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import control_review  # noqa: E402
import demo_controls as controls  # noqa: E402
import demo_kit  # noqa: E402
import vision  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402


def inventory(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, sha(p.read_bytes()))
            for p in root.rglob("*") if p.is_file()}


class DemoControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        source = cls.base / "source"
        output = cls.base / "destination"
        cls.original, cls.pin = controls.demo.create(source)
        cls.before = inventory(source)
        # Neither a new .NET calculation nor fallback SIM-A/B candles are allowed.
        cls.enterClassContext(patch.object(controls.demo.subprocess, "run", side_effect=AssertionError("child")))
        cls.enterClassContext(patch.object(controls.paper, "series", side_effect=AssertionError("fallback")))
        with redirect_stdout(StringIO()) as out:
            code = controls.main(["--rehearsal", str(source), "--sha256", cls.pin, "--destination", str(output)])
        if code:
            raise AssertionError("Controls rehearsal failed")
        cls.created = json.loads(out.getvalue())
        cls.digest = cls.created["manifestSha256"]
        cls.root = output.rename(cls.base / "перенос #1")
        cls.source = source.rename(cls.base / "disconnected")
        cls.index = cls.root / controls.MANIFEST
        cls.manifest = json.loads(cls.index.read_bytes())

    def test_diagnose_rejects_wrong_control_pin_before_any_environment_detail(self):
        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            shutil.copytree(self.root, root / demo_kit.CONTROLS)
            shutil.copytree(self.source, root / demo_kit.DATA)
            before = inventory(root)
            wrong = sha(b"wrong pin")
            self.assertNotEqual(wrong, self.digest)
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                code = demo_kit.main(["verify", "--root", str(root), "--sha256", wrong, "--diagnose"])
            self.assertEqual((code, out.getvalue(), json.loads(err.getvalue())),
                             (2, "", {"error": "DIGEST_MISMATCH"}))
            self.assertEqual(inventory(root), before)

    def replace(self, path, raw):
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        path.write_bytes(raw)
        return sha(raw)

    def test_compare_against_pinned_m1_and_export_all_six_accounts(self):
        output = self.base / "results.html"
        before = inventory(self.root)
        args = ["--controls", str(self.root), "--rehearsal", str(self.source),
                "--sha256", self.digest, "--html", str(output)]
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(control_review.main(args), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(inventory(self.root), before)
        self.assertEqual(inventory(self.source), self.before)
        self.assertEqual(result["verifiedRows"], 4386)
        self.assertEqual(result["calendarDays"], 0)
        self.assertFalse(result["accepted"] or result["disclosureAuthorized"] or result["holdoutRead"])
        raw = output.read_bytes()
        self.assertEqual(result.pop("view")["sha256"], sha(raw))
        self.assertNotIn(str(self.base).encode(), raw)
        data = json.loads(raw.split(b'id="data">')[1].split(b"</script>")[0])
        self.assertEqual(data["summary"], result)
        self.assertEqual(len(data["rows"]), 6)
        for item in result["accounts"]:
            self.assertLess(item["maxAbsDeltaUsdt"], 1e-9)
            rows = data["rows"][item["stream"]]
            self.assertEqual(len(rows), 731)
            start = item["checkpoint"]["days"]
            self.assertEqual([row[1] for row in rows[start-1:start+1]], ["2019-12-31", "2020-01-01"])
        self.assertEqual(control_review.render(result, data["rows"]), raw)
        with self.assertRaisesRegex(DataError, "CONTROL_HTML_PATH"):
            control_review.save_html(self.root / "review.html", raw,
                                     protected=[self.root, self.source], code="CONTROL_HTML")
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            self.assertEqual(control_review.main(args[:-3] + ["0" * 64]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("DIGEST_MISMATCH", err.getvalue())
        self.assertEqual(output.read_bytes(), raw)

    def test_control_mismatch_identifies_first_event_and_trace_line(self):
        account = self.manifest["accounts"][2]
        report = json.loads((self.root / account["report"]).read_bytes())
        file = self.source / "data/reports" / self.original["development"]["report"] / "trace.csv"
        trace = control_review.scenarios(file.read_bytes())[account["symbol"], account["rule"]]
        n = 365
        line = trace[n][0]
        for field, replacement in (("day", "2019-01-01"), ("target", 2), ("action", "MARK"),
                                   ("cost", "1"), ("cash", "9"), ("quantity", "12"),
                                   ("drawdown_pct", "999"), ("equity", "NaN")):
            with self.subTest(field=field):
                restored = dict(report, rows=report["rows"].copy())
                restored["rows"][n] = dict(report["rows"][n], **{field: replacement})
                message = f"CONTROL_DIVERGED BTC/USDT sma20 2020-01-01 {line} {field}"
                with self.assertRaisesRegex(DataError, message):
                    control_review.reconcile(account, restored, trace)
        with self.assertRaisesRegex(DataError, "CONTROL_ROWS"):
            control_review.reconcile(account, report, trace[:-1])

    def test_control_review_returns_safe_json_if_sqlite_cannot_open(self):
        output = self.base / "unavailable.html"
        args = ["--controls", str(self.root), "--rehearsal", str(self.source),
                "--sha256", self.digest, "--html", str(output)]
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("private path")), \
                redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            self.assertEqual(control_review.main(args), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue()), {"error": "CONTROL_INPUT"})
        self.assertFalse(output.exists())

    def test_standalone_readonly_verification_without_original_or_calendar(self):
        self.assertEqual(inventory(self.source), self.before)
        self.assertEqual(sha(self.index.read_bytes()), self.digest)
        self.assertNotIn(str(self.base), self.index.read_text())
        self.assertEqual(self.created["status"], "DEMO_CONTROLS_REHEARSED")
        self.assertEqual(self.manifest["rehearsalSha256"], self.pin)
        self.assertEqual(self.manifest["dataset"], self.original["development"]["dataset"])
        for field in ("packet", "receipt", "decision"):
            self.assertEqual(self.manifest[field], self.original[field])
        self.assertEqual(self.manifest["decision"], "NO_CANDIDATE")
        self.assertEqual(self.manifest["calendarDays"], 0)
        for field in ("accepted", "holdoutRead", "disclosureAuthorized"):
            self.assertIs(self.manifest[field], False)
        before = inventory(self.root)
        with patch.object(controls.demo, "verify", side_effect=AssertionError("original")), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(controls.main(["--verify", str(self.root), "--sha256", self.digest]), 0)
        self.assertEqual(json.loads(out.getvalue()), dict(self.created, status="DEMO_CONTROLS_VERIFIED"))
        self.assertEqual(inventory(self.root), before)

    def test_each_account_matches_a_single_uninterrupted_replay_and_standard_export(self):
        accounts = self.manifest["accounts"]
        self.assertEqual(len(accounts), 6)
        self.assertEqual([a["fills"] for a in accounts], [0, 1, 17, 0, 1, 18])
        for (symbol, rule), row in zip(controls.ACCOUNTS, accounts, strict=True):
            with self.subTest(symbol=symbol, rule=rule):
                self.assertEqual((row["symbol"], row["rule"]), (symbol + "/USDT", rule))
                self.assertEqual((row["days"], row["comparison"], row["differences"]), (731, "MATCH", 0))
                self.assertIs(row["complete"], True)
                self.assertEqual((row["checkpoint"]["days"], row["checkpoint"]["last_day"]),
                                 (365, "2019-12-31"))
                folder = self.root / "accounts" / f"{symbol}-{rule}"
                raw = (self.root / row["report"]).read_bytes()
                self.assertEqual(sha(raw), row["digest"])
                page = self.root / row["html"]
                self.assertEqual(sha(page.read_bytes()), page.parent.name)
                with closing(sqlite3.connect(":memory:")) as db:
                    stream = controls.paper.Journal(db, *controls.paper.inputs(
                        folder, self.manifest["dataset"], symbol, rule))
                    stream.apply("replay")
                    self.assertEqual(stream.head, row["head"])
                    self.assertEqual(encode(controls.review(stream)), raw)
                saved = controls.recovery.execute(folder, row["head"], row["digest"])
                self.assertEqual((saved["mode"], saved["playback"], saved["status"]),
                                 ("DEMO", "accelerated", "VERIFIED"))

    def test_invalid_pins_and_overlapping_destinations_never_start_replay(self):
        target = self.base / "unused"
        with patch.object(controls, "restart", side_effect=AssertionError("replayed")):
            for pin in ("../latest", "0" * 64):
                with self.assertRaises(DataError):
                    controls.create(self.source, pin, target)
                with self.assertRaises(DataError):
                    controls.verify(self.root, pin)
            for dest in (self.root, self.source / "new" / "nested", self.base / "bad" / ".." / "other"):
                with self.assertRaisesRegex(DataError, "CONTROLS_DESTINATION"):
                    controls.create(self.source, self.pin, dest)
        self.assertFalse(target.exists())
        self.assertFalse((self.source / "new").exists())
        self.assertEqual(inventory(self.source), self.before)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            controls.main(["--verify", str(self.root), "--sha256", self.digest, "--destination", str(target)])

    def test_pending_review_cannot_enter_the_demo_controls_route(self):
        target = self.base / "pending"
        with patch.object(controls.demo, "verify", return_value=dict(self.original, decision="PENDING_REVIEW")), \
                self.assertRaisesRegex(DataError, "CONTROLS_DECISION"):
            controls.create(self.source, self.pin, target)
        self.assertFalse(target.exists())

    def test_partial_or_divergent_results_prevent_publication_and_leave_source_untouched(self):
        review = controls.review
        target = self.base / "blocked"
        for change in (dict(complete=False), dict(status="DIVERGED", differences=1)):
            def altered(stream):
                result = review(stream)
                return dict(result, **change) if result["complete"] else result

            with self.subTest(change=change), patch.object(controls, "review", altered), \
                    self.assertRaisesRegex(DataError, "CONTROLS_COMPARISON"):
                controls.create(self.source, self.pin, target)
            self.assertFalse(target.exists())
            self.assertFalse(list(self.base.glob(".controls-*")))
        self.assertEqual(inventory(self.source), self.before)

    def test_rehashed_checkpoint_and_claims_cannot_change_the_reference(self):
        for change, code in ((dict(head="1" * 64), "CONTROLS_CHECKPOINT"), (None, "CONTROLS_INDEX")):
            edited = deepcopy(self.manifest)
            if change:
                edited["accounts"][0]["checkpoint"].update(change)
            else:
                edited.update(accepted=True, calendarDays=30)
            pin = self.replace(self.index, encode(edited))
            with self.subTest(change=change), self.assertRaisesRegex(DataError, code):
                controls.verify(self.root, pin)

    def test_reissued_source_requires_the_same_files_and_refusal(self):
        for path in ("backup/decision.json", f"data/versions/{self.manifest['dataset']}/manifest.json"):
            source = deepcopy(self.original)
            source["files"][path] = "0" * 64
            pin = self.replace(self.root / controls.demo.MANIFEST, encode(source))
            digest = self.replace(self.index, encode(dict(self.manifest, rehearsalSha256=pin)))
            with self.subTest(path=path), self.assertRaisesRegex(DataError, "CONTROLS_SOURCE"):
                controls.verify(self.root, digest)

    def test_updating_inventory_cannot_replace_a_decision(self):
        name = "backup/decision.json"
        path = self.root / name
        body = encode(dict(json.loads(path.read_bytes()), disclosure_authorized=True))
        changed = deepcopy(self.manifest)
        changed["files"][name] = self.replace(path, body)
        digest = self.replace(self.index, encode(changed))
        with self.assertRaisesRegex(DataError, "DECISION_RECEIPT"):
            controls.verify(self.root, digest)

    def test_rehashed_database_still_requires_the_complete_original_chain(self):
        name = "accounts/BTC-cash/paper/demo.sqlite3"
        path = self.root / name
        self.addCleanup(path.write_bytes, path.read_bytes())
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM paper_event WHERE seq=366")
        changed = deepcopy(self.manifest)
        changed["files"][name] = sha(path.read_bytes())
        digest = self.replace(self.index, encode(changed))
        with self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
            controls.verify(self.root, digest)

    def test_reserved_destination_is_preserved_after_last_verification(self):
        publish = controls.publish_new
        target = self.base / "reserved"

        def compete(stage, destination, code):
            self.assertTrue((stage / controls.MANIFEST).is_file())
            destination.mkdir()
            (destination / "first").write_bytes(b"retained")
            publish(stage, destination, code)

        with patch.object(controls, "publish_new", compete), self.assertRaisesRegex(
                DataError, "CONTROLS_DESTINATION"):
            controls.create(self.source, self.pin, target)
        self.assertEqual(list(target.iterdir()), [target / "first"])
        self.assertEqual((target / "first").read_bytes(), b"retained")
        self.assertFalse(list(self.base.glob(".controls-*")))

    def test_changed_or_linked_files_fail_before_sqlite_and_cli_returns_no_success(self):
        name = self.manifest["accounts"][0]["html"]
        path = self.root / name
        alias = self.base / "external"
        alias.hardlink_to(path)
        try:
            with self.assertRaisesRegex(DataError, "RELEASE_CONFLICT"):
                controls.verify(self.root, self.digest)
        finally:
            alias.unlink()
        self.replace(path, b"changed")
        with patch.object(controls.sqlite3, "connect", side_effect=AssertionError("SQLite")), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(controls.main(["--verify", str(self.root), "--sha256", self.digest]), 3)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue())["error"], "CONTROLS_CONTENTS")
