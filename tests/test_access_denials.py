"""Offline L18 operator check. All request targets predate the development window or are invalid."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
import hashlib
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import access_denials as audit  # noqa: E402
import vision  # noqa: E402


JULY = "/data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-07.zip"
WHEN = "2026-12-01T01:00:00+00:00"


class AccessDenials(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "копия #1 %20"
        self.root.mkdir()
        self.log = self.root / vision.DENIAL_LOG
        self.clock = self.enterContext(patch.object(vision, "utc_now", return_value=WHEN))
        self.http = self.enterContext(patch.object(vision.http.client, "HTTPSConnection")).return_value
        self.http.request.side_effect = AssertionError("transport")
        self.addCleanup(self.http.request.assert_not_called)

    def deny(self, path=JULY, validation=False):
        with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
            vision.Client(self.root, validation=validation).get(path)

    def change(self, sql, args=()):
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute(sql, args)

    def cli(self, *, root=None, previous=None, error=None, missing=False, process=False):
        flags = ["--root", str(root or self.root)]
        if previous is not None:
            flags += ["--previous", previous]
        if process:
            run = subprocess.run([sys.executable, "-I", "-B", audit.__file__, *flags],
                                 text=True, capture_output=True, timeout=20)
            code, out, err = run.returncode, run.stdout, run.stderr
        else:
            with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
                code = audit.main(flags)
            out, err = stdout.getvalue(), stderr.getvalue()
        if error:
            self.assertEqual((code, out, json.loads(err)), (2, "", {"error": error}))
            return
        self.assertEqual((code, err), (1 if missing else 0, ""))
        return json.loads(out)

    def test_two_rejections_one_repeat_no_transport_or_file_changes(self):
        self.deny()
        self.deny()
        before = self.log.read_bytes(), self.log.stat().st_mtime_ns
        result = self.cli(process=True)
        self.assertEqual((result["attempts"], result["repeats"]), (2, 1))
        self.assertEqual(result["groups"], [
            dict(firstId=1, lastId=2, firstUtc=WHEN, lastUtc=WHEN, attempts=2, repeats=1,
                 operation="archive", profile="development", symbol="BTC/USDT", month="2018-07"),
        ])
        data = ('access-denials-v1\n'
                '[1,"2026-12-01T01:00:00+00:00","archive","development","BTC/USDT","2018-07"]\n'
                '[2,"2026-12-01T01:00:00+00:00","archive","development","BTC/USDT","2018-07"]\n')
        self.assertEqual(result["checkpoint"], "2:" + hashlib.sha256(data.encode()).hexdigest())
        self.assertEqual((self.log.read_bytes(), self.log.stat().st_mtime_ns), before)
        self.assertEqual(list(self.root.iterdir()), [self.log])

    def test_archive_and_proof_have_separate_counts_even_under_contention(self):
        def request(i):
            self.deny(JULY + (".CHECKSUM" if i % 2 else ""), validation=True)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(request, range(12)))
        result = self.cli()
        self.assertEqual((result["attempts"], result["repeats"]), (12, 10))
        self.assertEqual({r["operation"]: r["attempts"] for r in result["groups"]},
                         {"archive": 6, "checksum": 6})
        self.assertTrue(all(r["profile"] == "validation" for r in result["groups"]))

    def test_continuity_duplicate_timestamps_clock_rollback_and_redaction(self):
        self.deny()
        self.deny(JULY + "?secret")
        earlier = self.cli()["checkpoint"]
        self.assertEqual(self.cli(previous=earlier)["added"], 0)
        self.clock.return_value = "2026-12-01T00:59:59+00:00"
        self.deny()
        self.deny("secret")
        with self.assertRaises(vision.DataError):
            vision.download(self.root, validation=1)
        with self.assertRaises(vision.DataError):
            vision.load_month(self.root, "ETH/USDT", date(2019, 1, 2), self.http.request)
        result = self.cli(previous=earlier)
        self.assertEqual((result["previousRows"], result["added"], result["clockRegressions"]), (2, 4, 1))
        self.assertEqual([row["lastId"] for row in result["groups"]], [6, 5, 4, 3])
        self.assertEqual([row["operation"] for row in result["groups"]], ["month", "download", "path", "archive"])
        self.assertTrue(all(row["added"] == 1 for row in result["groups"]))
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn(str(self.root), json.dumps(result, ensure_ascii=False))

    def test_missing_empty_rewritten_or_truncated_history_never_verifies(self):
        self.assertEqual(self.cli(missing=True), {"schema": audit.SCHEMA, "status": "NO_LOG"})
        self.assertFalse(self.log.exists())
        self.cli(previous="secret", error="DENIAL_CHECKPOINT")
        self.cli(previous="1:" + "0" * 64, error="DENIAL_HISTORY")
        self.deny()
        self.deny()
        checkpoint = self.cli()["checkpoint"]
        self.change("UPDATE denials SET symbol='ETH/USDT' WHERE id=1")
        self.cli(previous=checkpoint, error="DENIAL_HISTORY")
        self.change("DELETE FROM denials WHERE id=2")
        self.cli(previous=checkpoint, error="DENIAL_HISTORY")
        self.change("DELETE FROM denials")
        self.cli(error="DENIAL_EMPTY")

    def test_malformed_rows_and_foreign_objects_do_not_expose_values(self):
        self.deny()
        for field, value in (("profile", "secret"), ("month", "2018-13"), ("month", "2019-04"),
                             ("symbol", None), ("symbol", "secret"), ("operation", "secret"),
                             ("operation", "path"), ("at_utc", "secret"), ("at_utc", "2026-12-01")):
            with self.subTest(field=field, value=value):
                self.change("UPDATE denials SET " + field + "=?", (value,))
                self.cli(error="DENIAL_RECORD")
                self.change("DELETE FROM denials")
                self.deny()
        self.change("UPDATE denials SET id=2")
        self.cli(error="DENIAL_SEQUENCE")
        self.change("CREATE TRIGGER secret BEFORE INSERT ON denials BEGIN SELECT RAISE(IGNORE); END")
        self.cli(error="DENIAL_SCHEMA")
        self.log.unlink()
        self.change("CREATE VIEW denials AS SELECT 'secret' AS id")
        self.cli(error="DENIAL_SCHEMA")

    def test_invalid_log_and_sqlite_sidecars_are_left_alone(self):
        self.log.write_bytes(b"secret")
        self.cli(error="DENIAL_DATABASE")
        self.assertEqual(self.log.read_bytes(), b"secret")
        self.log.unlink()
        self.deny()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = self.log.with_name(self.log.name + suffix)
            sidecar.write_bytes(b"secret")
            self.cli(error="DENIAL_SIDECAR")
            self.assertEqual(sidecar.read_bytes(), b"secret")
            sidecar.unlink()
        self.change("PRAGMA journal_mode=WAL")
        self.cli(error="DENIAL_JOURNAL_MODE")
        self.assertEqual(list(self.root.iterdir()), [self.log])

    def test_no_redirected_files_or_directories(self):
        self.deny()
        alias = self.root.parent / "alias"
        try:
            alias.hardlink_to(self.log)
        except OSError:
            self.skipTest("Hard links unavailable")
        self.cli(error="DENIAL_PATH")
        alias.unlink()
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.cli(root=alias, error="DENIAL_PATH")
        self.log.unlink()
        self.log.symlink_to(self.root / "missing")
        self.cli(error="DENIAL_PATH")
        self.assertFalse((self.root / "missing").exists())


if __name__ == "__main__":
    unittest.main()
