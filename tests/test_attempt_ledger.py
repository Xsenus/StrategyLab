"""Receipt reconciliation on synthetic snapshots. No database or external services."""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import attempt_ledger as ledger  # noqa: E402
import registry_backup as backup  # noqa: E402
from morning import night_id  # noqa: E402
from research import NIGHT  # noqa: E402
from search import FIXED, search  # noqa: E402

TIME = "2026-12-22T02:00:00+07:00"


class AttemptLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.root)
            cls.validation = dataset.sync(cls.root / "validation", validation=True)
        cls.fixed = cls.root / "search" / search(cls.root, FIXED, cls.validation)
        cls.jobs, cls.results = [], []
        for i, spec in enumerate([
            dict(FIXED, mode="explore", family="sma", symbol="BTC", max=20),
            dict(NIGHT, day="2026-12-22"),
        ], 1):
            digest = search(cls.root, spec, cls.version)
            report = cls.root / "search" / digest / "summary.json"
            summary = json.loads(report.read_bytes())
            key = summary["fingerprint"]
            cls.results.append(dict(
                digest=digest, fingerprint=key, variants=len(summary["rows"]), created_at=TIME,
            ))
            cls.jobs.append(dict(
                id=night_id(spec["day"]) if "day" in spec else str(uuid.UUID(int=i)),
                state="completed", lease=None, spec=spec,
                created_at=TIME, updated_at=TIME, attempts=i, error=None, progress=100,
                dataset=cls.version, fingerprint=key,
            ))
        cls.jobs.append(dict(cls.jobs[0], id=str(uuid.UUID(int=3)), attempts=3))
        cls.jobs.append(dict(
            cls.jobs[0], id=str(uuid.UUID(int=4)), attempts=1, progress=5, state="failed",
            error="DISK_BUSY", fingerprint=None,
        ))
        cls.archive = vision.encode(dict(schema=1, jobs=cls.jobs, results=cls.results))
        cls.events = [
            dict(event="e1", at=TIME, kind="origin", source="manual", job=cls.jobs[0]["id"]),
            dict(event="e2", at=TIME, kind="origin", source="scheduled", job=cls.jobs[1]["id"]),
            dict(event="e3", at=TIME, kind="pause", reason="REVIEW"),
            dict(event="e4", at=TIME, kind="rejected", reason="DUPLICATE",
                 idea=dict(symbol="BTC/USDT", family="sma", period=20)),
            dict(event="e5", at=TIME, kind="withdrawn", reason="SCOPE",
                 idea=dict(symbol="ETH/USDT", family="rsi", period=12)),
            dict(event="e6", at=TIME, kind="resume", reason="REVIEW_DONE"),
        ]

    def test_log_separates_retries_reused_results_and_manual_events(self):
        record = ledger.build(self.root, self.archive, vision.encode(self.events))
        c = record["counts"]
        self.assertEqual((c["jobs"], c["executions"], c["restarts"]), (4, 7, 3))
        self.assertEqual((c["unpublishedJobs"], c["requestsWithSameResult"]), (1, 1))
        self.assertEqual((c["distinctResults"], c["rows"], c["distinctPublishedIdeas"]), (2, 7, 7))
        self.assertEqual(c["sources"], {"manual": 1, "scheduled": 1, "unknown": 2})
        self.assertEqual(c["calibrationRows"], 56)
        self.assertEqual(c["distinctIdeasIncludingManual"], 8)
        self.assertEqual((c["manualOutsideQueue"], c["manualRejected"], c["pauses"]), (2, 1, 1))
        requests = {row["id"]: row for row in record["requests"]}
        self.assertEqual(requests[self.jobs[2]["id"]]["sameResultAs"], self.jobs[0]["id"])
        self.assertIsNone(requests[self.jobs[3]["id"]]["published"])
        self.assertEqual(requests[self.jobs[3]["id"]]["reason"], "DISK_BUSY")
        self.assertEqual(sum(c["decisions"].values()), 7)
        self.assertEqual(len(record["pauses"]), 2)

    def test_before_first_publication_reconcile_cancellations_failures_and_manual_events(self):
        cancelled = dict(self.jobs[0], state="cancelled", progress=0, attempts=0, fingerprint=None)
        failed = dict(self.jobs[-1], attempts=3)
        initial = vision.encode(dict(schema=1, jobs=[cancelled], results=[]))
        later = vision.encode(dict(schema=1, jobs=[failed, cancelled], results=[]))
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.registry.local.json"
            second = Path(tmp) / "second.registry.local.json"
            with patch.object(backup, "database", return_value=initial) as call:
                receipt = backup.execute("export-attempts", self.root, first)
                call.assert_called_once_with("export", b"")
            self.assertEqual(receipt, dict(status="ATTEMPTS_EXPORTED", jobs=1, results=0,
                                           datasets=1, sha256=vision.sha(initial)))
            options = dict(previous=first, previous_digest=receipt["sha256"])
            with patch.object(backup, "database", return_value=later) as call:
                receipt = backup.execute("export-attempts", self.root, second, **options)
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_DESTINATION"):
                    backup.execute("export-attempts", self.root, second)
                call.assert_called_once_with("export", b"")
            events = Path(tmp) / "events.local.json"
            events.write_bytes(vision.encode([self.events[0], *self.events[2:]]))
            publication = ledger.export(self.root, second, receipt["sha256"],
                                        events, vision.sha(events.read_bytes()), **options)
            record = json.loads(Path(publication["ledger"]).read_bytes())
            self.assertEqual(publication["checkedPreviousRegistry"], vision.sha(initial))
            self.assertEqual((record["results"], record["counts"]["decisions"]), ({}, {}))
            counts = record["counts"]
            self.assertEqual((counts["jobs"], counts["unpublishedJobs"], counts["rows"]), (2, 2, 0))
            self.assertEqual((counts["manualRejected"], counts["pauses"], counts["restarts"]), (1, 1, 2))
            self.assertEqual([r["executions"] for r in record["requests"]], [0, 3])
            self.assertTrue(all(r["published"] is None and r["sameResultAs"] is None for r in record["requests"]))
            self.assertEqual(first.read_bytes(), initial)
            self.assertEqual(second.read_bytes(), later)

    def test_first_full_report_must_preserve_unpublished_jobs(self):
        failed = self.jobs[-1]
        previous = vision.encode(dict(schema=1, jobs=[failed], results=[]))
        self.assertEqual(ledger.build(self.root, self.archive, previous=previous),
                         ledger.build(self.root, self.archive))
        for jobs in (self.jobs[:-1], [*self.jobs[:-1], dict(failed, error="TIMEOUT")]):
            changed = vision.encode(dict(schema=1, jobs=jobs, results=self.results))
            with self.assertRaisesRegex(vision.DataError, "TRIAL_REGISTRY_CHANGED"):
                ledger.build(self.root, changed, previous=previous)

    def test_early_ledger_still_requires_complete_terminal_jobs_and_valid_links(self):
        failed = self.jobs[-1]
        for jobs, code in (([], "REGISTRY_SCHEMA"), ([dict(failed, state="queued")], "REGISTRY_ACTIVE"),
                           ([self.jobs[0]], "REGISTRY_LINK"), ([dict(failed, lease="active")], "REGISTRY_ACTIVE"),
                           ([dict(failed, fingerprint=self.jobs[0]["fingerprint"])], "REGISTRY_LINK"),
                           ([failed, failed], "REGISTRY_DUPLICATE")):
            raw = vision.encode(dict(schema=1, jobs=jobs, results=[]))
            path = self.root / "invalid-early.registry.local.json"
            with self.subTest(code=code), patch.object(backup, "database", return_value=raw):
                with self.assertRaisesRegex(vision.DataError, code):
                    backup.execute("export-attempts", self.root, path)
                self.assertFalse(path.exists())
                with self.assertRaisesRegex(vision.DataError, code):
                    ledger.build(self.root, raw)

    def test_failed_job_requires_an_execution_in_early_and_full_exports(self):
        failed = dict(self.jobs[-1], attempts=0)
        for progress in (0, 100):
            for jobs, results in (([], []), (self.jobs[:-1], self.results)):
                raw = vision.encode(dict(schema=1, jobs=[*jobs, dict(failed, progress=progress)], results=results))
                with self.subTest(rows=len(jobs), progress=progress), self.assertRaisesRegex(
                        vision.DataError, "REGISTRY_JOB"):
                    ledger.build(self.root, raw)
                if results:
                    self.check_location(raw, "REGISTRY_JOB", job=len(jobs) + 1)
        # Cancellation before any worker took the job is a real terminal state.
        cancelled = dict(failed, state="cancelled", progress=0, error=None)
        raw = vision.encode(dict(schema=1, jobs=[cancelled], results=[]))
        self.assertEqual(ledger.build(self.root, raw)["counts"]["executions"], 0)

    def test_early_ledger_is_not_a_backup_or_a_restore_drill(self):
        raw = vision.encode(dict(schema=1, jobs=[self.jobs[-1]], results=[]))
        path = self.root / "early.registry.local.json"
        with patch.object(backup, "database", return_value=raw) as db:
            with self.assertRaisesRegex(vision.DataError, "REGISTRY_SCHEMA"):
                backup.execute("export", self.root, path)
            db.assert_called_once_with("export", b"")
        self.assertFalse(path.exists())
        path.write_bytes(raw)
        with patch.object(backup, "database", side_effect=AssertionError("must not connect")):
            for action in ("verify", "drill"):
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_SCHEMA"):
                    backup.execute(action, self.root, path, vision.sha(raw))
            with self.assertRaisesRegex(vision.DataError, "REGISTRY_SCHEMA"):
                backup.verify(self.root, raw)

    def check_republished(self, report, code):
        body = vision.encode(report)
        digest = vision.sha(body)
        with tempfile.TemporaryDirectory() as isolated:
            root = Path(isolated)
            path = root / "search" / digest
            path.mkdir(parents=True)
            (path / "summary.json").write_bytes(body)
            with self.assertRaisesRegex(vision.DataError, code):
                ledger.published(root, dict(digest=digest, fingerprint=report["fingerprint"]))

    def night_report(self):
        folder = self.root / "search" / self.results[1]["digest"]
        return json.loads((folder / "summary.json").read_bytes())

    def repin_night(self, report):
        source = self.root / "search" / self.results[1]["digest"]
        body = vision.encode(report)
        key = vision.sha(body)
        folder = source.parent / key
        folder.mkdir()
        (folder / "summary.json").write_bytes(body)
        for r in report["rows"]:
            name = r["id"] + ".json"
            (folder / name).write_bytes((source / name).read_bytes())
        archive = json.loads(self.archive)
        archive["results"][1]["digest"] = key
        return vision.encode(archive)

    def test_conflicting_critic_blocks_ledger_even_if_the_hash_is_updated(self):
        report = self.night_report()
        row = report["rows"][0]
        row["critic"]["verdict"] = "REJECT" if row["status"] == "INVESTIGATE" else "INVESTIGATE"
        data = self.repin_night(report)
        path = self.root / "inconsistent.registry.local.json"
        path.write_bytes(data)
        with patch.object(ledger, "publish") as publish, self.assertRaisesRegex(
                vision.DataError, "REGISTRY_CRITIC"):
            ledger.export(self.root, path, vision.sha(data))
        publish.assert_not_called()

    def test_passport_from_another_catalog_blocks_export_even_after_repinning(self):
        report = self.night_report()
        report["rows"][-1]["proposal"]["passport"]["catalogSha256"] = "a" * 64
        data = self.repin_night(report)
        path = self.root / "crossed.registry.local.json"
        path.write_bytes(data)
        with patch.object(ledger, "publish") as publish, self.assertRaisesRegex(
                vision.DataError, "TRIAL_PASSPORT"):
            ledger.export(self.root, path, vision.sha(data))
        publish.assert_not_called()

    def test_passport_fields_are_bound_to_the_actual_night_and_rule(self):
        original = self.night_report()
        ticket = original["rows"][0]["proposal"]["passport"]
        for field, value in (("schema", "idea-v2"), ("period", float(ticket["period"])),
                             ("proposedOn", "2026-12-21"), ("components", ticket["components"][::-1]),
                             ("execution", "same_close"), ("symbol", "other"), ("semanticKey", "0" * 64)):
            report = deepcopy(original)
            report["rows"][0]["proposal"]["passport"][field] = value
            with self.subTest(field=field):
                self.check_republished(report, "TRIAL_KEY" if field == "semanticKey" else "TRIAL_PASSPORT")
        for missing in ("catalog", "passport"):
            report = deepcopy(original)
            if missing == "catalog":
                del report["research"]["catalog"]
            else:
                del report["rows"][-1]["proposal"]["passport"]
            with self.subTest(missing=missing):
                self.check_republished(report, "TRIAL_PASSPORT")

    def test_recorded_catalog_survives_source_changes_but_must_match_the_snapshot(self):
        report = self.night_report()
        catalog = report["research"]["catalog"]
        catalog["implementation"]["indicators"] = "b" * 64
        for row in report["rows"]:
            row["proposal"]["passport"]["catalogSha256"] = vision.sha(vision.encode(catalog))
        expected = ledger.build(self.root, self.archive)["counts"]
        self.assertEqual(ledger.build(self.root, self.repin_night(report))["counts"], expected)
        for field, value in (("dataset", "c" * 64), ("schema", "unknown"), ("sources", {}),
                             ("implementation", {"indicators": "bad"})):
            changed = deepcopy(report)
            changed["research"]["catalog"][field] = value
            for row in changed["rows"]:
                row["proposal"]["passport"]["catalogSha256"] = vision.sha(vision.encode(changed["research"]["catalog"]))
            with self.subTest(field=field):
                self.check_republished(changed, "TRIAL_CATALOG")
        # A report predating L29 carries neither a catalog nor any passports.
        del report["research"]["catalog"]
        for row in report["rows"]:
            del row["proposal"]["passport"]
        self.assertEqual(ledger.build(self.root, self.repin_night(report))["counts"], expected)

    def test_rehashed_night_counts_and_exclusions_are_checked(self):
        path = self.root / "search" / self.results[1]["digest"] / "summary.json"
        report = json.loads(path.read_bytes())
        study = report["research"]
        rule = next(row["id"] for row in study["training"] if "-and-" in row["id"])
        overlap = dict(study, previous=[rule])
        self.assertEqual(len(backup.night_pool(overlap, study["training"])), study["available"])
        picked = report["rows"][0]["id"]
        repeat = dict(study, previous=[picked], available=study["available"] - 1,
                      excluded=study["excluded"] + 1)
        self.check_republished(dict(report, research=repeat), "TRIAL_NIGHT")
        cases = [
            ("TRIAL_BUDGET", dict(paidCalls=False)), ("TRIAL_BUDGET", dict(paidCalls=0.0)),
            ("TRIAL_BUDGET", dict(budget=float(study["budget"]))),
            ("TRIAL_PREVIOUS", dict(previous=rule)), ("TRIAL_PREVIOUS", dict(previous=[rule, rule])),
            ("TRIAL_PREVIOUS", dict(previous=["BTC-sma-10"])),
            ("TRIAL_PREVIOUS", dict(previous=[{}])),
            ("TRIAL_POOL", dict(available=study["available"] + 1)),
            ("TRIAL_POOL", dict(excluded=float(study["excluded"]))),
        ]
        for error, changes in cases:
            with self.subTest(changes=changes):
                self.check_republished(dict(report, research=dict(study, **changes)), error)

    def reject_archive(self, data, code, **options):
        with self.assertRaisesRegex(vision.DataError, code):
            ledger.build(self.root, data, previous=options["previous"].read_bytes() if options else None)
        target = self.root / "rewritten.registry.local.json"
        target.write_bytes(data)
        for action in ("verify", "drill"):
            with patch.object(backup, "database") as call, self.assertRaisesRegex(vision.DataError, code):
                backup.execute(action, self.root, target, vision.sha(data), **options)
            call.assert_not_called()

        destination = self.root / "failed.registry.local.json"
        with patch.object(backup, "database", return_value=data) as call, self.assertRaisesRegex(
                vision.DataError, code):
            backup.execute("export", self.root, destination, **options)
        call.assert_called_once_with("export", b"")
        self.assertFalse(destination.exists())

    def test_rehashed_training_exclusions_and_pool_are_checked_before_restore(self):
        summary = self.night_report()
        study = summary["research"]
        training = study["training"]
        pick = summary["rows"][-1]
        used = next(row for row in training if row["symbol"] == pick["symbol"] and row["family"] == pick["family"])
        for change, code in (
                ({"training": None}, "TRIAL_TRAINING"),
                ({"training": training[:-1]}, "TRIAL_TRAINING"),
                ({"training": training[:-1] + [{}]}, "TRIAL_RULE"),
                ({"training": training[:-1] + [training[0]]}, "TRIAL_TRAINING"),
                ({"previous": [pick["id"], pick["id"]]}, "TRIAL_PREVIOUS"),
                ({"previous": ["ETH-sma-15"]}, "TRIAL_PREVIOUS"),
                ({"available": study["available"] + 2}, "TRIAL_POOL"),
                ({"available": float(study["available"])}, "TRIAL_POOL"),
                ({"previous": [pick["id"]], "available": study["available"] - 1,
                  "excluded": study["excluded"] + 1}, "TRIAL_NIGHT")):
            with self.subTest(code=code, fields=list(change)), patch.dict(study, change):
                self.reject_archive(self.repin_night(summary), code)
        with patch.dict(used, id=pick["id"], period=pick["period"]):
            self.reject_archive(self.repin_night(summary), "TRIAL_NIGHT")

    def check_location(self, data, code, **location):
        with self.assertRaisesRegex(vision.DataError, code) as problem:
            backup.verify_registry(self.root, data, locate=True)
        self.assertEqual(problem.exception.registry_location, dict(archive="current", **location))

    def test_history_reconciles_nights_even_when_archive_is_shuffled(self):
        first = self.jobs[1]
        history = ledger.published(self.root, self.results[1])
        previous = sorted(row["id"] for row in history["rows"])
        later = "2026-12-26T02:00:00+07:00"
        spec = dict(NIGHT, day=later[:10])
        failed = dict(self.jobs[3], spec=dict(NIGHT, day="2026-12-23"),
                      id=night_id("2026-12-23"))
        cancelled = dict(failed, spec=dict(NIGHT, day="2026-12-24"), state="cancelled",
                         id=night_id("2026-12-24"), attempts=0, error=None)
        # All three reports are valid in isolation, including the one with
        # a partial exclusion list and the one with no previous picks.
        for picks in (previous, previous[:-1], []):
            digest = search(self.root, spec, self.version, previous=picks)
            report = json.loads((self.root / "search" / digest / "summary.json").read_bytes())
            key = report["fingerprint"]
            result = dict(digest=digest, fingerprint=key, variants=len(report["rows"]), created_at=later)
            job = dict(first, id=night_id(spec["day"]), spec=spec, fingerprint=key,
                       created_at=later, updated_at=later)
            raw = vision.encode(dict(schema=1, jobs=[job, cancelled, failed, *self.jobs],
                                     results=[result, *self.results]))
            with self.subTest(picks=len(picks)):
                if picks == previous:
                    c = ledger.build(self.root, raw)["counts"]
                    self.assertEqual((c["rows"], c["unpublishedJobs"]), (13, 3))
                    missing = vision.encode(dict(schema=1, jobs=[job], results=[result]))
                    self.reject_archive(missing, "TRIAL_HISTORY")
                    self.check_location(missing, "TRIAL_HISTORY", job=1, result=1,
                                        file=f"search/{digest}/summary.json", missingIdeas=0,
                                        extraIdeas=len(previous))
                else:
                    self.reject_archive(raw, "TRIAL_HISTORY")
                    self.check_location(raw, "TRIAL_HISTORY", job=1, result=1,
                                        file=f"search/{digest}/summary.json", missingIdeas=len(previous) - len(picks),
                                        extraIdeas=0, sourceJob=5)

    def test_only_one_night_job_per_day_even_if_unpublished(self):
        night = self.jobs[1]
        failed = dict(self.jobs[3], spec=night["spec"], id=str(uuid.UUID(int=9)))
        cancelled = dict(failed, id=str(uuid.UUID(int=10)), state="cancelled", attempts=0,
                         progress=0, error=None)
        for other in (dict(night, id=str(uuid.UUID(int=11))), failed, cancelled):
            with self.subTest(state=other["state"]):
                raw = vision.encode(dict(schema=1, jobs=[*self.jobs, other], results=self.results))
                self.reject_archive(raw, "TRIAL_DAY")
                self.check_location(raw, "TRIAL_DAY", firstJob=2, job=5)
        raw = vision.encode(dict(schema=1, jobs=[self.jobs[0], failed, cancelled], results=self.results[:1]))
        self.reject_archive(raw, "TRIAL_DAY")

    def test_night_uuid_is_bound_to_day_before_drill_even_without_a_result(self):
        # The panel constructs a Guid from the first 16 bytes in .NET byte order.
        self.assertEqual(self.jobs[1]["id"], "5e886e4a-ccf6-678b-6646-7f6cc2a32217")
        for state in ("completed", "failed", "cancelled"):
            with self.subTest(state=state):
                jobs = deepcopy(self.jobs)
                results = self.results
                if state != "completed":
                    jobs[1].update(state=state, fingerprint=None, progress=0,
                                   error="DISK_BUSY" if state == "failed" else None)
                    results = results[:1]
                valid = dict(schema=1, jobs=jobs, results=results)
                self.assertEqual(backup.verify(self.root, vision.encode(valid))["jobs"], 4)
                jobs[1]["id"] = night_id("2026-12-23")
                data = vision.encode(valid)
                self.reject_archive(data, "TRIAL_NIGHT_ID")
                self.check_location(data, "TRIAL_NIGHT_ID", job=2)
                with self.assertRaisesRegex(vision.DataError, "TRIAL_NIGHT_ID") as problem:
                    backup.verify_registry(self.root, self.archive, previous=data, locate=True)
                self.assertEqual(problem.exception.registry_location, dict(archive="previous", job=2))

    def test_rehashed_validation_must_support_every_decision_without_a_freeze(self):
        original = json.loads((self.fixed / "summary.json").read_bytes())
        key = original["fingerprint"]
        job = dict(self.jobs[0], spec=FIXED, dataset=self.validation, fingerprint=key)
        for change, code in (("status", "REVIEW_CLASSIFICATION"), ("reasons", "REVIEW_CLASSIFICATION"),
                             ("neighbour", "REVIEW_CLASSIFICATION"), ("p", "REVIEW_BOOTSTRAP"),
                             ("windows", "REVIEW_WINDOWS")):
            with self.subTest(change=change):
                report = deepcopy(original)
                core = next(r for r in report["rows"] if r["core"] and r["status"] == "REJECTED")
                neighbour = next(r for r in report["rows"] if not r["core"])
                if change == "status":
                    core.update(status="REVIEW", reasons=[])
                elif change == "reasons":
                    core["reasons"].pop()
                elif change == "neighbour":
                    neighbour["reasons"] = []
                elif change == "p":
                    # Still on the 1/2000 grid, but inconsistent with saved samples.
                    neighbour["p"]["28"] = .5 if neighbour["p"]["28"] != .5 else .75
                else:
                    core["windows"][0] *= 2
                body = vision.encode(report)
                digest = vision.sha(body)
                folder = self.fixed.with_name(digest)
                shutil.copytree(self.fixed, folder)
                (folder / "summary.json").write_bytes(body)
                result = dict(digest=digest, fingerprint=key, variants=36, created_at=TIME)
                raw = vision.encode(dict(schema=1, jobs=[job], results=[result]))
                self.reject_archive(raw, code)
                with self.assertRaisesRegex(vision.DataError, code) as problem:
                    ledger.build(self.root, self.archive, previous=raw)
                self.assertEqual(problem.exception.registry_location, dict(
                    archive="previous", job=1, result=1, file=f"search/{digest}/summary.json"))

    def test_full_registry_includes_preregistered_long_neighbors(self):
        version, digest = self.validation, self.fixed.name
        report = json.loads((self.root / "search" / digest / "summary.json").read_bytes())
        key = report["fingerprint"]
        result = dict(digest=digest, fingerprint=key, variants=36, created_at=TIME)
        job = dict(self.jobs[0], id=str(uuid.UUID(int=5)), spec=FIXED, dataset=version, fingerprint=key)
        raw = vision.encode(dict(schema=1, jobs=self.jobs + [job], results=self.results + [result]))
        record = ledger.build(self.root, raw)
        self.assertEqual(record["counts"]["rows"], 43)
        bootstrap = self.root / "search" / digest / "bootstrap.json"
        manifest = self.root / "validation" / "versions" / version / "manifest.json"
        for file in (bootstrap, manifest):
            original = file.read_bytes()
            try:
                file.write_bytes(original + b"bad")
                fields = dict(result=3) if file == bootstrap else {}
                self.check_location(raw, "DIGEST_MISMATCH", job=5,
                                    file=file.relative_to(self.root).as_posix(), **fields)
            finally:
                file.write_bytes(original)
        for field in ("min", "max", "step"):
            altered = dict(FIXED, **{field: float(FIXED[field])})
            with self.subTest(field=field, source="report"):
                self.check_republished(dict(report, spec=altered), "REGISTRY_SPEC")
            with self.subTest(field=field, source="job"):
                archive = dict(schema=1, jobs=[dict(job, spec=altered)], results=[result])
                with self.assertRaisesRegex(vision.DataError, "REGISTRY_SPEC"):
                    ledger.build(self.root, vision.encode(archive))
        rows = record["results"][key]["rows"]
        self.assertEqual({row["id"] for row in rows if row["period"] > 120},
                         {f"{s}-{name}" for s in ("BTC", "ETH") for name in ("sma-125", "momentum-150")})
        for core, status in ((True, "NEIGHBOR"), (False, "REVIEW")):
            row = next(r for r in report["rows"] if r["core"] is core)
            before, row["status"] = row["status"], status
            with self.subTest(core=core):
                self.check_republished(report, "TRIAL_DECISION")
            row["status"] = before
        long_row = next(r for r in report["rows"] if r["period"] == 150)
        long_row.update(period=151, id=long_row["id"].replace("-150", "-151"))
        with patch.object(ledger, "verified", return_value=vision.encode(report)):
            with self.assertRaisesRegex(vision.DataError, "TRIAL_GRID"):
                ledger.published(self.root, result)

    def test_long_neighbors_are_not_manual_or_nightly_rules(self):
        for n in (125, 150):
            with self.assertRaisesRegex(vision.DataError, "TRIAL_RULE"):
                ledger.identity(ledger.candidate("BTC/USDT", "sma", n))
            event = dict(self.events[3], idea=dict(symbol="BTC/USDT", family="sma", period=n))
            with self.assertRaisesRegex(vision.DataError, "TRIAL_RULE"):
                ledger.declarations(vision.encode([event]), set())

    def test_no_declarations_means_unknown(self):
        record = ledger.build(self.root, self.archive)
        self.assertEqual(record["counts"]["sources"], {"unknown": 4})
        for field in ("manualOutsideQueue", "manualRejected", "pauses", "distinctIdeasIncludingManual"):
            self.assertIsNone(record["counts"][field])

    def test_wrong_links_order_duplicate_events_and_commands_are_rejected(self):
        first, _, pause, idea, _, resume = self.events
        for items in (
            [dict(first, job="unknown")], [first, dict(first, event="other")],
            [first, first], [resume], [pause, dict(pause, event="other")],
            [first, dict(pause, at="2020-01-01T00:00:00Z")],
            [dict(idea, reason="RUN --execute")], [dict(idea, extra="command")],
            [dict(idea, idea=dict(idea["idea"], family="unlisted"))],
        ):
            with self.subTest(items=items), self.assertRaises(vision.DataError):
                ledger.declarations(vision.encode(items), {j["id"] for j in self.jobs})

    def test_previous_registry_allows_growth_and_reordering_without_changing_ledger(self):
        previous = vision.encode(dict(schema=1, jobs=self.jobs[:2][::-1], results=self.results[::-1]))
        archive = self.root / "current.registry.local.json"
        baseline = self.root / "earlier.registry.local.json"
        archive.write_bytes(self.archive)
        baseline.write_bytes(previous)
        args = self.root, archive, vision.sha(self.archive)
        plain = ledger.export(*args)
        receipt = ledger.export(*args, previous=baseline, previous_digest=vision.sha(previous))
        self.assertEqual(receipt.pop("checkedPreviousRegistry"), vision.sha(previous))
        self.assertEqual(plain, receipt)
        with patch.object(ledger, "publish", side_effect=AssertionError):
            for options in (dict(previous=baseline), dict(previous_digest=vision.sha(previous))):
                with self.assertRaisesRegex(vision.DataError, "TRIAL_PREVIOUS_HASH"):
                    ledger.export(*args, **options)
            baseline.write_bytes(self.archive)
            with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                ledger.export(*args, previous=baseline, previous_digest=vision.sha(previous))

    def test_backup_checks_prior_copy_before_export_and_drill(self):
        older = vision.encode(dict(schema=1, jobs=self.jobs[:2][::-1], results=self.results[::-1]))
        baseline = self.root / "prior.registry.local.json"
        baseline.write_bytes(older)
        saved = vision.sha(older)
        target = self.root / "new.registry.local.json"
        digest = vision.sha(self.archive)
        options = dict(previous=baseline, previous_digest=saved)
        with patch.object(backup, "database", return_value=self.archive) as db:
            exported = backup.execute("export", self.root, target, **options)
            db.assert_called_once_with("export", b"")
        self.assertEqual(target.read_bytes(), self.archive)
        self.assertEqual(exported["checkedPreviousRegistry"], saved)
        with patch.object(backup, "database", return_value=b"ROLLED_BACK") as db:
            for action, status in (("verify", "VERIFIED"), ("drill", "ROLLED_BACK")):
                receipt = backup.execute(action, self.root, target, digest, **options)
                self.assertEqual(receipt, dict(exported, status=status))
            db.assert_called_once_with("drill", self.archive)
        self.assertEqual(baseline.read_bytes(), older)
        for args, code in ((dict(previous=baseline), "TRIAL_PREVIOUS_HASH"),
                           (dict(previous_digest=saved), "TRIAL_PREVIOUS_HASH"),
                           (dict(previous=baseline, previous_digest=digest), "DIGEST_MISMATCH")):
            for action in ("verify", "drill", "export"):
                dest = self.root / "unused.registry.local.json" if action == "export" else target
                with self.subTest(action=action, code=code), patch.object(backup, "database") as db, \
                        self.assertRaisesRegex(vision.DataError, code):
                    backup.execute(action, self.root, dest, digest, **args)
                db.assert_not_called()

    def test_previous_registry_detects_truncation_and_replacement_before_publication(self):
        baseline = self.root / "pinned.registry.local.json"
        baseline.write_bytes(self.archive)
        current = self.root / "edited.registry.local.json"
        cases = [
            (self.jobs[:1], self.results[:1]),  # last night and its report disappeared
            (self.jobs[:-1], self.results),  # failed without any result
            (self.jobs[:2] + self.jobs[3:], self.results),  # reused result still present
            ([*self.jobs[:-1], dict(self.jobs[-1], error="OTHER")], self.results),
            ([dict(self.jobs[0], attempts=2), *self.jobs[1:]], self.results),
            # Earlier grid publications can be reused and remain valid in isolation.
            (self.jobs, [dict(self.results[0], created_at="2026-12-22T01:57:00+07:00"), self.results[1]]),
        ]
        for i, (jobs, results) in enumerate(cases):
            data = vision.encode(dict(schema=1, jobs=jobs, results=results))
            current.write_bytes(data)
            with self.subTest(case=i), patch.object(ledger, "publish", side_effect=AssertionError):
                ledger.build(self.root, data)  # internally consistent in isolation
                self.reject_archive(data, "TRIAL_REGISTRY_CHANGED",
                                    previous=baseline, previous_digest=vision.sha(self.archive))
                with self.assertRaisesRegex(vision.DataError, "TRIAL_REGISTRY_CHANGED"):
                    ledger.export(self.root, current, vision.sha(data),
                                  previous=baseline, previous_digest=vision.sha(self.archive))

    def test_event_clock_orders_ticks_across_offsets_without_truncating(self):
        pause, resume = self.events[2], self.events[-1]
        self.assertEqual(ledger.event_instant("2026-12-22T02:05+07:00"),
                         ledger.event_instant("2026-12-21T19:05:00Z"))
        a = dict(pause, at="2026-12-22T02:05:00.1234567+07:00")
        for when in ("2026-12-21T19:05:00.12345670Z", "2026-12-21T19:05:00.1234568+00:00"):
            ledger.declarations(vision.encode([a, dict(resume, at=when)]), set())
        for when in ("2026-12-21T19:05:00.1234566Z", "2026-12-21T19:05:00.123456709Z",
                     "2026-12-21T20:05:01+00:60", "2026-12-22T02:05:01", "2026-02-31T02:05:01Z", None):
            with self.subTest(when=when), self.assertRaisesRegex(vision.DataError, "TRIAL_EVENT_TIME"):
                ledger.declarations(vision.encode([a, dict(resume, at=when)]), set())

    def test_previous_declarations_allow_only_an_unchanged_prefix(self):
        current = self.root / "current.events.local.json"
        previous = self.root / "earlier.events.local.json"
        archive = self.root / "jobs.registry.local.json"
        archive.write_bytes(self.archive)
        # Reformatting and object key order have no meaning in JSON.
        previous.write_text(json.dumps(self.events[:4], indent=2), encoding="utf-8")
        saved = vision.sha(previous.read_bytes())
        options = dict(previous_events=previous, previous_event_digest=saved)
        current.write_bytes(vision.encode(self.events))
        args = self.root, archive, vision.sha(self.archive), current, vision.sha(current.read_bytes())
        plain = ledger.export(*args)
        pinned = ledger.export(*args, **options)
        self.assertEqual(pinned.pop("checkedPreviousEvents"), saved)
        self.assertEqual(pinned, plain)
        first, second, pause, idea, withdrawal, resume = self.events
        for entries in (self.events[:3], [second, first, pause, idea, withdrawal, resume],
                        [first, second, pause, withdrawal, resume],
                        [first, second, pause, dict(idea, reason="OTHER"), withdrawal, resume],
                        [dict(first, source="scheduled"), second, pause, idea, withdrawal, resume]):
            current.write_bytes(vision.encode(entries))
            with self.subTest(entries=entries), patch.object(ledger, "publish", side_effect=AssertionError):
                ledger.declarations(current.read_bytes(), {j["id"] for j in self.jobs})
                with self.assertRaisesRegex(vision.DataError, "TRIAL_EVENTS_CHANGED"):
                    ledger.export(*args[:-1], vision.sha(current.read_bytes()), **options)

    def test_previous_events_need_both_pins_and_preserve_number_types(self):
        here = self.root / "events-now.json"
        past = self.root / "events-before.json"
        here.write_bytes(vision.encode(self.events))
        prior = json.loads(here.read_bytes())
        prior[3]["idea"]["period"] = 20.0
        past.write_bytes(vision.encode(prior))
        args = here, vision.sha(here.read_bytes())
        saved = vision.sha(past.read_bytes())
        for paths in ((*args, past, None), (*args, None, saved), (None, None, past, saved)):
            with self.assertRaisesRegex(vision.DataError, "TRIAL_PREVIOUS_EVENTS_HASH"):
                ledger.read_events(*paths)
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            ledger.read_events(*args, past, "f" * 64)
        with self.assertRaisesRegex(vision.DataError, "TRIAL_EVENTS_CHANGED"):
            ledger.read_events(*args, past, saved)

    def test_pinned_input_files_and_repeat(self):
        archive = self.root / "test.registry.local.json"
        archive.write_bytes(self.archive)
        events = self.root / "events.local.json"
        events.write_bytes(vision.encode(self.events))
        args = self.root, archive, vision.sha(self.archive), events, vision.sha(events.read_bytes())
        out = ledger.export(*args)
        self.assertEqual(out, ledger.export(*args))
        self.assertEqual(out["sha256"], vision.sha(Path(out["ledger"]).read_bytes()))
        events.write_bytes(b"[]")
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            ledger.export(*args)
        with self.assertRaisesRegex(vision.DataError, "EVENTS_HASH"):
            ledger.export(*args[:-1])
