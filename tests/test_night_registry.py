"""Join real synthetic reports with synthetic timer events and an offline L21 export."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_history import dataset, response, vision
from test_night_series import save, scheduled_job
import night_series as series
import registry_backup
from search import search
from vision import encode, sha


class NightRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(cls.root)
        jobs, results, items, previous = [], [], [], []
        # The series begins AFTER one real calculation. A truncated export
        # can retain all three jobs but omit the source of their exclusions.
        for i, case in enumerate((None, "normal", "offline", "restart"), -1):
            fixture = scheduled_job(i)
            job = fixture.job
            digest = search(cls.root, job["spec"], version, previous=previous)
            folder = cls.root / "search" / digest
            raw = (folder / "summary.json").read_bytes()
            summary = json.loads(raw)
            rows, key = summary["rows"], summary["fingerprint"]
            previous = sorted(previous + [r["id"] for r in rows])
            job.update(digest=digest, dataset=version, variants=len(rows))
            results.append(dict(fingerprint=key, digest=digest, variants=len(rows), created_at=job["updated"]))
            jobs.append(dict(id=job["id"], spec=job["spec"], dataset=version, state="completed",
                             progress=100, attempts=job["attempts"], lease=None, error=None,
                             fingerprint=key, created_at=job["created"], updated_at=job["updated"]))
            if case is None:
                continue
            fixture.receipt["dataset"] = version
            fixture.files = {"state": encode(fixture.state), fixture.path: raw}
            for row in rows:
                fixture.files[fixture.path + "/variants/" + row["id"]] = (folder / (row["id"] + ".json")).read_bytes()
            saved = save(cls.root, fixture)
            items.append(dict(case=case, **{k: saved[k] for k in ("day", "instance", "evidence")}))
        items[1].update({"from": "2020-02-28T18:59:00Z", "until": "2020-02-28T19:02:00Z"})
        items[2].update({"from": "2020-03-01T02:00:10+07:00", "until": "2020-03-01T02:00:40+07:00"})
        cls.book = encode(dict(schema=1, scope="demo", nights=items))
        cls.journal = cls.root / "journal.json"
        cls.journal.write_bytes(cls.book)
        cls.archive = dict(schema=1, jobs=jobs, results=results)

    def setUp(self):
        self.data = deepcopy(self.archive)
        self.registry = self.root / "registry.json"

    def run_review(self, *extra, code=0):
        raw = encode(self.data)
        self.registry.write_bytes(raw)
        args = ["review", "--root", str(self.root), "--journal", str(self.journal),
                "--sha256", sha(self.book), "--registry", str(self.registry), "--registry-sha256", sha(raw)]
        output = io.StringIO()
        with patch.object(registry_backup, "database", side_effect=AssertionError), \
                patch.object(series.night, "HTTPConnection", side_effect=AssertionError), \
                patch.object(series.night, "task_info", side_effect=AssertionError), redirect_stdout(output):
            self.assertEqual(series.main([*args, *extra]), code, output.getvalue())
        self.assertEqual(self.registry.read_bytes(), raw)
        self.assertEqual(self.journal.read_bytes(), self.book)
        return json.loads(output.getvalue())

    def test_entire_export_is_read_only_order_independent_and_not_an_approval(self):
        jobs = self.data["jobs"]
        jobs[1]["created_at"] = "2020-02-27T19:00:02.0000000Z"
        jobs.reverse()
        self.data["results"].reverse()
        result = self.run_review()
        self.assertEqual(result["status"], "DEMO_CONSISTENT")
        self.assertIs(result["accepted"], False)
        self.assertEqual(result["checkedRegistry"], sha(encode(self.data)))
        self.assertEqual(result["registryJobs"], 4)
        self.assertFalse((self.root / "attempts").exists())
        self.assertNotIn("prices", json.dumps(result))
        legacy = series.review(self.root, self.journal, sha(self.book))
        self.assertEqual(legacy, {k: v for k, v in result.items() if k not in ("checkedRegistry", "registryJobs")})

    def test_result_transaction_starts_inside_the_final_attempt(self):
        # Nightly results are unique by day. Use the fingerprint, never array position.
        self.data["results"].reverse()
        result = self.data["results"][0]
        self.assertEqual(result["fingerprint"], self.data["jobs"][-1]["fingerprint"])
        # The second attempt cannot start until more than 30 seconds
        # after the first. Postgres timestamps are precise to microseconds.
        for stamp in ("2020-02-29T19:00:01.999999Z", "2020-02-29T19:00:32Z",
                      "2020-02-29T19:00:55.000001Z", "2020-02-29T19:00:54.9999991Z",
                      "2020-03-02T00:00:00Z"):
            with self.subTest(stamp=stamp), patch.dict(result, created_at=stamp):
                self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})
        for stamp in ("2020-02-29T19:00:32.000001Z", "2020-02-29T19:00:54.999999Z",
                      "2020-02-29T19:00:55.0000000Z"):
            with self.subTest(stamp=stamp), patch.dict(result, created_at=stamp):
                self.assertEqual(self.run_review()["status"], "DEMO_CONSISTENT")
        # For an unretried job the lower bound includes creation.
        first = self.data["jobs"][1]
        with patch.dict(self.data["results"][-2], created_at=first["created_at"]):
            self.assertEqual(self.run_review()["status"], "DEMO_CONSISTENT")
        with patch.dict(self.data["jobs"][-1], updated_at="2020-02-29T19:00:55.000001Z"):
            self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})

    def test_missing_first_history_and_duplicate_outside_visible_rows(self):
        self.data["jobs"].pop(0)
        self.data["results"].pop(0)
        self.assertEqual(self.run_review(code=1), {"status": "TRIAL_HISTORY"})
        self.data = deepcopy(self.archive)
        job = self.data["jobs"][1]
        duplicate = dict(job, id=str(uuid.UUID(int=200)), state="cancelled", fingerprint=None,
                         attempts=0, progress=0)
        later = "2020-03-02T02:00:02+07:00"
        other = dict(duplicate, created_at=later, updated_at=later,
                     spec=dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1))
        self.data["jobs"] += [dict(other, id=str(uuid.UUID(int=n))) for n in range(1, 102)]
        self.assertEqual(self.run_review()["registryJobs"], 105)
        self.data["jobs"].insert(0, duplicate)
        self.assertEqual(self.run_review(code=1), {"status": "TRIAL_DAY"})

    def test_restart_must_explain_the_retry_before_publication(self):
        self.data["results"].reverse()
        self.data["results"][0]["created_at"] = "2020-02-29T19:00:35Z"
        # A different process can complete the retry during the original
        # executor's outage, which ends at 02:00:40 local time.
        self.assertEqual(self.run_review()["status"], "DEMO_CONSISTENT")
        self.journal = self.root / "restart-window.json"
        book = json.loads(self.book)
        for local, code in (("35.0000000", 0), ("35.0000001", 1), ("39", 1)):
            with self.subTest(local=local):
                book["nights"][2]["from"] = f"2020-03-01T02:00:{local}+07:00"
                self.book = encode(book)
                self.journal.write_bytes(self.book)
                result = self.run_review(code=code)
                self.assertEqual(result["status"], "RESTART_AFTER_RESULT" if code else "DEMO_CONSISTENT")

    def test_otherwise_valid_export_disagrees_with_observed_job(self):
        job = self.data["jobs"][2]
        for field, value in (("id", str(uuid.UUID(int=800))), ("attempts", 2),
                             ("created_at", "2020-02-29T02:00:03+07:00"),
                             ("created_at", "2020-02-29T02:00:02.0000001+07:00"),
                             ("updated_at", "2020-02-29T02:00:55.0000001+07:00"),
                             ("updated_at", "2020-02-29T02:00:54+07:00"), ("error", "INTERRUPTED")):
            with self.subTest(field=field), patch.dict(job, {field: value}):
                self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})
        # A re-encoded report still satisfies L21 but differs from the captured bytes.
        result = self.data["results"][2]
        folder = self.root / "search" / result["digest"]
        raw = (folder / "summary.json").read_bytes() + b"\n"
        other = shutil.copytree(folder, folder.parent / sha(raw))
        (other / "summary.json").write_bytes(raw)
        with patch.dict(result, digest=sha(raw)):
            self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})
        # The last night can disappear without breaking earlier reports.
        self.data["jobs"].pop()
        self.data["results"].pop()
        self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})

    def test_reissued_evidence_cannot_hide_a_fractional_change(self):
        original = self.book
        item = json.loads(original)["nights"][1]
        source = series.directory(self.root, item["evidence"]) / "night.json"
        for section in ("job", "origin"):
            with self.subTest(section=section):
                record = json.loads(source.read_bytes())
                record[section]["created"] = "2020-02-29T02:00:02.0000001+07:00"
                raw = encode(record)
                folder = series.directory(self.root, sha(raw))
                folder.mkdir()
                (folder / "night.json").write_bytes(raw)
                book = json.loads(original)
                book["nights"][1]["evidence"] = sha(raw)
                self.book = encode(book)
                self.journal = self.root / "reissued.json"
                self.journal.write_bytes(self.book)
                self.assertEqual(self.run_review(code=1), {"status": "NIGHT_REGISTRY_MISMATCH"})

    def add_completed_grid(self):
        # A separate, non-night job in the full export must pass L21 too.
        spec = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        version = self.data["jobs"][0]["dataset"]
        digest = search(self.root, spec, version)
        folder = self.root / "search" / digest
        summary = json.loads((folder / "summary.json").read_bytes())
        key = summary["fingerprint"]
        stamp = "2020-03-02T03:00:00+00:00"
        self.data["jobs"].append(dict(id=str(uuid.UUID(int=900)), spec=spec, dataset=version,
                                      state="completed", progress=100, attempts=1, lease=None,
                                      error=None, fingerprint=key, created_at=stamp, updated_at=stamp))
        result = dict(fingerprint=key, digest=digest, variants=1, created_at=stamp)
        self.data["results"].append(result)
        return folder, summary, result

    def test_grid_result_can_be_reused_after_its_original_publication(self):
        _, _, result = self.add_completed_grid()
        first = self.data["jobs"][-1]
        self.assertEqual(first["updated_at"], result["created_at"])
        # A second request references the original result, with no second publication.
        self.data["jobs"].append(dict(first, id=str(uuid.UUID(int=901)),
                                      created_at="2020-03-02T03:01:00+00:00",
                                      updated_at="2020-03-02T03:01:10+00:00"))
        self.data["results"].reverse()
        review = self.run_review()
        self.assertEqual((review["status"], review["registryJobs"]), ("DEMO_CONSISTENT", 6))
        self.assertIs(review["accepted"], False)
        self.assertEqual(review["checkedRegistry"], sha(encode(self.data)))

    def test_completed_grid_rejects_research_fields_even_when_both_digests_match(self):
        folder, summary, result = self.add_completed_grid()
        clean = self.run_review()
        self.assertEqual((clean["status"], clean["registryJobs"]), ("DEMO_CONSISTENT", 5))
        self.assertIs(clean["accepted"], False)
        for field, payload in (("research", dict(previous=[], model=False)),
                               ("proposal", dict(id=summary["rows"][0]["id"], arm="baseline",
                                                 day="2020-02-29", prediction=None))):
            for value in (payload, None):
                with self.subTest(field=field, value=value):
                    changed = deepcopy(summary)
                    target = changed if field == "research" else changed["rows"][0]
                    target[field] = value
                    raw = encode(changed)
                    other = shutil.copytree(folder, folder.parent / sha(raw))
                    (other / "summary.json").write_bytes(raw)
                    # run_review also pins the new registry bytes.
                    with patch.dict(result, digest=sha(raw)):
                        self.assertEqual(self.run_review(code=1), {"status": "REGISTRY_GRID"})
                    self.assertFalse((self.root / "attempts").exists())
        self.assertEqual(self.run_review(), clean)

    def test_receipt_pins_and_previous_export(self):
        previous = self.root / "earlier.json"
        raw = encode(dict(schema=1, jobs=self.data["jobs"][:2], results=self.data["results"][:2]))
        previous.write_bytes(raw)
        pair = ["--previous-registry", str(previous), "--previous-sha256", sha(raw)]
        self.assertEqual(self.run_review(*pair)["checkedPreviousRegistry"], sha(raw))
        # A corrupt earlier copy must not be blamed on the observed night.
        changed = json.loads(raw)
        changed["jobs"][1]["id"] = str(uuid.UUID(int=42))
        previous.write_bytes(encode(changed))
        self.assertEqual(self.run_review(*pair[:-1], sha(encode(changed)), code=1), {"status": "TRIAL_NIGHT_ID"})
        previous.write_bytes(raw)
        self.data["jobs"][0]["attempts"] = 2
        self.assertEqual(self.run_review(*pair, code=1), {"status": "TRIAL_REGISTRY_CHANGED"})
        previous.write_bytes(b"{}")
        self.assertEqual(self.run_review(*pair, code=1), {"status": "DIGEST_MISMATCH"})
        self.assertEqual(self.run_review("--previous-registry", str(previous), code=1),
                         {"status": "REGISTRY_ARGUMENTS"})
        for options in (dict(registry=self.registry), dict(registry_digest="0" * 64),
                        dict(previous_registry=previous, previous_digest=sha(raw))):
            with self.subTest(options=options), self.assertRaisesRegex(series.AuditError, "REGISTRY_ARGUMENTS"):
                series.review(self.root, self.journal, sha(self.book), **options)
        with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
            series.review(self.root, self.journal, sha(self.book), registry=self.registry, registry_digest="0" * 64)
