"""Offline recovery of a pinned paper session, including an archived prefix."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fleet
import fleet_paper as paper
import fleet_recovery as recovery
from search_checkpoint import compact
from test_fleet_paper import ASSETS, pack, report
from test_verify_evolution_matrix import snapshot
from vision import sha


class FleetRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home / "source"
        self.dest = self.home / "copy with spaces"
        self.enterContext(patch.dict(os.environ, {"STRATEGYLAB_RESERVE_MIB": "1"}))
        for module, name in ((paper.quotes, "poll"), (paper.quotes, "ticker"), (paper, "run"),
                             (fleet.market, "load"), (fleet.market, "sync"), (fleet, "evaluate")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))
        base = self.source / "fleet"
        self.data = report()
        plan = fleet.plan(ASSETS, "5m", 7, 12, dict(BTC="a"*64, ETH="b"*64))
        self.data["plan"] = plan
        self.study = sha(compact(self.data))
        self.plan = base / "plans" / sha(compact(plan)) / "plan.json"
        self.saved = base / "studies" / self.study / "report.json"
        for file, value in ((self.plan, plan), (self.saved, self.data)):
            file.parent.mkdir(parents=True)
            file.write_bytes(compact(value))
        self.relative = Path("fleet") / "paper" / self.study
        self.folder = self.source / self.relative
        engine = paper.Paper(self.folder, self.study, self.data)
        engine.commit(pack(0, paper.WARMUP))
        self.start = engine.head
        engine.commit(pack(1, 1))
        self.middle = engine.head
        engine.commit(pack(4, 3))
        self.head = engine.head
        # Freeze the earlier balances before the engine advances its accounts.
        self.view = json.loads(compact(engine.view()))
        self.view_pin = sha(compact(self.view))
        engine.commit(pack(6, 2))
        self.current = engine.head

    def event(self, head):
        return self.folder / "events" / head / "event.json"

    def invoke(self, *args, root=None, head=None, error=None):
        root = root or self.source
        initial = snapshot(root)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = recovery.main(["--root", str(root), self.study, head or self.head, *map(str, args)])
        self.assertEqual(snapshot(root), initial)
        self.assertFalse(any(self.home.glob(".fleet-copy-*")))
        if error:
            self.assertEqual((code, out.getvalue(), err.getvalue().strip()),
                             (2, "", "FLEET_RECOVERY_FAILED " + error))
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def reject(self, code, **kwargs):
        self.invoke("--copy-to", self.dest, error=code, **kwargs)
        self.assertFalse(self.dest.exists())

    def test_standalone_copy_uses_only_selected_prefix_and_works_without_source(self):
        (self.folder / "status.json").write_text("stale")
        (self.folder.parent / "rate-limit").write_text("123456789")
        (self.folder.parent / "writer.lock").touch()
        self.event(self.current).write_bytes(b"corrupt later batch")
        before = self.invoke()
        self.assertEqual(before["status"], "FLEET_SESSION_VERIFIED")
        result = self.invoke("--copy-to", self.dest)
        self.assertEqual(result, dict(before, status="FLEET_SESSION_COPIED"))
        self.assertEqual((result["files"], result["events"], result["steps"]), (6, 3, 4))
        self.assertFalse(result["accepted"])
        self.assertEqual(result["viewSha256"], self.view_pin)
        self.assertEqual(set(result["accounts"]), set(paper.ARMS))
        self.assertEqual(paper.pointer(self.folder), self.current)
        self.assertEqual(paper.pointer(self.dest / self.relative), self.head)
        self.assertEqual(sum(f.stat().st_size for f in self.dest.rglob("*") if f.is_file()), result["bytes"])
        self.source.rename(self.home / "detached")
        checked = self.invoke("--check-copy", root=self.dest)
        self.assertEqual(checked, dict(before, status="FLEET_COPY_VERIFIED"))
        engine = paper.Paper(self.dest / self.relative, self.study, fleet.read(self.dest, self.study))
        engine.restore(self.head)
        self.assertEqual(engine.view(), self.view)
        self.assertTrue(engine.commit(pack(6, 2)))
        self.assertEqual(engine.head, self.current)

    def test_missing_source_pointer_does_not_break_historical_selection(self):
        (self.folder / "head").unlink()
        initial = self.invoke("--copy-to", self.dest, head=self.start)
        self.assertEqual((initial["files"], initial["events"], initial["steps"]), (4, 1, 0))

    def test_head_rollback_is_detected_even_when_earlier_prefix_replays(self):
        self.invoke("--copy-to", self.dest)
        (self.dest / self.relative / "head").write_text(self.middle, encoding="ascii")
        self.assertEqual(self.invoke(root=self.dest, head=self.middle)["steps"], 1)
        self.invoke("--check-copy", root=self.dest, error="HEAD_MISMATCH")

    def test_copy_check_rejects_stray_files_and_empty_directories(self):
        self.invoke("--copy-to", self.dest)
        other = self.dest / "fleet" / "paper" / "other"
        other.mkdir()
        self.invoke("--check-copy", root=self.dest, error="INVENTORY_MISMATCH")
        other.rmdir()
        (self.dest / self.relative / "status.json").write_bytes(b"{}")
        self.invoke("--check-copy", root=self.dest, error="INVENTORY_MISMATCH")

    def test_missing_middle_or_tail_event_does_not_publish(self):
        self.event(self.middle).unlink()
        self.reject("MISSING")
        self.event(self.head).unlink()
        self.reject("MISSING")

    def test_corrupted_event_fails_before_publication(self):
        self.event(self.start).write_bytes(b"{}")
        self.reject("PAPER_DIGEST")

    def altered_head(self, **patches):
        event = json.loads(self.event(self.head).read_bytes())
        event.update(patches)
        raw = compact(event)
        name = self.event(sha(raw))
        name.parent.mkdir()
        name.write_bytes(raw)
        return sha(raw)

    def test_self_consistent_digest_with_wrong_balances_cannot_pass_replay(self):
        self.reject("PAPER_REPLAY", head=self.altered_head(accounts={}))

    def test_resume_and_copy_legacy_prefix_without_rewriting_events(self):
        for version in ("3e6cc9303a946a552ba5439f989cad9ca6887736b0e55fda109e47778b9f0c40",
                        "94bd95368ecf20e951c0a54cf09f34ed1e05f5c5cf43f67cb3fb143c84dc3536"):
            with self.subTest(version=version):
                old = paper.Paper(self.folder, self.study, self.data)
                old.code["fleet_paper"] = version
                old.commit(pack(0, paper.WARMUP))
                old.commit(pack(1, 1))
                before = self.event(old.head).read_bytes()
                resumed = paper.Paper(self.folder, self.study, self.data)
                resumed.restore(old.head)
                self.assertEqual(resumed.view(), old.view())
                resumed.commit(pack(4, 3))
                event = json.loads(self.event(resumed.head).read_bytes())
                self.assertEqual(event["code"]["fleet_paper"], fleet.code_hash("fleet_paper"))
                self.assertEqual(event["previous"], old.head)
                result = self.invoke("--copy-to", self.home / version, head=resumed.head)
                self.assertEqual(result["viewSha256"], sha(compact(dict(self.view, head=resumed.head))))
                self.assertEqual(self.event(old.head).read_bytes(), before)

    def test_legacy_replay_still_checks_quotes_code_and_balances(self):
        code = dict(fleet_paper="3e6cc9303a946a552ba5439f989cad9ca6887736b0e55fda109e47778b9f0c40",
                    fleet_quotes=fleet.code_hash("fleet_quotes"))
        old = paper.Paper(self.folder, self.study, self.data)
        old.code = code
        old.commit(pack(0, paper.WARMUP))
        old.commit(pack(1, 1))
        self.head = old.head
        self.reject("PAPER_REPLAY", head=self.altered_head(accounts={}))
        self.reject("PAPER_VERSION", head=self.altered_head(code=dict(code, fleet_quotes="0"*64)))
        self.reject("PAPER_VERSION", head=self.altered_head(code=dict(code, fleet_paper="0"*64)))

    def test_wrong_code_version_is_not_silently_migrated(self):
        self.reject("PAPER_VERSION", head=self.altered_head(code={}))

    def test_wrong_session_and_invalid_predecessor_fail(self):
        self.reject("WRONG_SESSION", head=self.altered_head(study="f"*64))
        self.reject("INVALID_ID", head=self.altered_head(previous="../unrelated"))

    def test_report_and_plan_fail_independently(self):
        self.plan.write_bytes(b"{}")
        self.reject("FLEET_PLAN")
        self.saved.write_bytes(b"{}")
        self.reject("FLEET_DIGEST")

    def test_nonempty_and_empty_destinations_are_preserved(self):
        self.dest.mkdir()
        self.invoke("--copy-to", self.dest, error="TARGET_EXISTS")
        self.assertFalse(list(self.dest.iterdir()))
        file = self.dest / "keep"
        file.write_text("before")
        self.invoke("--copy-to", self.dest, error="TARGET_EXISTS")
        self.assertEqual(file.read_text(), "before")

    def test_rejects_nested_targets_and_parent_traversal(self):
        self.invoke("--copy-to", self.source / "inside", error="TARGET_INSIDE_SOURCE")
        self.invoke("--copy-to", self.source / ".." / "sibling", error="TARGET_PATH")
        self.assertFalse((self.home / "sibling").exists())

    def test_competing_creator_keeps_its_directory(self):
        original = recovery.publish_new

        def race(staged, dest, code):
            dest.mkdir()
            original(staged, dest, code)

        with patch.object(recovery, "publish_new", side_effect=race):
            self.invoke("--copy-to", self.dest, error="TARGET_EXISTS")
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_disk_reserve_and_write_failure_leave_no_copy(self):
        with patch.object(recovery, "disk_limit", return_value=2**63):
            self.reject("DISK_LIMIT")
            self.assertEqual(self.invoke()["steps"], 4)
        with patch.object(recovery, "publish_new", side_effect=OSError(errno.ENOSPC, "full")):
            self.reject("DISK_LIMIT")

    def test_size_and_chain_caps_are_checked_before_replay(self):
        with patch.object(recovery, "MAX_BYTES", self.saved.stat().st_size):
            self.reject("COPY_SIZE")
        with patch.object(paper, "MAX_STEPS", 1):
            self.reject("CHAIN_LIMIT")

    def test_modified_staging_pointer_is_caught_before_publish(self):
        original = recovery.replay

        def change(root, *args, **kwargs):
            (root / self.relative / "head").write_bytes(self.start.encode())
            return original(root, *args, **kwargs)

        with patch.object(recovery, "replay", side_effect=change):
            self.reject("HEAD_MISMATCH")

    def test_check_copy_rejects_event_changed_while_replaying(self):
        self.invoke("--copy-to", self.dest)
        signals = fleet.signals

        def change(*args):
            event = self.dest / self.event(self.middle).relative_to(self.source)
            event.write_bytes(b"{}")
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            with self.assertRaisesRegex(recovery.RecoveryError, "^PAPER_DIGEST$"):
                recovery.run(self.dest, self.study, self.head, check_copy=True)

    def test_replay_rechecks_pointer_before_publication(self):
        signals = fleet.signals

        def change(*args):
            stage = next(self.home.glob(".fleet-copy-*"))
            (stage / self.relative / "head").write_bytes(self.start.encode())
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            self.reject("HEAD_MISMATCH")

    def test_replay_rechecks_exact_inventory_before_publication(self):
        signals = fleet.signals

        def change(*args):
            stage = next(self.home.glob(".fleet-copy-*"))
            (stage / self.relative / "extra").mkdir()
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            self.reject("INVENTORY_MISMATCH")

    def test_selected_source_event_changed_during_copy_blocks_publication(self):
        signals = fleet.signals
        event = self.event(self.middle)
        raw = event.read_bytes()

        def change(*args):
            event.write_bytes(b"!" + raw[1:])
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            with self.assertRaisesRegex(recovery.RecoveryError, "^PAPER_DIGEST$"):
                recovery.run(self.source, self.study, self.head, copy_to=self.dest)
        self.assertEqual(event.read_bytes(), b"!" + raw[1:])
        self.assertFalse(self.dest.exists())
        self.assertFalse(any(self.home.glob(".fleet-copy-*")))

    def test_selected_source_plan_lost_during_copy_blocks_publication(self):
        signals = fleet.signals

        def change(*args):
            self.plan.unlink()
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            with self.assertRaises(FileNotFoundError):
                recovery.run(self.source, self.study, self.head, copy_to=self.dest)
        self.assertFalse(self.plan.exists())
        self.assertFalse(self.dest.exists())
        self.assertFalse(any(self.home.glob(".fleet-copy-*")))

    def test_later_source_pointer_does_not_invalidate_selected_prefix(self):
        signals = fleet.signals
        pointer = self.folder / "head"
        pointer.write_bytes(self.head.encode())

        def change(*args):
            pointer.write_bytes(self.current.encode())
            return signals(*args)

        with patch.object(fleet, "signals", side_effect=change):
            copied = recovery.run(self.source, self.study, self.head, copy_to=self.dest)
        self.assertEqual(copied["viewSha256"], self.view_pin)
        self.assertEqual(paper.pointer(self.folder), self.current)
        self.assertEqual(paper.pointer(self.dest / self.relative), self.head)

    def test_expect_view_verifies_the_same_state_in_all_modes(self):
        pin = ("--expect-view", self.view_pin)
        original = self.invoke()
        self.assertEqual(self.invoke(*pin), original)
        result = self.invoke("--copy-to", self.dest, *pin)
        self.assertEqual(result, dict(original, status="FLEET_SESSION_COPIED"))
        self.source.rename(self.home / "detached")
        checked = self.invoke(*pin, "--check-copy", root=self.dest)
        self.assertEqual(checked, dict(original, status="FLEET_COPY_VERIFIED"))

    def test_wrong_view_blocks_copy_before_publication(self):
        other = self.invoke(head=self.middle)["viewSha256"]
        self.assertNotEqual(other, self.view_pin)
        self.invoke("--expect-view", other, error="VIEW_MISMATCH")
        with patch.object(recovery, "publish_new", side_effect=AssertionError("premature publication")):
            self.invoke("--copy-to", self.dest, "--expect-view", other, error="VIEW_MISMATCH")
        self.assertFalse(self.dest.exists())

    def test_wrong_view_rejects_an_otherwise_valid_copy(self):
        self.invoke("--copy-to", self.dest)
        self.invoke("--check-copy", "--expect-view", "0" * 64, root=self.dest, error="VIEW_MISMATCH")
        self.assertEqual(self.invoke("--check-copy", root=self.dest)["viewSha256"], self.view_pin)

    def test_malformed_view_rejected_before_io(self):
        with patch.object(recovery, "inventory", side_effect=AssertionError("unexpected read")), \
                patch.object(recovery, "TemporaryDirectory", side_effect=AssertionError("unexpected write")):
            for value in ("", "a" * 63, "g" * 64, "../private", "0" * 64 + " "):
                with self.subTest(value=value):
                    self.invoke("--copy-to", self.dest, "--expect-view", value, error="INVALID_ID")
        self.assertFalse(self.dest.exists())
