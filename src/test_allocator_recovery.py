"""Exercise allocator recovery without quotes, network access or model files."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import allocator as app
import allocator_recovery as recovery
import pm_market as market
from search_checkpoint import compact
from test_pm_market import candle
from vision import sha


def issue(root, length):
    day = (market.START + timedelta(days=length)).isoformat()

    def download(client, names, first, end):
        result = {}
        for j, asset in enumerate(names or sorted(market.CANDIDATES)[:52]):
            rows = []
            for i in range(first, end):
                raw = candle(i, 100 + j)
                price = 1000 + (i * (j + 7)) % 131 + i * (j % 3)
                raw[1:5] = [str(price)] * 4
                raw[7] = str(price * (100 + j))
                rows.append(raw)
            result[asset] = rows
        return result

    with (
        patch.object(app, "stamp", return_value=day),
        patch.object(market, "_clock"),
        patch.object(market, "_download", side_effect=download),
        patch.object(market.http.client, "HTTPSConnection"),
    ):
        return app.run(root, False)


def replace_record(folder, edit):
    item = json.loads((folder / "report.json").read_bytes())
    edit(item)
    data = compact(item)
    (folder / "report.json").write_bytes(data)
    (folder / "sha256").write_text(sha(data), encoding="ascii")
    return sha(data)


class Recovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(
            patch("socket.socket.connect", side_effect=AssertionError("network"))
        )
        cls.source = Path(
            cls.enterClassContext(tempfile.TemporaryDirectory())
        ).resolve()
        cls.first, cls.pin = issue(cls.source, 248)
        cls.last, cls.head = issue(cls.source, 251)
        cls.day = cls.last["day"]
        cls.early = cls.first["day"]

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "source"
        self.copy = base / "Новая копия"
        self.folder = self.root / "allocator"
        shutil.copytree(self.source, self.root)
        self.index = self.folder / "market" / "days" / self.day / "sha256"
        self.enterContext(
            patch.object(app.ai, "advisor", side_effect=AssertionError("model"))
        )
        self.enterContext(
            patch.object(market, "sync", side_effect=AssertionError("sync"))
        )

    def verify(self, **kwargs):
        return recovery.run(self.root, self.day, self.head, **kwargs)

    def assert_rejected(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.verify(copy_to=self.copy)
        self.assertFalse(self.copy.exists())
        self.assertEqual(list(self.root.parent.glob(".allocator-copy-*")), [])

    def test_detached_copy_repairs_indexes_and_replays_both_accounts(self):
        old = self.folder / "market" / "days" / self.early / "sha256"
        old.write_bytes(self.last["snapshot"].encode())
        self.index.unlink()
        (self.folder / "market" / "retry").write_text("123")
        result = self.verify(copy_to=self.copy)
        self.assertEqual(result["repairedIndexes"], [self.early, self.day])
        self.assertEqual(
            (result["reports"], result["blocks"], result["files"]), (2, 9, 21)
        )
        self.assertFalse(result["accepted"])
        self.assertFalse(self.index.exists())
        self.assertEqual(old.read_text(), self.last["snapshot"])
        shutil.rmtree(self.root)
        restored = recovery.run(self.copy, self.day, self.head, check_copy=True)
        self.assertEqual(restored["status"], "ALLOCATOR_COPY_VERIFIED")
        self.assertEqual(restored["repairedIndexes"], [])
        self.assertEqual(restored["attempts"], 96)
        for label in ("paper", "shadow"):
            self.assertEqual(restored["accounts"][label]["steps"], 3)
            for key, value in restored["accounts"][label].items():
                self.assertEqual(value, self.last[label][key])
        market_dir = self.copy / "allocator" / "market"
        self.assertFalse((market_dir / "retry").exists())
        self.assertEqual(market._prior(market_dir, self.day)[0], self.last["snapshot"])

    def test_old_head_excludes_later_issues_and_unrelated_files(self):
        (self.root / "unrelated.txt").write_text("not copied")
        bad = self.folder / "reports" / self.day / "report.json"
        bad.write_bytes(b"corrupt")
        result = recovery.run(self.root, self.early, self.pin, copy_to=self.copy)
        self.assertEqual(result["reports"], 1)
        self.assertEqual(app.days(self.copy / "allocator"), [self.early])
        self.assertFalse((self.copy / "unrelated.txt").exists())
        self.assertFalse(
            (self.copy / "allocator" / "market" / "days" / self.day).exists()
        )

    def test_wrong_head(self):
        self.head = "0" * 64
        self.assert_rejected("HEAD_MISMATCH")

    def test_older_report_and_its_replaced_receipt_do_not_match_chain(self):
        replace_record(self.folder / "reports" / self.early, lambda r: r.update(bars=0))
        self.assert_rejected("PM_CHAIN")

    def test_cycle_is_rejected(self):
        self.head = replace_record(
            self.folder / "reports" / self.day, lambda r: r.update(previousDay=self.day)
        )
        self.assert_rejected("PM_CHAIN")

    def test_old_plan_with_consistent_sidecar_is_still_recomputed(self):
        replace_record(
            self.folder / "plans" / self.early, lambda r: r["plan"].update(seed=1)
        )
        self.assert_rejected("PM_PLAN")

    def test_no_plan_written_when_early_plan_is_missing(self):
        path = self.folder / "plans" / self.early
        shutil.rmtree(path)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = recovery.main(["--root", str(self.root), self.day, self.head])
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertEqual(
            err.getvalue().strip(),
            f"ALLOCATOR_RECOVERY_FAILED MISSING {self.early} plan",
        )
        self.assertFalse(path.exists())

    def test_missing_index_fails_read_only_check(self):
        self.index.unlink()
        with self.assertRaisesRegex(ValueError, "PM_MARKET_INDEX"):
            self.verify()
        self.assertFalse(self.index.exists())

    def test_market_block_is_verified_before_replay(self):
        block = next((self.folder / "market" / "blocks").glob("*/data.json"))
        block.write_bytes(b"{}")
        self.assert_rejected("PM_MARKET_DIGEST")

    def test_incompatible_source_version(self):
        with patch.object(app, "code", return_value={}):
            self.assert_rejected("PM_VERSION")

    def test_recomputed_account_differs_even_if_last_report_was_rehashed(self):
        self.head = replace_record(
            self.folder / "reports" / self.day, lambda r: r["shadow"].update(cash=0)
        )
        self.assert_rejected("PM_REPLAY")

    def test_mismatch_at_end_of_replay_aborts_publication(self):
        def changed(stage, pins):
            (stage / "allocator" / "market" / "days" / self.day / "sha256").write_bytes(
                b"0" * 64
            )
            return self.last

        with patch.object(recovery, "rebuild", side_effect=changed):
            self.assert_rejected("PM_MARKET_INDEX")

    def test_exact_copy_rejects_unexpected_empty_directory(self):
        (self.root / "unexpected").mkdir()
        with self.assertRaisesRegex(ValueError, "INVENTORY_MISMATCH"):
            self.verify(check_copy=True)

    def test_disk_reserve(self):
        with patch.dict(os.environ, STRATEGYLAB_RESERVE_MIB="9999999999"):
            self.assert_rejected("DISK_LIMIT")

    def test_total_limit(self):
        with patch.object(recovery, "MAX_BYTES", 30):
            self.assert_rejected("COPY_SIZE")

    def test_existing_destination_or_nested_directory(self):
        self.copy.mkdir()
        with self.assertRaisesRegex(ValueError, "TARGET_EXISTS"):
            self.verify(copy_to=self.copy)
        with self.assertRaisesRegex(ValueError, "TARGET_INSIDE_SOURCE"):
            self.verify(copy_to=self.root / "nested")
        self.assertFalse((self.root / "nested").exists())

    def test_concurrent_destination_is_not_overwritten(self):
        def collide(stage, pins):
            self.copy.mkdir()
            (self.copy / "keep").write_text("original")
            return self.last

        with patch.object(recovery, "rebuild", side_effect=collide):
            with self.assertRaisesRegex(ValueError, "TARGET_EXISTS"):
                self.verify(copy_to=self.copy)
        self.assertEqual((self.copy / "keep").read_text(), "original")
        self.assertFalse((self.copy / "allocator").exists())

    def test_source_links_are_not_copied(self):
        os.link(self.index, self.root / "hardlink")
        self.assert_rejected("RELEASE_CONFLICT")


if __name__ == "__main__":
    unittest.main()
