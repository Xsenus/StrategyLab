"""Only invented summary statistics, no prices, authorisations or external services."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from threading import Barrier
import unittest
from unittest.mock import patch

import independent_review as review
from review_packet import candidates
from search import folds
from test_decision_journal import DecisionFixture
from test_review_packet import fixed_rows
from vision import DAY, DataError, encode, sha


class IndependentReview(DecisionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.check.update(first_error=None, tolerance_usdt=0.01)
        rows = fixed_rows(True)
        for row in rows:
            row.update(late=-0.1, windows=[1] * 6, wins=6, hash=sha(row["id"].encode()))
            if row["id"] == "BTC-sma-50":
                row["turnover"] = 2
        self.summary.update(rows=rows, capital=10000.0, days=1095,
                            windows=[[str(a), str(b), str(c - DAY)] for a, b, c in folds()])
        ranked = candidates(self.summary)
        self.packet.update(status="PENDING_REVIEW", selected=deepcopy(ranked[0]),
                           eligible=[r["id"] for r in ranked])
        # Ties count as exceedances. The +1 correction gives .02, .03 and .04.
        self.samples = {k: [0.0001] * n + [0.0] * (1999 - n) for k, n in (("14", 39), ("7", 59), ("28", 79))}
        self.pin = self.issue()
        self.path = review.path_for(self.root)
        self.form = dict(packet=self.pin, scope="demo", candidate="BTC-sma-50", reviewer="Учебный рецензент",
                         independent_human=True, decision="INSUFFICIENT", reason="Нет оценки цены исполнения",
                         checks={key: dict(result="UNCERTAIN", comment="Учебный пример") for key in review.CHECKS})

    def test_portable_decision_requires_matching_series_and_downloadable_exact_receipt(self):
        from lab_view import decision_evidence
        saved = review.record(self.root, self.pin, "demo", self.form)
        pins = ("demo", self.pin, saved["receipt"])
        with self.assertRaisesRegex(DataError, "VIEW_BINDING"):
            decision_evidence(self.root, {}, pins)
        reports = {saved["search"]: self.summary}
        entry = decision_evidence(self.root, reports, pins)
        self.assertEqual(sha(entry["entry"].encode()), pins[2])
        self.assertEqual(json.loads(entry["entry"])["reviewer"], self.form["reviewer"])
        self.assertEqual(entry["bars"], 39420)
        with self.assertRaises(DataError):
            decision_evidence(self.root, reports, ("demo", self.pin, "0" * 64))

    def issue(self, *args):
        body = encode(self.samples)
        self.summary["bootstrap"] = sha(body)
        digest = self.publish(*args)
        (self.root / "search" / self.packet["search"] / "bootstrap.json").write_bytes(body)
        return digest

    def inventory(self):
        return {p: (p.stat().st_mtime_ns, sha(p.read_bytes())) for p in self.root.rglob("*") if p.is_file()}

    def cli(self, action, *args, expected=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = review.main(["--root", str(self.root), action, "--scope", "demo", "--packet", self.pin, *args])
        self.assertEqual(code, expected, err.getvalue())
        self.assertFalse((out if expected else err).getvalue())
        return json.loads((err if expected else out).getvalue())

    def test_read_only_inspection_and_cli_receipt_roundtrip(self):
        original = self.inventory()
        with patch("dataset.read_dataset", side_effect=AssertionError("read prices")), \
                patch("review_packet.search", side_effect=AssertionError("ran search")):
            info = self.cli("inspect")
            self.assertEqual(info["status"], "PENDING_REVIEW")
            self.assertNotIn("decision", info)
            self.assertEqual(info["candidate"], "BTC-sma-50")
            self.assertEqual([r["period"] for r in info["evidence"]["neighbours"]], [38, 63])
            self.assertEqual(info["evidence"]["selected"]["late"], -0.1)
            self.assertEqual(self.inventory(), original)
            path = self.root / "draft.json"
            path.write_bytes(encode(self.form))
            saved = self.cli("record", "--review", str(path))
            self.assertEqual(saved["receipt"], sha(self.path.read_bytes()))
            self.assertEqual(saved["decision"], "INSUFFICIENT")
            self.assertIs(saved["disclosure_authorized"], False)
            self.assertIs(saved["holdout_read_by_this_decision"], False)
            before = self.inventory()
            self.assertEqual({p: before[p] for p in original}, original)
            with patch.object(review, "publish", side_effect=AssertionError("attempted overwrite")):
                self.assertEqual(review.record(self.root, self.pin, "demo", self.form), saved)
                checked = self.cli("verify", "--receipt", saved["receipt"])
                self.assertEqual(checked, dict(saved, status="VERIFIED"))
            self.assertEqual(self.inventory(), before)

    def test_human_attestation_and_all_five_checks_required(self):
        for change in (dict(independent_human=1), dict(reviewer=" "), dict(reason="bad\nline"),
                       dict(candidate="BTC-sma-38"), dict(packet="0" * 64), dict(scope="research"),
                       dict(checks={}), dict(disclosure_authorized=True), dict(decision="RECOMMEND"),
                       dict(decision="FROZEN"), dict(checks=dict(self.form["checks"], lean=True))):
            with self.subTest(keys=list(change)), self.assertRaises(DataError):
                review.record(self.root, self.pin, "demo", dict(self.form, **change))
        self.assertFalse(self.path.exists())
        for item in self.form["checks"].values():
            item["result"] = "PASS"
        self.form.update(decision="RECOMMEND", reason="Учебное заключение")
        result = review.record(self.root, self.pin, "demo", self.form)
        self.assertIs(result["disclosure_authorized"], False)
        self.assertEqual(self.cli("inspect")["status"], "PENDING_REVIEW")

    def test_cli_rejects_duplicate_keys_and_oversize_without_echoing_input(self):
        file = self.root / "draft.json"
        for data in (b" " * 65537, encode(self.form).replace(b'"reviewer":', b'"reviewer":"private","reviewer":')):
            file.write_bytes(data)
            response = self.cli("record", "--review", str(file), expected=3)
            self.assertNotIn("private", str(response))
            self.assertFalse(self.path.exists())

    def test_conflicting_writers_preserve_one_decision(self):
        barrier = Barrier(2, timeout=10)
        publish = review.publish

        def race(*args):
            barrier.wait()
            publish(*args)

        def submit(choice):
            form = dict(self.form, decision=choice)
            try:
                return review.record(self.root, self.pin, "demo", form)["decision"]
            except DataError as error:
                return str(error)

        with patch.object(review, "publish", race), ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(submit, ["REJECT", "INSUFFICIENT"]))
        winner = json.loads(self.path.read_bytes())
        self.assertCountEqual(replies, [winner["decision"], "REVIEW_CONFLICT"])
        self.assertEqual(submit(winner["decision"]), winner["decision"])

    def test_first_writer_checks_the_original_receipt_before_returning(self):
        publish = review.publish

        def replace_after_publish(*args):
            publish(*args)
            entry = json.loads(self.path.read_bytes())
            self.path.write_bytes(encode(dict(entry, recorded_utc="2001-01-01T00:00:00+00:00")))

        with patch.object(review, "publish", replace_after_publish), self.assertRaisesRegex(
                DataError, "DIGEST_MISMATCH"):
            review.record(self.root, self.pin, "demo", self.form)

    def test_demo_marker_blocks_research_on_record_and_verify(self):
        marker = self.root / "SYNTHETIC-DEMO.txt"
        marker.touch()
        form = dict(self.form, scope="research")
        with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            review.record(self.root, self.pin, "research", form)
        self.assertFalse(self.path.exists())
        marker.unlink()
        saved = review.record(self.root, self.pin, "research", form)
        marker.touch()
        with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            review.verify(self.root, self.pin, "research", saved["receipt"])

    def test_demo_source_blocks_relabelling_even_without_marker(self):
        self.summary["source"] = "DEMO · artificial"
        packet = self.issue()
        with self.assertRaisesRegex(DataError, "DECISION_SCOPE"):
            review.inspect(self.root, packet, "research")
        self.assertEqual(review.inspect(self.root, packet, "demo")["scope"], "demo")

    def test_reissued_packet_cannot_reselect_or_authorize(self):
        for change in (dict(status="NO_CANDIDATE"), dict(schema=True), dict(disclosure_authorized=True),
                       dict(independent_review="auto"), dict(eligible=self.packet["eligible"][::-1]),
                       dict(selected=candidates(self.summary)[1]), dict(selected=dict(self.packet["selected"], late=2))):
            with self.subTest(keys=list(change)), patch.dict(self.packet, change), self.assertRaises(DataError):
                review.inspect(self.root, self.issue(), "demo")
        with self.assertRaisesRegex(DataError, "DECISION_INVALID"):
            review.inspect(self.root, self.issue("packet.json", b'"schema": 1', b'"schema": 2, "schema": 1'), "demo")
        self.assertFalse(self.path.exists())

    def test_calendar_and_replay_must_be_complete_and_pinned(self):
        for obj, change in (
            (self.summary, dict(spec=dict(self.summary["spec"], min=20.0))),
            (self.summary, dict(windows=self.summary["windows"][1:])),
            (self.summary, dict(days=1095.0)),
            (self.check, dict(tolerance_usdt=.02)),
            (self.check, dict(first_error="2021-04-01")),
            (self.check, dict(replay="0" * 64)),
            (self.check["cases"][-1], dict(issues=["mismatch"])),
            (self.check["cases"][1]["rule"], dict(bps=10.0)),
        ):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(DataError):
                review.inspect(self.root, self.issue(), "demo")

    def test_recount_each_bootstrap_and_check_neighbour_evidence(self):
        for key, values in self.samples.items():
            for alternate in (values[:-1], values[:-1] + [True], values[:-1] + [1.0]):
                with self.subTest(key=key), patch.dict(self.samples, {key: alternate}), \
                        self.assertRaisesRegex(DataError, "REVIEW_BOOTSTRAP"):
                    review.inspect(self.root, self.issue(), "demo")
        row = next(r for r in self.summary["rows"] if r["id"] == "BTC-sma-38")
        for change in (dict(p=dict(row["p"], **{"7": .04})), dict(late=True), dict(windows=[2] * 6)):
            with self.subTest(change=change), patch.dict(row, change), self.assertRaises(DataError):
                review.inspect(self.root, self.issue(), "demo")

    def test_receipt_verification_cannot_repair_or_trust_local_rewrites(self):
        with self.assertRaisesRegex(DataError, "DECISION_COPY_FILE"):
            review.verify(self.root, self.pin, "demo", "0" * 64)
        self.assertFalse(self.path.parent.exists())
        saved = review.record(self.root, self.pin, "demo", self.form)
        entry = json.loads(self.path.read_bytes())
        for change in (dict(holdout_read_by_this_decision=0), dict(recorded_utc="2026-01-01"),
                       dict(evidence={}), dict(disclosure_authorized=True), dict(independent_human=False)):
            raw = encode(dict(entry, **change))
            self.path.write_bytes(raw)
            for digest in (saved["receipt"], sha(raw)):
                with self.subTest(change=change), self.assertRaises(DataError):
                    review.verify(self.root, self.pin, "demo", digest)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_verification_rereads_each_pinned_file(self):
        saved = review.record(self.root, self.pin, "demo", self.form)
        for path in self.root.rglob("*.json"):
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.subTest(path=path.name), self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                review.verify(self.root, self.pin, "demo", saved["receipt"])
            path.write_bytes(original)
