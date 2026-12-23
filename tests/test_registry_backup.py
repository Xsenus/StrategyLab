"""Synthetic archive and files. No database or credentials required."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import registry_backup as backup  # noqa: E402
from search import FIXED, search  # noqa: E402


class RegistryBackup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.root)
        cls.spec = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        cls.digest = search(cls.root, cls.spec, cls.version)
        cls.report = cls.root / "search" / cls.digest
        cls.summary = json.loads((cls.report / "summary.json").read_bytes())

    def setUp(self):
        time = "2026-03-01T04:30:59+00:00"
        fingerprint = self.summary["fingerprint"]
        self.job = dict(id=str(uuid.uuid4()), spec=self.spec, dataset=self.version, state="completed",
                        created_at=time, updated_at=time, attempts=1, progress=100, lease=None,
                        error=None, fingerprint=fingerprint)
        self.result = dict(fingerprint=fingerprint, digest=self.digest, variants=1, created_at=time)
        self.archive = dict(schema=1, results=[self.result], jobs=[self.job])

    def data(self):
        return json.dumps(self.archive).encode()

    def test_exact_copy_verify_and_rollback_acknowledgement(self):
        target = self.root / "one.registry.local.json"
        self.archive["jobs"].append(dict(self.job, id=str(uuid.uuid4()), state="cancelled",
                                         fingerprint=None, progress=0, attempts=0))
        data = self.data()
        with patch.object(backup, "database", return_value=data) as call:
            info = backup.execute("export", self.root, target)
            call.assert_called_once_with("export", b"")
            with self.assertRaisesRegex(vision.DataError, "REGISTRY_DESTINATION"):
                backup.execute("export", self.root, target)
            self.assertEqual(call.call_count, 1)
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(info, dict(jobs=2, results=1, datasets=1, sha256=vision.sha(data),
                                    status="EXPORTED"))
        with patch.object(backup, "database", return_value=b"ROLLED_BACK") as call:
            for action, expected in (("verify", "VERIFIED"), ("drill", "ROLLED_BACK")):
                reply = backup.execute(action, self.root, target, info["sha256"])
                self.assertEqual(reply["status"], expected)
            call.assert_called_once_with("drill", data)
            with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                backup.execute("drill", self.root, target, "f" * 64)
            self.assertEqual(call.call_count, 1)

    def test_wrong_links_active_jobs_and_unexpected_fields(self):
        for changes in (dict(fingerprint="b" * 64), dict(state="running"),
                        dict(spec=dict(self.spec, symbol="BTC")), dict(lease=str(uuid.uuid4())),
                        dict(attempts=0), dict(progress=99), dict(extra="unexpected")):
            with patch.dict(self.job, changes), self.assertRaises(vision.DataError):
                backup.verify(self.root, self.data())
        self.archive["jobs"].append(self.job)
        with self.assertRaisesRegex(vision.DataError, "REGISTRY_DUPLICATE"):
            backup.verify(self.root, self.data())

    def test_only_integer_schema_one_can_reach_drill(self):
        target = self.root / "wrong-version.registry.local.json"
        for value in (True, 1.0, "1", 999, None):
            with self.subTest(value=value), patch.dict(self.archive, schema=value):
                data = self.data()
                target.write_bytes(data)
                for action in ("verify", "drill"):
                    with patch.object(backup, "database") as call, self.assertRaisesRegex(
                            vision.DataError, "REGISTRY_SCHEMA"):
                        backup.execute(action, self.root, target, vision.sha(data))
                    call.assert_not_called()

    def test_compiled_host_and_python_reject_ambiguous_schema_before_connection(self):
        env = dict(os.environ, STRATEGYLAB_PASSWORD="fake-credential", STRATEGYLAB_DATABASE="strategylab_test")
        for token in (b"true", b"1.0", b"1e0", b"999", b'0, "schema": 1'):
            data = self.data().replace(b'"schema": 1', b'"schema": ' + token, 1)
            with self.subTest(token=token):
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_SCHEMA"):
                    backup.verify(self.root, data)
                run = subprocess.run(["dotnet", str(backup.DLL), "--registry-copy", "drill"],
                                     input=data, env=env, capture_output=True, timeout=10)
                self.assertEqual(run.returncode, 3)
                self.assertEqual(run.stdout, b"")
                self.assertEqual(run.stderr.strip(), b"REGISTRY_SCHEMA")

    def test_fixed_grid_requires_integer_tokens_before_restore(self):
        env = dict(os.environ, STRATEGYLAB_PASSWORD="fake-credential", STRATEGYLAB_DATABASE="strategylab_test")
        # A cancelled job has no report to validate its spec against.
        extra = dict(self.job, id=str(uuid.uuid4()), spec=FIXED, state="cancelled", fingerprint=None)
        self.archive["jobs"].append(extra)
        target = self.root / "wrong-spec.registry.local.json"
        for field, literal in (("min", "20.0"), ("max", "120.0"), ("step", "10.0"),
                               ("step", "1e1"), ("step", "true"), ("step", '"10"')):
            with self.subTest(field=field, literal=literal):
                original = f'"{field}": {FIXED[field]}'
                before, sep, after = self.data().decode().rpartition(original)
                self.assertTrue(sep)
                data = (before + f'"{field}": {literal}' + after).encode()
                target.write_bytes(data)
                with patch.object(backup, "database") as call, self.assertRaisesRegex(
                        vision.DataError, "REGISTRY_SPEC"):
                    backup.execute("drill", self.root, target, vision.sha(data))
                call.assert_not_called()
                run = subprocess.run(["dotnet", str(backup.DLL), "--registry-copy", "drill"],
                                     input=data, env=env, capture_output=True, timeout=10)
                self.assertEqual((run.returncode, run.stdout, run.stderr.strip()), (3, b"", b"REGISTRY_SCHEMA"))

    def test_report_only_float_or_duplicate_is_rejected_after_rehash(self):
        for literal, code in (("1.0", "REGISTRY_SPEC"), ("true", "REGISTRY_SPEC"),
                              ('1.0, "step": 1', "REGISTRY_SCHEMA")):
            data = json.dumps(self.summary).replace('"step": 1', '"step": ' + literal, 1).encode()
            key = vision.sha(data)
            folder = self.report.parent / key
            folder.mkdir()
            (folder / "summary.json").write_bytes(data)
            with patch.dict(self.result, digest=key), self.subTest(literal=literal):
                with self.assertRaisesRegex(vision.DataError, code):
                    backup.verify(self.root, self.data())

    def test_bad_snapshot_or_variant_blocks_before_db(self):
        target = self.root / "damaged.registry.local.json"
        target.write_bytes(self.data())
        for item in (next((self.root / "snapshots").glob("*/source.csv")),
                     self.report / "ETH-rsi-20.json"):
            original = item.read_bytes()
            try:
                item.write_bytes(original + b"bad")
                with patch.object(backup, "database") as call, self.assertRaisesRegex(
                        vision.DataError, "DIGEST_MISMATCH"):
                    backup.execute("drill", self.root, target, vision.sha(self.data()))
                call.assert_not_called()
            finally:
                item.write_bytes(original)

    def test_compiled_host_rejects_mixed_roles_before_connection(self):
        for action, database in (("export", "strategylab_test"), ("drill", "strategylab_dev"),
                                 ("drill", ""), ("other", "strategylab_test")):
            env = dict(os.environ, STRATEGYLAB_PASSWORD="fake-credential", STRATEGYLAB_DATABASE=database)
            run = subprocess.run(["dotnet", str(backup.DLL), "--registry-copy", action],
                                 input=b"", env=env, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 2)
            self.assertEqual(run.stdout, b"")
            self.assertEqual(run.stderr.strip(), b"REGISTRY_COPY_CONFIGURATION")
