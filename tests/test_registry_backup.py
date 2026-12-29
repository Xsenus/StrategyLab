"""Synthetic archive and files. No database or credentials required."""

from contextlib import redirect_stderr, redirect_stdout
import io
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
from research import NIGHT, candidate  # noqa: E402
from search import FIXED, grid, search  # noqa: E402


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

    def cli(self, *options, action="verify", code=3):
        data = self.data()
        archive = self.root / "private-name.registry.local.json"
        archive.write_bytes(data)
        args = ["registry_backup.py", action, "--root", str(self.root), "--file", str(archive),
                "--sha256", vision.sha(data), *options]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(out), redirect_stderr(err), \
                patch.object(backup, "database", side_effect=AssertionError):
            try:
                status = backup.main()
            except SystemExit as error:
                status = error.code
        self.assertEqual(status, code, err.getvalue())
        self.assertEqual((out if code else err).getvalue(), "")
        self.assertEqual(archive.read_bytes(), data)
        if code != 2:
            return json.loads((err if code else out).getvalue())

    def test_result_creation_bound_applies_to_every_reference_and_preserves_cache_hits(self):
        later = "2026-03-01T04:31:00Z"
        # Put the valid, later link first to catch validation of only one job per result.
        self.archive["jobs"].insert(0, dict(self.job, id=str(uuid.uuid4()), updated_at=later))
        for stamp in (later, "2026-03-01T11:30:59.000001+07:00", "2026-03-01T04:30:59.0000001Z",
                      "2026-03-01T04:30:59+00:60", "2026-03-01T04:30:59"):
            with self.subTest(stamp=stamp), patch.dict(self.result, created_at=stamp):
                failure = self.cli("--locate")
                self.assertEqual(failure["error"], "REGISTRY_TIME")
                self.assertEqual(failure["location"]["result"], 1)
                if stamp in (later, "2026-03-01T11:30:59.000001+07:00"):
                    self.assertEqual(failure["location"]["job"], 2)
        for stamp in ("2026-03-01T11:30:59.0000000+07:00", "2026-02-28T10:30:58Z"):
            with self.subTest(stamp=stamp), patch.dict(self.result, created_at=stamp):
                self.assertEqual(self.cli(code=0)["status"], "VERIFIED")

    def test_job_timestamps_cannot_discard_a_nonzero_fraction(self):
        for field in ("created_at", "updated_at"):
            with patch.dict(self.job, {field: "2026-03-01T04:30:59.0000001Z"}):
                self.assertEqual(self.cli("--locate"), dict(error="REGISTRY_TIME",
                                                           location=dict(archive="current", job=1)))

    def test_locate_is_read_only_opt_in_and_preserves_receipts(self):
        self.assertEqual(self.cli(code=0), self.cli("--locate", code=0))
        for action in ("export", "drill"):
            self.cli("--locate", action=action, code=2)
        cancelled = dict(self.job, id=str(uuid.uuid4()), state="cancelled", fingerprint=None)
        self.archive["jobs"].insert(0, cancelled)
        with patch.dict(self.job, error="PRIVATE-VALUE"):
            self.assertEqual(self.cli(), {"error": "REGISTRY_ERROR"})
            self.assertEqual(self.cli("--locate"), dict(error="REGISTRY_ERROR",
                                                       location=dict(archive="current", job=2)))
        with patch.dict(self.result, digest="../PRIVATE-VALUE"):
            self.assertEqual(self.cli("--locate"), dict(error="INVALID_ID",
                                                       location=dict(archive="current", job=2, result=1)))
        self.assertEqual(self.cli("--locate", code=0)["status"], "VERIFIED")

    def test_locate_names_each_snapshot_and_report_member_without_absolute_paths(self):
        release = self.root / "versions" / self.version
        files = [release / "manifest.json", release / "quality.json"]
        for snapshot in (self.root / "snapshots").iterdir():
            files.extend(snapshot / name for name in ("source.csv", "manifest.json", "bars.csv"))
        files.extend((self.report / "summary.json", self.report / "ETH-rsi-20.json"))
        for path in files:
            relative = path.relative_to(self.root).as_posix()
            expected = dict(archive="current", job=1, file=relative)
            if path.parent == self.report:
                expected["result"] = 1
                if path.name != "summary.json":
                    expected["row"] = 1
            saved = path.read_bytes()
            try:
                path.write_bytes(saved + b"bad")
                with self.subTest(file=relative):
                    self.assertEqual(self.cli(), {"error": "DIGEST_MISMATCH"})
                    self.assertEqual(self.cli("--locate"), dict(error="DIGEST_MISMATCH", location=expected))
                    path.unlink()
                    self.assertEqual(self.cli("--locate"), dict(error="REGISTRY_INVALID", location=expected))
            finally:
                path.write_bytes(saved)
        self.assertEqual(self.cli("--locate", code=0)["status"], "VERIFIED")

    def test_locate_compares_old_and_new_positions_and_identifies_the_corrupt_archive(self):
        previous = self.root / "private-previous.registry.local.json"
        other = dict(self.job, id=str(uuid.uuid4()), state="failed", progress=5, fingerprint=None)

        def compare(jobs, *, pin=None):
            data = vision.encode(dict(self.archive, jobs=jobs))
            previous.write_bytes(data)
            return self.cli("--locate", "--previous-registry", str(previous),
                            "--previous-sha256", pin or vision.sha(data))

        self.assertEqual(compare([self.job], pin="0" * 64),
                         dict(error="DIGEST_MISMATCH", location=dict(archive="previous")))
        self.assertEqual(compare([self.job, dict(other, progress=110)]),
                         dict(error="REGISTRY_JOB", location=dict(archive="previous", job=2)))
        self.assertEqual(compare([self.job, other]), dict(error="TRIAL_REGISTRY_CHANGED",
                         location=dict(archive="previous", job=2, change="missing")))
        self.archive["jobs"].insert(0, dict(other, progress=10))
        self.assertEqual(compare([self.job, other]), dict(error="TRIAL_REGISTRY_CHANGED",
                         location=dict(archive="previous", job=2, change="changed", field="progress", currentJob=1)))
        previous.write_bytes(vision.encode(self.archive))
        pin = vision.sha(previous.read_bytes())
        with patch.dict(self.result, created_at="2026-03-01T04:30:58+00:00"):
            changed = self.cli("--locate", "--previous-registry", str(previous), "--previous-sha256", pin)
            self.assertEqual(changed, dict(error="TRIAL_REGISTRY_CHANGED", location=dict(
                archive="previous", result=1, change="changed", field="created_at", currentResult=1)))

    def test_locate_does_not_blame_an_earlier_file_for_bad_snapshot_metadata(self):
        manifest = self.root / "versions" / self.version / "manifest.json"
        release = json.loads(manifest.read_bytes())
        last = sorted(release["series"])[-1]
        release["series"][last]["id"] = "../PRIVATE"
        raw = vision.encode(release)
        version = vision.sha(raw)
        folder = manifest.parent.parent / version
        folder.mkdir()
        (folder / "manifest.json").write_bytes(raw)
        (folder / "quality.json").write_bytes((manifest.parent / "quality.json").read_bytes())
        with patch.dict(self.job, dataset=version):
            self.assertEqual(self.cli("--locate"), dict(error="INVALID_ID", location=dict(archive="current", job=1)))

    def test_locate_distinguishes_summary_fields_and_trade_numbers(self):
        row = self.summary["rows"][0]
        name = row["id"] + ".json"
        for field in ("dd", "fee"):
            changed = dict(row)
            detail = json.loads((self.report / name).read_bytes())
            loc = dict(archive="current", job=1, result=1, row=1, field=field)
            if field == "dd":
                changed[field] += 1
            else:
                loc["trade"] = len(detail["trades"])
                detail["trades"][-1]["fee"] = -1
            changed["hash"] = vision.sha(vision.encode(detail))
            data = json.dumps(dict(self.summary, rows=[changed]), indent=1).encode()
            digest = vision.sha(data)
            folder = self.report.parent / digest
            folder.mkdir()
            (folder / "summary.json").write_bytes(data)
            (folder / name).write_bytes(vision.encode(detail))
            loc["file"] = f"search/{digest}/{name}"
            with patch.dict(self.result, digest=digest), self.subTest(field=field):
                self.assertEqual(self.cli("--locate"), dict(error="REGISTRY_METRICS", location=loc))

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

    def test_completed_error_is_rejected_at_each_link_in_both_archives(self):
        # Even two successful jobs sharing a cached result have distinct states.
        self.archive["jobs"].insert(0, dict(self.job, id=str(uuid.uuid4())))
        previous = self.root / "contradictory.registry.local.json"
        with patch.dict(self.job, error="INTERRUPTED"):
            previous.write_bytes(self.data())
            self.assertEqual(self.cli("--locate"), dict(error="REGISTRY_ERROR",
                                                       location=dict(archive="current", job=2)))
        self.assertEqual(self.cli("--locate", "--previous-registry", str(previous),
                                  "--previous-sha256", vision.sha(previous.read_bytes())),
                         dict(error="REGISTRY_ERROR", location=dict(archive="previous", job=2)))
        self.assertEqual(self.cli(code=0)["status"], "VERIFIED")

    def test_completed_error_blocks_export_and_drill_without_changing_other_states(self):
        for state in ("cancelled", "failed"):
            self.archive["jobs"].append(dict(self.job, id=str(uuid.uuid4()), state=state,
                                             error="INTERRUPTED", progress=5, fingerprint=None))
        self.assertEqual(self.cli(code=0)["status"], "VERIFIED")
        self.job["error"] = "INTERRUPTED"
        self.assertEqual(self.cli(action="drill"), {"error": "REGISTRY_ERROR"})
        for action in ("export", "export-attempts"):
            target = self.root / (action + ".registry.local.json")
            with self.subTest(action=action), patch.object(backup, "database", return_value=self.data()) as call:
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_ERROR"):
                    backup.execute(action, self.root, target)
                call.assert_called_once_with("export", b"")
                self.assertFalse(target.exists())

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

    def check_rehashed(self, summary, code, *, changed_detail=None):
        body = vision.encode(summary)
        digest = vision.sha(body)
        folder = self.report.parent / digest
        folder.mkdir()
        (folder / "summary.json").write_bytes(body)
        # Keep the detail files for all surviving rows and update both counts
        # and hashes, so neither missing files nor stale digests cause the denial.
        for row in summary["rows"]:
            detail = row["id"] + ".json"
            raw = changed_detail if changed_detail is not None else (self.report / detail).read_bytes()
            self.assertEqual(vision.sha(raw), row["hash"])
            (folder / detail).write_bytes(raw)
        spec = summary["spec"]
        job_id = backup.night_id(spec["day"]) if spec["mode"] == "research" else self.job["id"]
        with patch.dict(self.result, digest=digest, variants=len(summary["rows"])), \
                patch.dict(self.job, spec=spec, id=job_id):
            target = self.root / "rewritten.registry.local.json"
            data = self.data()
            target.write_bytes(data)
            for action in ("verify", "drill"):
                with patch.object(backup, "database") as call, self.assertRaisesRegex(vision.DataError, code):
                    backup.execute(action, self.root, target, vision.sha(data))
                call.assert_not_called()

            destination = self.root / "failed.registry.local.json"
            with patch.object(backup, "database", return_value=data) as call, self.assertRaisesRegex(
                    vision.DataError, code):
                backup.execute("export", self.root, destination)
            call.assert_called_once_with("export", b"")
            self.assertFalse(destination.exists())

    def test_rehashed_summary_metrics_must_match_their_detail(self):
        row = self.summary["rows"][0]
        for field in ("net", "dd", "turnover", "sharpe", "cycles", "fills"):
            with self.subTest(field=field):
                changed = dict(row, **{field: (row[field] or 0) + 1})
                self.check_rehashed(dict(self.summary, rows=[changed]), "REGISTRY_METRICS")

    def test_rehashed_detail_must_confirm_metrics_and_executions(self):
        row = self.summary["rows"][0]
        path = self.report / (row["id"] + ".json")
        for field in ("net_pct", "max_dd_pct", "turnover", "sharpe", "cycles", "fills",
                      "missing_fee", "blocked_fee", "unknown", "omitted", "wrong_action", "coordinated"):
            with self.subTest(field=field):
                detail = json.loads(path.read_bytes())
                metrics, trades = detail["metrics"], detail["trades"]
                changed = dict(row)
                self.assertTrue(trades)
                if field in metrics:
                    metrics[field] = (metrics[field] or 0) + 1
                elif field == "coordinated":
                    metrics["fills"] += 1
                    changed["fills"] = metrics["fills"]
                elif field == "missing_fee":
                    del trades[0]["fee"]
                elif field == "blocked_fee":
                    trades.insert(0, dict(trades[0], action="BLOCKED", fee=1.0))
                elif field == "unknown":
                    trades[0]["action"] = "UNKNOWN"
                elif field == "wrong_action":
                    trades[0]["action"] = "SELL"
                else:
                    trades.pop()
                raw = vision.encode(detail)
                changed["hash"] = vision.sha(raw)
                self.check_rehashed(dict(self.summary, rows=[changed]), "REGISTRY_METRICS", changed_detail=raw)

    def test_metrics_distinguish_blocked_orders_open_positions_and_null_sharpe(self):
        row = dict(net=0, dd=0, turnover=0, sharpe=None, fills=0, cycles=0)
        metrics = dict(net_pct=0, max_dd_pct=0, turnover=0, sharpe=None, fills=0, cycles=0)
        detail = dict(metrics=metrics, trades=[dict(action="BLOCKED", fee=0)])
        backup.check_metrics(row, detail, night=False)
        for obj in (row, metrics):
            with patch.dict(obj):
                del obj["sharpe"]
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_METRICS"):
                    backup.check_metrics(row, detail, night=False)
        for field, value in (("turnover", False), ("sharpe", float("inf")), ("fills", 0.0),
                             ("cycles", False), ("sharpe", "0")):
            with self.subTest(field=field, value=value), patch.dict(row, {field: value}), \
                    patch.dict(metrics, {field: value}), self.assertRaisesRegex(
                        vision.DataError, "REGISTRY_METRICS"):
                backup.check_metrics(row, detail, night=False)
        detail["trades"].extend([dict(action="BUY", fee=1), dict(action="BLOCKED", fee=0)])
        row.update(net=-0.1, dd=0.1, turnover=1, fills=1, sharpe=-1)
        metrics.update(net_pct=-0.1, max_dd_pct=0.1, turnover=1, fills=1, sharpe=-1)
        backup.check_metrics(row, detail, night=True)
        for fee in (0, -0.1, True, None, float("nan")):
            with self.subTest(fee=fee), patch.dict(detail["trades"][1], fee=fee), \
                    self.assertRaisesRegex(vision.DataError, "REGISTRY_METRICS"):
                backup.check_metrics(row, detail, night=True)

    def test_rehashed_passport_or_catalog_stops_before_drill(self):
        spec = dict(NIGHT, day="2026-03-04")
        self.report = self.root / "search" / search(self.root, spec, self.version)
        summary = json.loads((self.report / "summary.json").read_bytes())
        self.job["fingerprint"] = self.result["fingerprint"] = summary["fingerprint"]
        ticket = summary["rows"][-1]["proposal"]["passport"]
        catalog = summary["research"]["catalog"]
        for item, change, error in (
                (ticket, dict(catalogSha256="a" * 64), "TRIAL_PASSPORT"),
                (ticket, dict(proposedOn="2026-03-03"), "TRIAL_PASSPORT"),
                (ticket, dict(semanticKey="b" * 64), "TRIAL_KEY"),
                (catalog, dict(dataset="c" * 64), "TRIAL_CATALOG")):
            with self.subTest(change=change), patch.dict(item, change):
                self.check_rehashed(summary, error)
        with patch.dict(summary["rows"][0], net=summary["rows"][0]["net"] + 1):
            self.check_rehashed(summary, "REGISTRY_METRICS")

    def test_incomplete_or_relabelled_grid_is_rejected_before_drill(self):
        # The sole surviving row still belongs to the wider grid.
        self.check_rehashed(dict(self.summary, spec=dict(self.spec, max=21)), "REGISTRY_GRID")
        for change in (dict(core=1), dict(core=False), dict(period=20.0), dict(period=21),
                       dict(family="sma"), dict(symbol="BTC/USDT"), dict(status="REVIEW")):
            with self.subTest(change=change):
                row = dict(self.summary["rows"][0], **change)
                self.check_rehashed(dict(self.summary, rows=[row]), "REGISTRY_GRID")

    def test_rehashed_grid_cannot_carry_research_or_proposals(self):
        for value in (None, dict(previous=[], model=False)):
            with self.subTest(research=value):
                self.check_rehashed(dict(self.summary, research=value), "REGISTRY_GRID")
        for value in (None, dict(id=self.summary["rows"][0]["id"], arm="baseline", day="2020-02-29")):
            with self.subTest(proposal=value):
                row = dict(self.summary["rows"][0], proposal=value)
                self.check_rehashed(dict(self.summary, rows=[row]), "REGISTRY_GRID")

    def test_validation_requires_exact_neighbors_in_any_order(self):
        rows = [dict(candidate(s, f, n), core=core, status="REJECTED" if core else "NEIGHBOR")
                for s, f, n, core in reversed(grid(FIXED))]
        self.assertEqual(len(rows), 36)
        backup.check_rows(FIXED, {}, rows)
        with self.assertRaisesRegex(vision.DataError, "REGISTRY_GRID"):
            backup.check_rows(FIXED, {"research": None}, rows)
        with patch.dict(rows[-1], proposal=None), self.assertRaisesRegex(vision.DataError, "REGISTRY_GRID"):
            backup.check_rows(FIXED, {}, rows)
        long = next(r for r in rows if r["period"] == 150)
        with self.assertRaisesRegex(vision.DataError, "REGISTRY_GRID"):
            backup.check_rows(FIXED, {}, [r for r in rows if r is not long])
        for change in (dict(core=True, status="REVIEW"), dict(status="REVIEW"),
                       candidate(long["symbol"], long["family"], 151)):
            with patch.dict(long, change), self.assertRaisesRegex(vision.DataError, "REGISTRY_GRID"):
                backup.check_rows(FIXED, {}, rows)

    def test_night_checks_actual_assignments_and_declared_counts(self):
        spec = dict(NIGHT, day="2026-03-01")
        digest = search(self.root, spec, self.version)
        self.report = self.root / "search" / digest
        summary = json.loads((self.report / "summary.json").read_bytes())
        self.result["fingerprint"] = self.job["fingerprint"] = summary["fingerprint"]
        rows, study = summary["rows"], summary["research"]
        self.assertEqual(len(rows), 6)
        backup.check_rows(spec, summary, rows)
        baseline = [r for r in rows if r["proposal"]["arm"] == "baseline"]
        control = baseline[0]["proposal"]
        model = next(r["proposal"] for r in rows if r["proposal"]["arm"] == "researcher")
        self.check_rehashed(dict(summary, rows=rows[:-1]), "REGISTRY_GROUPS")
        for item, change in (
            (study, dict(model=1)), (study, dict(model=False)), (study, dict(budget=3.0)),
            (study, dict(paidCalls=False)), (study["arms"]["baseline"], dict(count=3.0)),
            (study["arms"]["researcher"], dict(count=2)), (control, dict(day="2026-03-02")),
            (control, dict(id=model["id"])), (control, dict(arm="researcher", prediction=0.1)),
            (model, dict(prediction=True)), (baseline[0], dict(core=False)),
        ):
            with self.subTest(change=change), patch.dict(item, change):
                self.check_rehashed(summary, "REGISTRY_GROUPS")
        # When the optional model is unavailable the baseline still runs.
        empty = dict(count=0, positive=0, investigate=0, meanEdge=None)
        with patch.dict(study, model=False), patch.dict(study["arms"], researcher=empty):
            backup.check_rows(spec, summary, baseline)
            with self.assertRaisesRegex(vision.DataError, "REGISTRY_GROUPS"):
                backup.check_rows(spec, summary, baseline[:-1])
            with patch.dict(empty, meanEdge=0), self.assertRaisesRegex(vision.DataError, "REGISTRY_GROUPS"):
                backup.check_rows(spec, summary, baseline)

    def test_inconsistent_night_decisions_and_totals_cannot_reach_drill(self):
        spec = dict(NIGHT, day="2026-03-02")
        self.report = self.root / "search" / search(self.root, spec, self.version)
        summary = json.loads((self.report / "summary.json").read_bytes())
        self.result["fingerprint"] = self.job["fingerprint"] = summary["fingerprint"]
        rows = summary["rows"]
        row = rows[0]
        critic = row["critic"]
        other = "REJECT" if row["status"] == "INVESTIGATE" else "INVESTIGATE"
        for item, change in (
            (row, dict(status=other)), (critic, dict(verdict=other)), (row, dict(critic=None)),
            (row, dict(reasons=["other"])), (critic, dict(reasons=[])),
            (critic, dict(nDays=True)), (critic, dict(nDays=365)), (summary, dict(days=366.0)),
            (critic, dict(nCycles=row["cycles"] + 1)), (row, dict(cycles=float(row["cycles"]))),
            (summary, dict(first="2020-01-02")), (summary, dict(last="2020-12-30")),
            (summary, dict(first="2020-01-02", last="2021-01-01")),
            (critic, dict(lowerBps=False)), (critic, dict(quietBps=None, volatileBps=1.0)),
            (critic, dict(quietBps=0.0, volatileBps=None)), (critic, dict(quietBps="0.1")),
            (critic, dict(unknown=0)),
        ):
            with self.subTest(change=change), patch.dict(item, change):
                self.check_rehashed(summary, "REGISTRY_CRITIC")
        for field in ("nDays", "nCycles", "lowerBps", "quietBps", "volatileBps"):
            with self.subTest(missing=field), patch.dict(critic):
                del critic[field]
                self.check_rehashed(summary, "REGISTRY_CRITIC")
        with patch.dict(critic, quietBps=None, volatileBps=None):
            backup.check_rows(spec, summary, rows)
        self.check_note_versions(summary)
        for invalid in ([], ["  "], [1], "reasons"):
            with patch.dict(row, reasons=invalid), patch.dict(critic, reasons=invalid):
                self.check_rehashed(summary, "REGISTRY_CRITIC")
        # A coordinated change still has to match the separately pinned detail.
        with patch.dict(row, cycles=row["cycles"] + 1), patch.dict(critic, nCycles=row["cycles"]):
            self.check_rehashed(summary, "REGISTRY_CRITIC")
        for name, arm in summary["research"]["arms"].items():
            for change in (dict(positive=arm["positive"] + 1), dict(positive=True),
                           dict(investigate=arm["investigate"] + 1), dict(investigate=0.0),
                           dict(meanEdge=arm["meanEdge"] + 1), dict(meanEdge=None), dict(meanEdge=True)):
                with self.subTest(arm=name, change=change), patch.dict(arm, change):
                    self.check_rehashed(summary, "REGISTRY_GROUPS")
        for edge in (False, None, "1", float("inf"), float("nan")):
            with patch.dict(row, edge=edge), self.assertRaisesRegex(vision.DataError, "REGISTRY_GROUPS"):
                backup.check_rows(spec, summary, rows)
        backup.check_rows(spec, summary, list(reversed(rows)))

    def test_no_model_uses_the_real_control_only_report(self):
        spec = dict(NIGHT, day="2026-03-03")
        # Both the worker and any independent verifier must see the same
        # installation without the optional module.
        with tempfile.TemporaryDirectory() as isolated:
            base = Path(isolated)
            for directory, pattern in (("src", "*.py"), ("protocol", "*.json")):
                (base / directory).mkdir()
                for path in (backup.ROOT / directory).glob(pattern):
                    if path.name != "agents_lab.py":
                        (base / directory / path.name).write_bytes(path.read_bytes())
            run = subprocess.run([sys.executable, "-B", "-E", "-s", "src/search.py", "worker",
                                  "--root", str(self.root)], cwd=base,
                                 input=vision.encode(dict(spec=spec, dataset=self.version)),
                                 capture_output=True, timeout=60, check=True)
            digest = run.stdout.decode().splitlines()[-1]
        folder = self.root / "search" / digest
        summary = json.loads((folder / "summary.json").read_bytes())
        self.assertIs(summary["research"]["model"], False)
        self.assertEqual(len(summary["rows"]), 3)
        self.assertTrue(all(r["status"] == "INSUFFICIENT" and "nDays" not in r["critic"]
                            for r in summary["rows"]))
        result = dict(self.result, digest=digest, variants=3, fingerprint=summary["fingerprint"])
        self.assertEqual(backup.report(self.root, result), (self.version, spec))
        self.report = folder
        self.result["fingerprint"] = self.job["fingerprint"] = summary["fingerprint"]
        row = summary["rows"][0]
        self.check_note_versions(summary)
        critic = row["critic"]
        for change in (dict(lowerBps=1, quietBps=2, volatileBps=3),
                       dict(nDays=366, nCycles=row["cycles"]), dict(nDays=366),
                       dict(quietBps=None), dict(unexpected=False)):
            with self.subTest(change=change), patch.dict(critic, change):
                self.check_rehashed(summary, "REGISTRY_CRITIC")
        with patch.dict(row, reasons=["other"]), patch.dict(critic, reasons=["other"]):
            self.check_rehashed(summary, "REGISTRY_CRITIC")

    def check_note_versions(self, summary):
        note = dict(trainingThrough="2019-12-31", diagnosticDays=366,
                    signalCheck="prefix-replay", independentPeriod=False, warning="repeated")
        rows = summary["rows"]
        plain = [dict(r, critic={k: v for k, v in r["critic"].items() if k != "leakage"}) for r in rows]
        current = [dict(r, critic=dict(r["critic"], leakage=note)) for r in plain]
        for batch in (plain, current):
            backup.check_rows(summary["spec"], summary, batch)
        self.check_rehashed(dict(summary, rows=[plain[0], *current[1:]]), "REGISTRY_CRITIC")
        for change in (dict(trainingThrough="2020-01-01"), dict(diagnosticDays=366.0),
                       dict(independentPeriod=True), dict(warning=" "), dict(nCycles=1)):
            with patch.dict(note, change):
                self.check_rehashed(dict(summary, rows=current), "REGISTRY_CRITIC")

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
