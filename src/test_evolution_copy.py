"""Local transfer of a single synthetic experiment. No network or external data."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import evolution_batch as batch
import evolution_copy as transfer
import evolution_market as market
import test_evolution_batch as fixture
from test_verify_evolution_matrix import report, snapshot


class CopyTests(unittest.TestCase):
    def setUp(self):
        case = fixture.BatchTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.pin = case.plan()
        self.target = case.work / "опыт 1"
        self.enterContext(patch.object(market, "MONTHS", ("2019-01",)))
        for symbol, digest in case.ids.items():
            path = case.folder / "markets" / digest
            path.mkdir(parents=True)
            name = symbol.replace("/", "") + "-1h-2019-01.zip"
            for filename in ("manifest.json", name, name + ".CHECKSUM"):
                (path / filename).write_bytes(filename.encode())
        self.enterContext(patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "1"}))

    def copy(self, state, *, error=None, target=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = transfer.main(["--root", str(self.case.root), self.pin, str(target or self.target),
                                  "--expect", state["progressSha256"]])
        self.assertEqual(list(self.case.work.glob(".copy-*")), [])
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()), (2, "", "BATCH_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def test_selects_only_referenced_files_and_replays_new_root(self):
        state = self.case.invoke("run", self.pin, "--limit", 3)
        visible = self.case.root
        for extra in ("cache/file", "latest/BTC", "batches/other/input", "studies/old/report.json",
                      "plans/unused/plan.json", "batches/" + self.pin + "/notes"):
            path = self.case.folder / extra
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"unrelated")
        before = snapshot(visible)
        self.case.calc.reset_mock()
        result = self.copy(state)
        self.assertEqual(result["status"], "BATCH_COPIED")
        self.assertFalse(result["accepted"])
        self.assertEqual((result["files"], result["verifiedMarkets"], result["verifiedStudies"]), (28, 6, 3))
        self.assertEqual(result["nextStudy"], state["nextStudy"])
        self.assertEqual(self.case.calc.call_count, 3)
        for call in self.case.calc.call_args_list:
            self.assertNotEqual(call.args[0], visible)
        paths = [p for p in self.target.rglob("*") if p.is_file()]
        self.assertEqual(len(paths), 28)
        self.assertEqual(sum(p.stat().st_size for p in paths), result["bytes"])
        for path in paths:
            self.assertEqual(path.read_bytes(), (visible / path.relative_to(self.target)).read_bytes())
            self.assertNotEqual(path.read_bytes(), b"unrelated")
        self.assertFalse((self.target / "evolution" / "writer.lock").exists())
        self.assertEqual(snapshot(visible), before)
        visible.rename(self.case.work / "old")
        resumed = batch.resume(self.target, self.pin, 18, expected=state["progressSha256"])
        self.assertEqual((resumed["computed"], resumed["remaining"]), (15, 0))

    def test_empty_batch_copies_all_markets_and_no_studies(self):
        state = self.case.invoke("status", self.pin)
        self.case.load.reset_mock()
        result = self.copy(state)
        self.assertEqual((result["files"], result["verifiedStudies"]), (19, 0))
        self.assertEqual(self.case.load.call_count, 6)
        self.case.calc.assert_not_called()
        self.assertEqual(batch.resume(self.target, self.pin), state)

    def test_complete_batch_preserves_index_and_has_no_new_work(self):
        state = self.case.invoke("run", self.pin, "--limit", 18)
        result = self.copy(state)
        self.assertEqual(result["files"], 74)
        self.assertEqual(result["indexSha256"], state["indexSha256"])
        self.assertEqual(batch.resume(self.target, self.pin, 18), dict(state, computed=0))

    def test_all_studies_without_final_index_stay_unpublished_until_resume(self):
        state = self.case.invoke("run", self.pin, "--limit", 18)
        final = self.case.path / "complete"
        final.rename(self.case.work / "outside")
        result = self.copy(state)
        self.assertIsNone(result["indexSha256"])
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(batch.resume(self.target, self.pin, 18), dict(state, computed=0))

    def test_stale_mark_cannot_include_unrequested_reports(self):
        state = self.case.invoke("run", self.pin)
        self.case.invoke("run", self.pin)
        with patch.object(transfer, "collect", side_effect=AssertionError("unexpected read")):
            self.copy(state, error="PROGRESS_MISMATCH")
        self.assertFalse(self.target.exists())

    def test_missing_pending_market_leaves_no_partial_copy(self):
        state = self.case.invoke("run", self.pin)
        path = self.case.folder / "markets" / self.case.ids["ADA/USDT"]
        (path / "ADAUSDT-1h-2019-01.zip.CHECKSUM").unlink()
        self.copy(state, error="MARKET_INVALID ADA/USDT")
        self.assertFalse(self.target.exists())

    def test_invalid_last_market_discards_staged_files_before_any_replay(self):
        state = self.case.invoke("run", self.pin)
        self.case.calc.reset_mock()
        self.case.load.side_effect = [[], [], [], [], [], ValueError("private path")]
        self.copy(state, error="MARKET_INVALID ADA/USDT")
        self.case.calc.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_missing_or_changed_progress_is_never_replaced_by_current_state(self):
        state = self.case.invoke("run", self.pin)
        for value in ("", "X" * 64):
            self.copy(dict(state, progressSha256=value), error="INVALID_INPUT")
        (self.case.path / "parts" / "01").rename(self.case.work / "lost")
        self.copy(state, error="PROGRESS_MISMATCH")
        self.assertFalse(self.target.exists())

    def test_new_and_existing_targets_inside_the_source_are_refused(self):
        state = self.case.invoke("status", self.pin)
        before = snapshot(self.case.work)
        for path in (self.case.root, self.case.folder / "new", self.case.root / ".." / self.case.root.name / "new"):
            self.copy(state, target=path, error="COPY_TARGET")
        self.assertEqual(snapshot(self.case.work), before)

    def test_destination_created_during_replay_is_never_replaced(self):
        state = self.case.invoke("run", self.pin)

        def compete(_, plan):
            self.target.mkdir()
            return report(plan)

        self.case.calc.side_effect = compete
        self.copy(state, error="COPY_TARGET")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_low_space_before_writing_and_before_publication(self):
        state = self.case.invoke("run", self.pin)
        ok, full = SimpleNamespace(free=2**30), SimpleNamespace(free=0)
        with patch.object(batch.shutil, "disk_usage", return_value=full), patch.object(
            tempfile, "TemporaryDirectory", side_effect=AssertionError("no staging")
        ):
            self.copy(state, error="DISK_LIMIT")
        with patch.object(batch.shutil, "disk_usage", side_effect=[ok, full]):
            self.copy(state, error="DISK_LIMIT")
        self.assertFalse(self.target.exists())

    def test_disk_full_during_rename_is_reported_without_private_path(self):
        state = self.case.invoke("status", self.pin)
        with patch.object(transfer, "publish_new", side_effect=OSError(errno.ENOSPC, "private path")):
            self.copy(state, error="DISK_LIMIT")
        self.assertFalse(self.target.exists())

    def test_replay_failure_discards_staging_and_keeps_source(self):
        state = self.case.invoke("run", self.pin)
        before = snapshot(self.case.root)
        self.case.calc.side_effect = ValueError("private path")
        self.copy(state, error="REPLAY_FAILED BTC/USDT 1h")
        self.assertFalse(self.target.exists())
        self.assertEqual(snapshot(self.case.root), before)

    def test_replay_cannot_publish_a_changed_staged_market(self):
        state = self.case.invoke("run", self.pin)

        def change(root, plan):
            manifest = next((root / "evolution" / "markets").glob("*/manifest.json"))
            manifest.write_bytes(b"!" * manifest.stat().st_size)
            return report(plan)

        self.case.calc.side_effect = change
        self.copy(state, error="COPY_MISMATCH")
        self.assertFalse(self.target.exists())

    def test_replay_cannot_publish_an_unlisted_directory(self):
        state = self.case.invoke("run", self.pin)

        def change(root, plan):
            (root / "evolution" / "batches" / self.pin / "extra").mkdir()
            return report(plan)

        self.case.calc.side_effect = change
        self.copy(state, error="COPY_MISMATCH")
        self.assertFalse(self.target.exists())

    def test_replay_cannot_ignore_changed_source_archives(self):
        state = self.case.invoke("run", self.pin)

        def change(root, plan):
            next((self.case.folder / "markets").glob("*/*.zip")).unlink()
            return report(plan)

        self.case.calc.side_effect = change
        self.copy(state, error="COPY_MISMATCH")
        self.assertFalse(self.target.exists())

    def test_source_progress_during_replay_cancels_publication(self):
        state = self.case.invoke("run", self.pin)

        def advance(root, plan):
            if root != self.case.root:
                batch.resume(self.case.root, self.pin, 1)
            return report(plan)

        self.case.calc.side_effect = advance
        self.copy(state, error="CHECKPOINT_CHANGED")
        self.assertFalse(self.target.exists())
        self.assertEqual(self.case.invoke("status", self.pin)["completed"], 2)


if __name__ == "__main__":
    unittest.main()
