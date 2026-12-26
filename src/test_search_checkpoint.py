"""Kill and resume an ordinary search without network access or a registry."""

import errno
import io
import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import search
import search_storage as storage
from vision import DAY, START, STOP, SYMBOLS, VALIDATION_END, DataError, sha

EXPLORE = dict(search.FIXED, mode="explore", family="sma", symbol="BTC",
               min=5, max=14, step=1)
VERSION = "a" * 64


def candles(end=STOP):
    return {symbol: [
        dict(day_utc=str(START + i * DAY), close=str(100 + (i % 9)), tradable="true")
        for i in range((end - START).days)
    ] for symbol in SYMBOLS}


def interrupted(n):
    def tick(percent):
        nonlocal n
        n -= 1
        if n == 0:
            raise InterruptedError()
    return tick


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reports = self.root / "search"
        self.enterContext(patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="64",
                                     STRATEGYLAB_RESERVE_MIB="0"))
        self.dataset = self.enterContext(patch("search.read_dataset", return_value=candles()))

    def crash(self):
        with self.assertRaises(InterruptedError):
            search.search(self.root, EXPLORE, VERSION, interrupted(9), resume=True)
        return next(self.reports.glob(".resume-*"))

    def test_process_exit_on_ninth_variant_repeats_two_of_ten(self):
        code = """
import os, sys
from pathlib import Path
from unittest.mock import patch
import search
from test_search_checkpoint import EXPLORE, VERSION, candles

def kill(percent):
    if percent >= 79:
        os._exit(47)

with patch("search.read_dataset", return_value=candles()):
    search.search(Path(sys.argv[1]), EXPLORE, VERSION, kill, resume=True)
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)],
                                cwd=Path(__file__).parent, timeout=40)
        self.assertEqual(result.returncode, 47)
        self.assertEqual(len(list(self.reports.glob(".resume-*"))), 1)
        self.assertFalse(any(x.is_dir() for x in self.reports.iterdir()))
        with patch("search.strategy", wraps=search.strategy) as calc:
            recovered = search.search(self.root, EXPLORE, VERSION, resume=True)
            self.assertEqual(calc.call_count, 2)
        self.assertFalse(list(self.reports.glob(".resume-*")))
        self.assertEqual(recovered, search.search(self.root, EXPLORE, VERSION))

    def test_independent_repeat_and_changed_inputs_never_consume_partial_work(self):
        block = self.crash()
        original = block.read_bytes()
        with patch("search.strategy", wraps=search.strategy) as calc:
            clean = search.search(self.root, EXPLORE, VERSION)
            search.search(self.root, EXPLORE, "b" * 64, resume=True)
            search.search(self.root, dict(EXPLORE, min=6), VERSION, resume=True)
            self.assertEqual(calc.call_count, 29)
        self.assertEqual(block.read_bytes(), original)
        self.assertEqual(clean, search.search(self.root, EXPLORE, VERSION, resume=True))
        self.assertFalse(block.exists())

    def test_concurrent_retries_publish_one_result(self):
        self.crash()
        ready = Barrier(2)

        def finish(_):
            def wait_for_peer(progress):
                if progress == 95:
                    ready.wait(timeout=15)
            return search.search(self.root, EXPLORE, VERSION, wait_for_peer, resume=True)

        with ThreadPoolExecutor(2) as pool:
            left, right = pool.map(finish, range(2))
        self.assertEqual(left, right)
        self.assertEqual({p.name for p in self.reports.iterdir()}, {left, ".publish.lock"})
        self.assertEqual(left, search.search(self.root, EXPLORE, VERSION))

    def test_zero_quota_does_not_create_new_blocks_or_results(self):
        with patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="0"):
            with self.assertRaisesRegex(DataError, "DISK_LIMIT"):
                search.search(self.root, EXPLORE, VERSION, resume=True)
        self.assertEqual(storage.used_bytes(self.reports), 0)
        self.assertEqual({p.name for p in self.reports.iterdir()}, {".publish.lock"})

    def test_validation_retains_exact_daily_deltas_and_reruns_bootstrap(self):
        self.dataset.return_value = candles(VALIDATION_END)
        with self.assertRaises(InterruptedError):
            search.search(self.root, search.FIXED, VERSION, interrupted(36), resume=True)
        with patch("search.decisions", side_effect=AssertionError), \
                patch("search.maxima", wraps=search.maxima) as maxima:
            digest = search.search(self.root, search.FIXED, VERSION, resume=True)
            self.assertTrue(maxima.called)
        self.assertEqual(digest, search.search(self.root, search.FIXED, VERSION))

    def test_corruption_and_wrong_key_do_not_publish(self):
        block = self.crash()
        content = block.read_bytes()
        data = content.split(b"\n", 1)[1]
        other = data.replace(b"BTC-sma-5", b"BTC-sma-6")
        self.assertNotEqual(data, other)
        for invalid in [content[:-5], sha(other).encode() + b"\n" + other]:
            block.write_bytes(invalid)
            with self.assertRaisesRegex(DataError, "CHECKPOINT_INVALID"):
                search.search(self.root, EXPLORE, VERSION, resume=True)
            self.assertEqual(block.read_bytes(), invalid)
        self.assertFalse(any(x.is_dir() for x in self.reports.iterdir()))

    def test_rehashed_stress_delay_and_metrics_do_not_pass_direct_resume(self):
        block = self.crash()
        original = block.read_bytes()
        for field in ("stress", "late", "metrics"):
            with self.subTest(field=field):
                payload = json.loads(original.split(b"\n", 1)[1])
                row, body, _ = record = payload[2][0]
                detail = json.loads(body)
                detail[field]["gross_pct"] += 1
                if field != "metrics":
                    row[field] += 1
                record[1] = search.compact(detail).decode()
                row["hash"] = sha(record[1].encode())
                raw = search.compact(payload)
                changed = sha(raw).encode() + b"\n" + raw
                block.write_bytes(changed)
                with self.assertRaisesRegex(DataError, "CHECKPOINT_INVALID"):
                    search.search(self.root, EXPLORE, VERSION, resume=True)
                self.assertEqual(block.read_bytes(), changed)
                self.assertFalse(list(self.reports.glob("*/summary.json")))

    def test_internally_balanced_but_wrong_rule_blocks_direct_resume(self):
        with patch("search.strategy", return_value=[0] * (STOP - START).days):
            block = self.crash()
        with self.assertRaisesRegex(DataError, "CHECKPOINT_INVALID"):
            search.search(self.root, EXPLORE, VERSION, resume=True)
        self.assertTrue(block.is_file())
        self.assertFalse(list(self.reports.glob("*/summary.json")))

    def test_exact_capacity_reclaims_only_owned_scratch(self):
        block = self.crash()
        clean = self.root / "independent"
        digest = search.search(clean, EXPLORE, VERSION)
        size = storage.used_bytes(clean / "search")
        other = self.reports / ".resume-other"
        other.write_bytes(b"other owner's checkpoint")
        free = size + other.stat().st_size
        with patch("search_storage.limits", return_value=(free - 1, 0)):
            with self.assertRaisesRegex(DataError, "DISK_LIMIT"):
                search.search(self.root, EXPLORE, VERSION, resume=True)
        self.assertTrue(block.exists())
        with patch("search_storage.limits", return_value=(free, 0)):
            self.assertEqual(digest, search.search(self.root, EXPLORE, VERSION, resume=True))
        self.assertEqual(storage.used_bytes(self.reports), free)
        self.assertEqual(other.read_bytes(), b"other owner's checkpoint")
        self.assertFalse(block.exists())
        with patch.dict(os.environ, STRATEGYLAB_SEARCH_MIB="0"):
            self.assertEqual(digest, search.search(self.root, EXPLORE, VERSION, resume=True))
        self.assertEqual(storage.used_bytes(self.reports), free)

    def test_exact_capacity_staging_error_restores_the_original_block_before_retry(self):
        block = self.crash()
        saved = block.read_bytes()
        clean = self.root / "independent"
        digest = search.search(clean, EXPLORE, VERSION)
        stranger = self.reports / ".resume-other"
        stranger.write_bytes(b"untouched")
        report_bytes = storage.used_bytes(clean / "search") + stranger.stat().st_size
        # A checkpoint includes deltas and can be larger than the report.
        quota = max(report_bytes, storage.used_bytes(self.reports))
        write = Path.write_bytes

        def fail_summary(path, data):
            if path.name == "summary.json":
                self.assertFalse(block.exists())
                self.assertTrue(any(path.parent.glob("BTC-*.json")))
                raise OSError(errno.ENOSPC, "simulated")
            return write(path, data)

        with patch.object(storage, "limits", return_value=(quota, 0)):
            with patch.object(Path, "write_bytes", fail_summary):
                with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                    search.search(self.root, EXPLORE, VERSION, resume=True)
            self.assertEqual(block.read_bytes(), saved)
            self.assertFalse(any(p.is_dir() for p in self.reports.iterdir()))
            self.assertLessEqual(storage.used_bytes(self.reports), quota)
            with patch("search.strategy", wraps=search.strategy) as calc:
                self.assertEqual(search.search(self.root, EXPLORE, VERSION, resume=True), digest)
                self.assertEqual([call.args[2] for call in calc.call_args_list], [13, 14])
        self.assertEqual(stranger.read_bytes(), b"untouched")
        self.assertFalse(block.exists())
        self.assertEqual(storage.used_bytes(self.reports), report_bytes)
        for file in (clean / "search" / digest).iterdir():
            self.assertEqual((self.reports / digest / file.name).read_bytes(), file.read_bytes())

    def test_directory_probe_preserves_other_io_errors(self):
        cache = search.Checkpoints(self.reports, VERSION, [], 0)
        error = OSError(errno.EIO, "io")
        with patch.object(Path, "is_dir", side_effect=error):
            with self.assertRaises(OSError) as caught:
                cache.load()
        self.assertIs(caught.exception, error)
        self.assertFalse(self.reports.exists())

    def test_worker_reports_disk_limit_on_restart_and_reuses_the_saved_block(self):
        block = self.crash()
        original = block.read_bytes()
        open_file = Path.open

        def fail_lock(path, *args, **kwargs):
            if path == self.reports / ".publish.lock":
                raise OSError(errno.ENOSPC, "private")
            return open_file(path, *args, **kwargs)

        is_dir = Path.is_dir

        def fail_probe(path):
            if path == self.reports:
                raise OSError(errno.ENOSPC, "private")
            return is_dir(path)

        request = json.dumps({"spec": EXPLORE, "dataset": VERSION})
        for operation, fail in (("is_dir", fail_probe), ("open", fail_lock)):
            with self.subTest(operation=operation):
                with patch.object(Path, operation, fail), \
                        patch.object(sys, "argv", ["search.py", "worker", "--root", str(self.root)]), \
                        patch.object(sys, "stdin", io.StringIO(request)), \
                        patch.object(sys, "stdout", io.StringIO()) as output, \
                        patch.object(sys, "stderr", io.StringIO()) as errors:
                    self.assertEqual(search.main(), 3)
                self.assertEqual(errors.getvalue(), "DISK_LIMIT\n")
                self.assertTrue(all(line.isdecimal() and len(line) <= 2 for line in output.getvalue().splitlines()))
                self.assertEqual(block.read_bytes(), original)
                self.assertFalse(any(p.is_dir() for p in self.reports.iterdir()))
        with patch("search.strategy", wraps=search.strategy) as calc:
            recovered = search.search(self.root, EXPLORE, VERSION, resume=True)
            self.assertEqual(calc.call_count, 2)
        self.assertEqual(recovered, search.search(self.root / "clean", EXPLORE, VERSION))
        self.assertFalse(block.exists())

    def test_disk_full_writing_checkpoint_never_exposes_partial_block(self):
        with patch("search_storage.os.fsync", side_effect=OSError(errno.ENOSPC, "disk")):
            with self.assertRaisesRegex(DataError, "^DISK_LIMIT$"):
                search.search(self.root, EXPLORE, VERSION, resume=True)
        self.assertEqual({p.name for p in self.reports.iterdir()}, {".publish.lock"})
