"""Offline end-to-end rehearsal with the actual daily importer and LEAN."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_rehearsal as demo  # noqa: E402
import vision  # noqa: E402


class DemoRehearsal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.enterClassContext(patch.object(demo.dataset, "download", side_effect=AssertionError("download")))
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        stage = cls.base / "runs" / "demo-rehearsal"
        out = io.StringIO()
        with redirect_stdout(out):
            code = demo.main(["--destination", str(stage)])
        if code:
            raise AssertionError("Rehearsal failed")
        cls.created = json.loads(out.getvalue())
        cls.digest = cls.created["manifestSha256"]
        cls.root = stage.rename(cls.base / "перенос demo")
        cls.index = cls.root / demo.MANIFEST
        cls.manifest = json.loads(cls.index.read_bytes())

    def test_decision_dashboard_preserves_pinned_files_and_receipt(self):
        import lab_view

        info = self.manifest
        output = self.base / "results.html"
        result = lab_view.render(self.root / "data", [info["search"]],
                                 decision=("demo", info["packet"], info["receipt"]), output=output)
        self.assertIs(result["demo"], True)
        self.assertEqual(result["variants"], 36)
        page = output.read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), page)
        data = json.loads(page.split('id="data">')[1].split("</script>")[0])
        self.assertEqual(vision.sha(data["decision"]["entry"].encode()), info["receipt"])
        self.assertEqual(data["decision"]["bars"], 39420)
        self.assertEqual(demo.verify(self.root, self.digest), info)

    def test_operator_recovers_without_rule_files_and_finds_the_planted_fee(self):
        import recovery_drill as drill

        target = self.base / "восстановление отчёта"
        args = ["--rehearsal", str(self.root), "--sha256", self.digest, "--destination", str(target),
                "--exercise-queue"]
        recover = drill.recover_report.restore
        calls = []

        def inspect(backup, digest, destination):
            calls.append(sorted(p.name for p in (backup / "search" / digest).iterdir()))
            return recover(backup, digest, destination)

        with patch.object(drill.recover_report, "restore", side_effect=inspect), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(drill.main(args), 0)
        self.assertEqual(calls, [["summary.json"], ["BTC-sma-20.json", "summary.json"]])
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "DEMO_RECOVERY_VERIFIED")
        self.assertEqual(result["report"], self.manifest["search"])
        self.assertEqual((result["scope"], result["files"], result["scenarios"]), ("demo", 46, 108))
        self.assertIs(result["databaseChecked"], False)
        self.assertEqual([step["state"] for step in result["isolatedQueue"]],
                         ["OPEN", "STOPPED", "STOPPED", "OPEN", "OPEN"])
        self.assertIs(result["accepted"], False)
        self.assertEqual(result["plantedDifference"], dict(scope="day", field="trade.fee",
                                                           day="2021-01-01", variant="BTC-sma-20"))
        self.assertEqual(drill.recover_report.verify_restored(target, result["report"])["status"], "VERIFIED")
        self.assertEqual(demo.verify(self.root, self.digest), self.manifest)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(drill.main(args), 3)
        self.assertEqual(json.loads(err.getvalue())["error"], "DRILL_DESTINATION")

    def test_operator_cannot_write_inside_evidence_or_publish_incomplete_restores(self):
        import recovery_drill as drill

        for src, dest in ((self.root, self.root / "new"), (self.root / "data-kit", self.root / "peer")):
            with self.assertRaisesRegex(vision.DataError, "DRILL_DESTINATION"):
                drill.exercise(src, self.digest, dest)
            self.assertFalse(dest.exists())
        dest = self.base / "failed drill"
        with self.assertRaises(vision.DataError):
            drill.exercise(self.root, "a" * 64, dest)
        with (patch.object(drill.recover_report, "restore", return_value={"status": "BLOCKED"}),
              self.assertRaisesRegex(vision.DataError, "DRILL_REPLAY")):
            drill.exercise(self.root, self.digest, dest)
        self.assertFalse(dest.exists())
        self.assertFalse(list(self.base.glob(".drill-*")))

    def test_operator_queue_uses_only_private_cwd_and_checks_the_persisted_gate(self):
        import recovery_drill as drill

        folder = self.base / "test gate"
        folder.mkdir()
        def forged_status(args, **kwargs):
            self.assertEqual(kwargs["cwd"], folder / "queue")
            self.assertEqual(kwargs["env"]["STRATEGYLAB_DATABASE"], "strategylab_test")
            self.assertNotIn("STRATEGYLAB_PASSWORD", kwargs["env"])
            self.assertEqual(args[-2:], ["--queue", "status"])
            return drill.subprocess.CompletedProcess(args, 0, b"strategylab_test OPEN")

        with (patch.dict(drill.os.environ, STRATEGYLAB_PASSWORD="synthetic"),
              patch.object(drill.subprocess, "run", side_effect=forged_status),
              self.assertRaisesRegex(vision.DataError, "DRILL_QUEUE")):
            drill.queue_cycle(folder)

    def test_real_match_refusal_and_verified_restore(self):
        meta = self.manifest
        self.assertEqual(self.created["status"], "DEMO_REHEARSED")
        self.assertEqual(vision.sha(self.index.read_bytes()), self.digest)
        self.assertEqual(meta["scope"], "demo")
        self.assertEqual(meta["protocol"], demo.search.PLAN_SHA)
        self.assertIs(meta["disclosureAuthorized"], False)
        self.assertIs(meta["holdoutRead"], False)
        self.assertEqual((meta["decision"], meta["checkedRules"]), ("NO_CANDIDATE", 12))
        self.assertEqual((meta["backup"], meta["restored"]), ("BACKUP_VERIFIED", "VERIFIED"))
        self.assertEqual(meta["development"]["fills"], 414)
        for name, end, scenarios, bars in (("development", "2020-12-31", 32, 23392),
                                           ("validation", "2023-12-31", 36, 39420)):
            part = meta[name]
            self.assertEqual((part["last"], part["scenarios"], part["bars"]), (end, scenarios, bars))
            self.assertEqual((part["status"], part["differences"]), ("MATCH", 0))
            for folder, key, file in (("lean", "replay", "manifest.json"),
                                      ("comparison", "comparison", "comparison.json")):
                self.assertEqual(meta["files"][f"data/reports/{folder}/{part[key]}/{file}"], part[key])
        for relative in ("", "data", "data/validation", "backup", "restored"):
            folder = self.root / relative
            self.assertEqual((folder / demo.DEMO).read_bytes(), demo.LABEL)
            with self.assertRaisesRegex(vision.DataError, "^DECISION_SCOPE$"):
                demo.journal.check_scope(folder, "research")
        self.assertEqual(meta["files"]["backup/decision.json"], meta["receipt"])
        for relative in ("data", "restored"):
            item = demo.journal.verify(self.root / relative, meta["packet"], "demo", meta["receipt"])
            self.assertEqual(item["checked_rules"], 12)
            self.assertEqual(item["comparison"], meta["validation"]["comparison"])

    def test_reopen_after_move_is_read_only_and_needs_no_build(self):
        def state():
            return {p.relative_to(self.root).as_posix(): p.stat().st_mtime_ns
                    for p in self.root.rglob("*") if p.is_file()}

        before = state()
        self.assertEqual(set(before), {demo.MANIFEST, *self.manifest["files"]})
        self.assertNotIn(str(self.base), self.index.read_text())
        out = io.StringIO()
        with (patch.object(demo.subprocess, "run", side_effect=AssertionError("child process")),
              patch.object(demo.search, "search", side_effect=AssertionError("calculation")),
              redirect_stdout(out)):
            self.assertEqual(demo.main(["--verify", str(self.root), "--sha256", self.digest]), 0)
        self.assertEqual(json.loads(out.getvalue()), dict(self.created, status="DEMO_VERIFIED"))
        self.assertEqual(before, state())

    def test_file_damage_is_rejected_before_opening_a_journal(self):
        meta = self.manifest
        for name in ("data/reports/decisions.sqlite3", "restored/reports/decisions.sqlite3",
                     "data/validation/" + demo.DEMO, "backup/decision.json",
                     f"data/reports/lean/{meta['development']['replay']}/BTC.json",
                     f"data/search/{meta['search']}/bootstrap.json"):
            with self.subTest(name=name):
                path = self.root / name
                raw = path.read_bytes()
                try:
                    path.write_bytes(raw + b" ")
                    with (patch.object(demo.journal, "verify", side_effect=AssertionError("SQLite")),
                          self.assertRaisesRegex(vision.DataError, "^DEMO_CONTENTS$")):
                        demo.verify(self.root, self.digest)
                finally:
                    path.write_bytes(raw)

    def test_sidecars_and_extra_files_are_never_ignored(self):
        for name in ("data/reports/decisions.sqlite3-wal", "restored/reports/decisions.sqlite3-journal",
                     "unlisted.txt"):
            with self.subTest(name=name):
                path = self.root / name
                try:
                    path.touch(exist_ok=False)
                    with self.assertRaisesRegex(vision.DataError, "^DEMO_(JOURNAL|CONTENTS)$"):
                        demo.verify(self.root, self.digest)
                finally:
                    path.unlink()

    def test_no_links_even_with_identical_bytes(self):
        path = self.root / "restored" / demo.DEMO
        raw = path.read_bytes()
        path.unlink()
        try:
            try:
                path.symlink_to(self.root / demo.DEMO)
            except (OSError, NotImplementedError):
                self.skipTest("Cannot create symlinks here")
            with self.assertRaisesRegex(vision.DataError, "^RELEASE_CONFLICT$"):
                demo.verify(self.root, self.digest)
        finally:
            path.unlink(missing_ok=True)
            path.write_bytes(raw)

    def test_wrong_pin_and_rehashed_claims_fail(self):
        with self.assertRaisesRegex(vision.DataError, "^DIGEST_MISMATCH"):
            demo.verify(self.root, "0" * 64)
        original = self.index.read_bytes()
        try:
            for change in ({"scope": "research"}, {"holdoutRead": 0}, {"checkedRules": 11},
                           {"disclosureAuthorized": True}):
                with self.subTest(change=change):
                    raw = vision.encode(dict(self.manifest, **change))
                    self.index.write_bytes(raw)
                    with self.assertRaisesRegex(vision.DataError, "^DEMO_INDEX$"):
                        demo.verify(self.root, vision.sha(raw))
        finally:
            self.index.write_bytes(original)

    def test_no_overwrite_or_scope_switch_and_verification_requires_pin(self):
        with (redirect_stderr(io.StringIO()) as err,
              patch.object(demo, "rehearse", side_effect=AssertionError("unexpected creation"))):
            self.assertEqual(demo.main(["--destination", str(self.root)]), 3)
            self.assertEqual(json.loads(err.getvalue())["error"], "DEMO_DESTINATION")
            for args in (["--verify", str(self.root)], ["--destination", "new", "--scope", "research"],
                         ["--destination", "new", "--sha256", self.digest]):
                with self.assertRaises(SystemExit) as caught:
                    demo.main(args)
                self.assertEqual(caught.exception.code, 2)

    def test_blocked_comparison_stops_before_packet_and_cleans_stage(self):
        folder = self.base / "failure"
        folder.mkdir()
        with (patch.object(demo.demo_history, "create", return_value=self.manifest),
              patch.object(demo.history, "backtest", return_value={"report": "unused/report.md"}),
              patch.object(demo.search, "search", return_value=self.manifest["search"]),
              patch.object(demo.lean_replay, "replay", return_value="a" * 64),
              patch.object(demo.compare_lean, "compare", return_value={"status": "BLOCKED"}),
              patch.object(demo.review_packet, "prepare", side_effect=AssertionError("review")),
              redirect_stderr(io.StringIO()) as err):
            self.assertEqual(demo.main(["--destination", str(folder / "unpublished")]), 3)
            self.assertEqual(json.loads(err.getvalue()), {"error": "DEMO_COMPARISON", "scope": "demo"})
        self.assertEqual(list(folder.iterdir()), [])
