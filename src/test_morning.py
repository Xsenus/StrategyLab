"""Only synthetic inputs. The operator export and job times below are fixtures."""

from datetime import date
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import morning as m
from test_night import candles
from search import compact, replay, search
from vision import DataError, sha


class BenchmarkTests(unittest.TestCase):
    def test_all_short_execution_calendars_match_unrounded_returns(self):
        # Four decision days followed by a mark-only close. Include a late
        # first fill, an entirely blocked account and blocked exits.
        prices = [91.0, 100.125, 113.0, 70.0, 106.3, 83.0]
        for flags in product((False, True), repeat=4):
            tradable = [True, *flags, True]
            metrics, _, hold, base = replay(prices, [1] * 6, tradable, 1, 10)
            references = {}
            for targets in product((0, 1), repeat=4):
                with self.subTest(flags=flags, targets=targets):
                    _, ledger, _, returns = replay(prices, [*targets, 0, 0], tradable, 1, 10)
                    row = dict(symbol="BTC/USDT", hold=metrics["net_pct"], holdDD=metrics["max_dd_pct"],
                               edge=float((returns - base).mean() * 10_000))
                    trades = [dict(t, day=str(m.TEST + i * m.DAY)) for i, t in enumerate(ledger)
                              if t["action"] in ("BUY", "SELL", "BLOCKED")]
                    detail = dict(prices=prices[1:], trades=trades, hold=hold.round(4).tolist())
                    m.verify_benchmark(row, detail, references)
                    with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
                        m.verify_benchmark(dict(row, edge=row["edge"] + 0.001), detail, references)

    def test_variants_of_one_symbol_share_prices_and_first_possible_fill(self):
        row = dict(symbol="BTC/USDT", hold=0, holdDD=0, edge=0)
        detail = dict(prices=[100, 100, 100], trades=[], hold=[m.INITIAL] * 3)
        references = {}
        m.verify_benchmark(row, detail, references)
        other = dict(detail, prices=[100, 101, 100])
        m.verify_benchmark(dict(row, symbol="ETH/USDT"), other, references)
        with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
            m.verify_benchmark(row, other, references)
        metrics, _, hold, returns = replay([100.0] * 4, [1] * 4, [True] * 4, 1, 10)
        entered = dict(row, hold=metrics["net_pct"], holdDD=metrics["max_dd_pct"],
                       edge=float((-returns).mean() * 10_000))
        active = dict(detail, hold=hold.round(4).tolist())
        m.verify_benchmark(entered, active, {})
        with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
            m.verify_benchmark(entered, active, references)
        blocked = dict(day=str(m.TEST), action="BLOCKED", cash=m.INITIAL, quantity=0)
        with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
            m.verify_benchmark(entered, dict(active, trades=[blocked]), {})
        for action in ("BUY", "SELL"):
            trade = dict(day=str(m.TEST), action=action, cash=0, quantity=1)
            with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
                m.verify_benchmark(row, dict(detail, trades=[trade]), {})


class MorningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.day = date(2026, 12, 22)
        version = sha(b"synthetic")
        spec = dict(m.NIGHT, day=str(cls.day))
        with patch("search.read_dataset", return_value=candles()):
            key = search(cls.root, spec, version)
        cls.job = dict(
            id=m.night_id(cls.day), spec=spec, state="completed", attempts=1, progress=100,
            dataset=version, digest=key, variants=6, error=None,
            created="2026-12-21T19:00:00Z", updated="2026-12-21T19:02:00Z",
        )
        cls.folder = cls.root / "search" / key
        cls.state = cls.root / "state.json"

    def note(self, jobs):
        raw = compact(dict(test=True, jobs=jobs, unrelated="private-canary"))
        self.state.write_bytes(raw)
        result = m.generate(self.root, self.state, sha(raw), self.day, False)
        path = Path(result["report"])
        receipt = (path.parent / "receipt.json").read_bytes()
        self.assertNotIn(b"private-canary", receipt)
        self.assertEqual(sha(receipt), path.parent.name)
        note = json.loads(receipt)
        self.assertEqual(sha(path.read_bytes()), note["reportSha256"])
        return note, path.read_text(encoding="utf-8")

    def test_observe_verified_receipt_before_at_and_after_deadline(self):
        self.note([self.job])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        deadline = m.datetime.fromisoformat("2026-12-22T03:00:00+00:00")
        observed = []
        for delta in (-1, 0, 1):
            now = deadline + m.timedelta(microseconds=delta)
            with patch("morning.utc_clock", return_value=now):
                result = m.observe_receipt(self.root, run["receipt"])
            self.assertEqual(result["observedByDeadline"], delta <= 0)
            self.assertEqual(result["observedUtc"], now.isoformat())
            self.assertEqual(result["deadlineUtc"], deadline.isoformat())
            self.assertTrue(result["demo"])
            self.assertEqual(result["status"], "COMPLETE")
            observed.append(result)
        self.assertEqual(len({o["path"] for o in observed}), 3)
        for item in observed:
            raw = Path(item["path"]).read_bytes()
            self.assertEqual(sha(raw), item["sha256"])
            self.assertEqual(json.loads(raw)["receipt"], run["receipt"])
        self.assertEqual(run, m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False))

    def test_observation_preserves_absence_and_refuses_damage_or_clock_skew(self):
        self.note([])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        self.assertEqual(m.observe_receipt(self.root, run["receipt"])["status"], "absent")
        path = Path(run["report"])
        original = path.read_bytes()
        try:
            path.write_bytes(original + b"!")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                m.observe_receipt(self.root, run["receipt"])
        finally:
            path.write_bytes(original)
        self.note([self.job])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        with patch("morning.utc_clock", return_value=m.datetime.fromisoformat(self.job["created"])):
            with self.assertRaisesRegex(DataError, "MORNING_CLOCK"):
                m.observe_receipt(self.root, run["receipt"])

    def recorded(self, jobs, delta=0):
        self.note(jobs)
        digest = sha(self.state.read_bytes())
        run = m.generate(self.root, self.state, digest, self.day, False)
        when = m.datetime.fromisoformat("2026-12-22T03:00:00+00:00") + m.timedelta(microseconds=delta)
        with patch("morning.utc_clock", return_value=when):
            proof = m.observe_receipt(self.root, run["receipt"])
        return digest, run, proof

    def test_reject_loss_of_time_precision_before_publication(self):
        for field, stamp in (("created", "2026-12-21T19:00:00.1234561Z"),
                             ("updated", "2026-12-22T03:00:00.0000001Z"),
                             ("updated", "2026-12-22T10:00:00,000000001+07:00")):
            data = compact(dict(test=True, jobs=[dict(self.job, **{field: stamp})]))
            self.state.write_bytes(data)
            err = StringIO()
            with self.subTest(field=field, stamp=stamp), redirect_stderr(err), redirect_stdout(StringIO()), \
                    patch("morning.publish", side_effect=AssertionError("unexpected publication")):
                code = m.main(["--day", str(self.day), "--root", str(self.root),
                               "--state", str(self.state), "--sha256", sha(data), "--record-time"])
                self.assertEqual((code, err.getvalue().strip()), (2, "MORNING_CLOCK"))

    def test_zero_precision_padding_and_offset_preserve_instant(self):
        job = dict(self.job, created="2026-12-21T19:00:00.1234560Z",
                   updated="2026-12-22T10:00:00.000000000+07:00")
        digest, run, proof = self.recorded([job])
        note = m.stored_receipt(self.root, run["receipt"])
        self.assertEqual(note["job"]["created"], "2026-12-21T19:00:00.123456+00:00")
        check = m.verify_observation(self.root, self.state, digest, self.day, False, proof["sha256"])
        self.assertTrue(check["observation"]["observedByDeadline"])

    def test_verify_cli_is_read_only_and_preserves_deadlines(self):
        def inventory():
            return {p: (p.stat().st_mtime_ns, sha(p.read_bytes())) for p in self.root.rglob("*") if p.is_file()}

        for jobs, delta, expected in (([self.job], -1, 0), ([self.job], 0, 0), ([self.job], 1, 1),
                                      ([], 0, 1)):
            digest, run, proof = self.recorded(jobs, delta)
            before = inventory()
            out = StringIO()
            with patch("morning.publish", side_effect=AssertionError), \
                    patch("morning.utc_clock", side_effect=AssertionError), redirect_stdout(out):
                code = m.main(["--day", str(self.day), "--root", str(self.root),
                               "--state", str(self.state), "--sha256", digest,
                               "--verify-observation", proof["sha256"]])
            self.assertEqual(code, expected)
            result = json.loads(out.getvalue())
            self.assertIs(result["verified"], True)
            self.assertEqual(result["status"], run["status"])
            self.assertEqual(result["observation"]["observedByDeadline"], delta <= 0)
            self.assertEqual(result["observation"]["sha256"], proof["sha256"])
            self.assertEqual(inventory(), before)

    def test_changed_observation_with_new_hash_cannot_relabel_or_hide_delay(self):
        digest, run, proof = self.recorded([self.job], 1)
        original = json.loads(Path(proof["path"]).read_bytes())
        for changes in (dict(observedByDeadline=True), dict(observedByDeadline=0),
                        dict(deadlineUtc="2026-12-22T04:00:00+00:00"), dict(demo=False),
                        dict(receipt="0" * 64), dict(day="2026-12-23"), dict(status="absent"),
                        dict(observedUtc=self.job["created"]), dict(observedUtc="2026-12-22T03:00:01")):
            data = compact(dict(original, **changes))
            directory = Path(proof["path"]).parents[1] / sha(data)
            directory.mkdir()
            (directory / "observed.json").write_bytes(data)
            with self.subTest(changes=changes), self.assertRaises(DataError):
                m.verify_observation(self.root, self.state, digest, self.day, False, sha(data))
        # A new state file with the same job still needs its own pinned receipt.
        new = compact(dict(test=True, jobs=[self.job]))
        self.state.write_bytes(new)
        with self.assertRaisesRegex(DataError, "MORNING_RECEIPT"):
            m.verify_observation(self.root, self.state, sha(new), self.day, False, proof["sha256"])

    def test_night_link_requires_same_mode_and_exact_job(self):
        state = compact(dict(test=False, jobs=[self.job]))
        self.state.write_bytes(state)
        inputs = self.root, self.state, sha(state), self.day, True
        run = m.generate(*inputs)
        with patch("morning.utc_clock", return_value=m.datetime.fromisoformat(self.job["updated"])):
            proof = m.observe_receipt(self.root, run["receipt"])
        job = {k: v for k, v in self.job.items() if k not in ("progress", "error")}

        def verify(scope="demo", **changes):
            raw = compact(dict(schema=1, scope=scope, test=False, job=dict(job, **changes)))
            folder = self.root / "reports" / "night-evidence" / sha(raw)
            folder.mkdir(parents=True)
            (folder / "night.json").write_bytes(raw)
            return m.verify_observation(*inputs, proof["sha256"], sha(raw))

        self.assertIn("matchingNightJob", verify(created="2026-12-22T02:00:00+07:00"))
        self.assertIn("matchingNightJob", verify(updated="2026-12-22T02:02:00.0000000+07:00"))
        self.assertIn("matchingNightJob", verify(progress=100, error=None))
        with self.assertRaisesRegex(DataError, "MORNING_NIGHT_SCOPE"):
            verify(scope="observation")
        for change in (dict(attempts=True), dict(attempts=2), dict(variants=6.0), dict(id="other"),
                       dict(progress=1), dict(progress=100.0), dict(error="INTERRUPTED"),
                       dict(dataset="b" * 64), dict(digest="0" * 64), dict(state="cancelled"),
                       dict(spec=dict(job["spec"], step=True)), dict(updated=job["created"]),
                       dict(created="2026-12-21T19:00:00.0000001Z"),
                       dict(updated="2026-12-22T02:02:00.0000001+07:00")):
            with self.subTest(change=change), self.assertRaisesRegex(DataError, "MORNING_NIGHT_JOB"):
                verify(**change)

    def test_verify_does_not_restore_missing_or_damaged_inputs(self):
        digest, run, proof = self.recorded([self.job])
        report = Path(run["report"])
        for path in (self.state, report, report.with_name("receipt.json"), Path(proof["path"]),
                     self.folder / "summary.json", next(self.folder.glob("*-and-*.json"))):
            data = path.read_bytes()
            try:
                for damaged in (True, False):
                    if damaged:
                        path.write_bytes(data + b"!")
                    else:
                        path.unlink()
                    with redirect_stderr(StringIO()), self.subTest(path=path, damaged=damaged):
                        code = m.main(["--day", str(self.day), "--root", str(self.root),
                                       "--state", str(self.state), "--sha256", digest,
                                       "--verify-observation", proof["sha256"]])
                        self.assertEqual(code, 2)
                        self.assertEqual(path.exists(), damaged)
                        if damaged:
                            self.assertEqual(path.read_bytes(), data + b"!")
            finally:
                path.write_bytes(data)

    def test_snapshot_replay_preserves_receipt_and_does_not_consult_model(self):
        digest, run, proof = self.recorded([self.job], delta=1)
        version = self.job["dataset"]
        self.assertNotIn("verifiedSnapshot", run)
        out = StringIO()
        with patch("morning.read_dataset", return_value=candles()) as read, \
                patch("research._model", side_effect=AssertionError), \
                patch("morning.publish", side_effect=AssertionError), \
                patch("morning.utc_clock", side_effect=AssertionError), redirect_stdout(out):
            code = m.main(["--day", str(self.day), "--root", str(self.root),
                           "--state", str(self.state), "--sha256", digest,
                           "--verify-observation", proof["sha256"], "--snapshot-sha256", version])
        self.assertEqual(code, 1)
        read.assert_called_once_with(self.root.resolve(), version)
        result = json.loads(out.getvalue())
        self.assertEqual(result["receipt"], run["receipt"])
        self.assertEqual(result["verifiedSnapshot"], version)
        self.assertEqual(result["observation"]["sha256"], proof["sha256"])
        self.assertIs(result["observation"]["observedByDeadline"], False)
        self.assertNotIn("prices", out.getvalue())

    def test_snapshot_requires_completed_job_and_pinned_local_release(self):
        version = self.job["dataset"]
        for jobs, pin, error in (([], version, "MORNING_SNAPSHOT_JOB"),
                                 ([self.job], "a" * 64, "MORNING_SNAPSHOT_ID"),
                                 ([self.job], version, "MORNING_SNAPSHOT_INPUT")):
            raw = compact(dict(test=True, jobs=jobs))
            self.state.write_bytes(raw)
            out, errors = StringIO(), StringIO()
            with self.subTest(error=error), patch("morning.publish", side_effect=AssertionError), \
                    patch("morning.utc_clock", side_effect=AssertionError), \
                    redirect_stdout(out), redirect_stderr(errors):
                code = m.main(["--day", str(self.day), "--root", str(self.root), "--record-time",
                               "--state", str(self.state), "--sha256", sha(raw), "--snapshot-sha256", pin])
                self.assertEqual((code, out.getvalue(), errors.getvalue().strip()), (2, "", error))

    def test_snapshot_checks_first_tradable_bar_and_mark_only_price(self):
        digest, _, proof = self.recorded([self.job])
        args = self.root, self.state, digest, self.day, False
        for field in ("tradable", "close"):
            series = candles()
            for bars in series.values():
                if field == "tradable":
                    bars[-(m.STOP - m.TEST).days]["tradable"] = "false"
                else:
                    # Keep the new close strictly inside the candle's high/low.
                    bars[-1]["close"] = str(float(bars[-1]["close"]) + 0.25)
            with self.subTest(field=field), patch("morning.read_dataset", return_value=series), \
                    patch("morning.publish", side_effect=AssertionError):
                with self.assertRaisesRegex(DataError, "MORNING_SNAPSHOT_MISMATCH"):
                    m.generate(*args, snapshot=self.job["dataset"])
                with self.assertRaisesRegex(DataError, "MORNING_SNAPSHOT_MISMATCH"):
                    m.verify_observation(*args, proof["sha256"], snapshot=self.job["dataset"])

    def test_snapshot_replay_failure_never_falls_back_to_portable_check(self):
        digest, _, _ = self.recorded([self.job])
        for failure, code in ((ValueError("OHLC_RANGE"), "MORNING_SNAPSHOT_REPLAY"),
                              (DataError("AUDIT_SIGNAL_LEAK"), "AUDIT_SIGNAL_LEAK")):
            with self.subTest(code=code), patch("morning.read_dataset", return_value=candles()), \
                    patch("night_verifier.reconstruct", side_effect=failure), \
                    patch("morning.publish", side_effect=AssertionError), self.assertRaisesRegex(DataError, code):
                m.generate(self.root, self.state, digest, self.day, False, snapshot=self.job["dataset"])

    def test_snapshot_rejects_reissued_stress_result_after_portable_check(self):
        files = {path.name: path.read_bytes() for path in self.folder.glob("*.json")}
        report = json.loads(files["summary.json"])
        report["rows"][0]["stress"] += 1
        files["summary.json"] = compact(report)
        digest = sha(files["summary.json"])
        m.publish(self.folder.parent / digest, files)
        key, _, proof = self.recorded([dict(self.job, digest=digest)])
        with patch("morning.read_dataset", return_value=candles()), \
                self.assertRaisesRegex(DataError, "MORNING_SNAPSHOT_MISMATCH"):
            m.verify_observation(self.root, self.state, key, self.day, False, proof["sha256"],
                                 snapshot=self.job["dataset"])

    def test_calendar_replays_the_same_published_trades_and_rejects_reissued_stress(self):
        import morning_calendar

        files = {path.name: path.read_bytes() for path in self.folder.glob("*.json")}
        for changed in (False, True):
            job = self.job.copy()
            if changed:
                summary = json.loads(files["summary.json"])
                summary["rows"][0]["stress"] += 1
                files["summary.json"] = compact(summary)
                job["digest"] = sha(files["summary.json"])
                m.publish(self.folder.parent / job["digest"], files)
            digest, _, proof = self.recorded([job], delta=1)
            item = dict(day=str(self.day), state=self.state.name, stateSha256=digest, observation=proof["sha256"])
            raw = compact(dict(schema="morning-calendar-v2", scope="demo", firstDay=str(self.day),
                               observations=[item], snapshots={str(self.day): job["dataset"]}))
            path = self.root / "calendar.json"
            path.write_bytes(raw)
            with (patch("morning.read_dataset", return_value=candles()),
                  patch("research._model", side_effect=AssertionError),
                  patch("morning.publish", side_effect=AssertionError),
                  patch("morning.utc_clock", return_value=m.timestamp("2027-01-25T03:01:00Z"))):
                args = self.root, path, sha(raw), self.day
                if changed:
                    with self.assertRaisesRegex(DataError, f"MORNING_SNAPSHOT_MISMATCH@{self.day}"):
                        morning_calendar.review(*args)
                else:
                    report = morning_calendar.review(*args)
                    self.assertEqual(report["replay"], dict(days=1, variants=6, versions=1))
                    self.assertEqual(report["calendar"][0]["status"], "LATE")
                    self.assertEqual(report["calendar"][0]["checks"][0]["observation"], proof["sha256"])

    def test_exact_fees_links_and_stable_repeat(self):
        note, body = self.note([self.job])
        self.assertEqual((note, body), self.note([self.job]))
        self.assertTrue(note["demo"])
        self.assertEqual(note["status"], "COMPLETE")
        self.assertEqual(len(note["ideas"]), 6)
        for idea in note["ideas"]:
            name = idea["id"] + ".json"
            raw = (self.folder / name).read_bytes()
            self.assertIn(f"../../search/{self.job['digest']}/{name}", body)
            self.assertEqual(idea["digest"], sha(raw))
            fees = sum(m.Decimal(str(t["fee"])) for t in json.loads(raw)["trades"])
            self.assertEqual(m.Decimal(idea["simulatedFees"]), fees)
        self.assertEqual(note["paidCalls"], 0)

    def test_completed_summary_reconciles_accounts_even_after_rehash(self):
        # Force real fills in both arms. The periodic fixture can be all cash.
        series = candles()
        for bars in series.values():
            for i, bar in enumerate(bars):
                price = 1000 + (i % 200) ** 2
                bar.update(close=str(price), high=str(price + 1), low=str(price - 1))
        with patch("search.read_dataset", return_value=series):
            key = search(self.root, self.job["spec"], sha(b"synthetic fills"))
        folder = self.folder.parent / key
        original = json.loads((folder / "summary.json").read_bytes())
        job = dict(self.job, dataset=original["dataset"], digest=key)
        digest, _, proof = self.recorded([job])
        verified = m.verify_observation(self.root, self.state, digest, self.day, False, proof["sha256"])
        self.assertEqual(verified["status"], "COMPLETE")

        for arm in m.ARMS:
            row = next(r for r in original["rows"] if r["proposal"]["arm"] == arm and r["cycles"])
            name = row["id"] + ".json"
            for field in ("fee", "sell_fee", "quantity", "cash", "equity", "close", "curve"):
                with self.subTest(arm=arm, field=field):
                    detail = json.loads((folder / name).read_bytes())
                    action = "SELL" if field == "sell_fee" else "BUY"
                    trade = next(t for t in detail["trades"] if t["action"] == action)
                    if field == "curve":
                        detail["curve"][12] += 5
                    elif field == "sell_fee":
                        trade["fee"] *= 2
                    else:
                        trade[field] = 100 if field == "cash" else 0
                    data = compact(detail)
                    with patch.dict(row, hash=sha(data)):
                        summary = compact(original)
                    bad = sha(summary)
                    files = {path.name: path.read_bytes() for path in folder.glob("*.json")}
                    files.update({name: data, "summary.json": summary})
                    m.publish(folder.parent / bad, files)
                    raw = compact(dict(test=True, jobs=[dict(job, digest=bad)]))
                    self.state.write_bytes(raw)
                    inputs = self.root, self.state, sha(raw), self.day, False
                    with patch("morning.publish", side_effect=AssertionError("unexpected publication")):
                        with self.assertRaisesRegex(DataError, "MORNING_ACCOUNT"):
                            m.generate(*inputs)
                        with self.assertRaisesRegex(DataError, "MORNING_ACCOUNT"):
                            m.verify_observation(*inputs, proof["sha256"])

    def test_benchmark_and_edge_are_replayed_even_with_matching_arm_totals(self):
        digest, _, proof = self.recorded([self.job])
        self.assertEqual(m.verify_observation(self.root, self.state, digest, self.day, False,
                                             proof["sha256"])["status"], "COMPLETE")
        source = {p.name: p.read_bytes() for p in self.folder.glob("*.json")}
        for arm in m.ARMS:
            for field in ("hold", "holdDD", "points", "missing", "edge"):
                with self.subTest(arm=arm, field=field):
                    summary = json.loads(source["summary.json"])
                    group = [r for r in summary["rows"] if r["proposal"]["arm"] == arm]
                    row = group[0]
                    name = row["id"] + ".json"
                    detail = json.loads(source[name])
                    if field == "points":
                        detail["hold"][17] += 0.5
                    elif field == "missing":
                        del detail["hold"]
                    elif field == "edge":
                        row["edge"] += 2000
                        values = [r["edge"] for r in group]
                        summary["research"]["arms"][arm].update(
                            positive=sum(x > 0 for x in values), meanEdge=sum(values) / len(values))
                    else:
                        row[field] += 1
                    data = compact(detail)
                    row["hash"] = sha(data)
                    body = compact(summary)
                    bad = sha(body)
                    m.publish(self.folder.parent / bad, {**source, name: data, "summary.json": body})
                    raw = compact(dict(test=True, jobs=[dict(self.job, digest=bad)]))
                    self.state.write_bytes(raw)
                    inputs = self.root, self.state, sha(raw), self.day, False
                    with patch("morning.publish", side_effect=AssertionError("unexpected publication")):
                        with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
                            m.generate(*inputs)
                        with self.assertRaisesRegex(DataError, "MORNING_BENCHMARK"):
                            m.verify_observation(*inputs, proof["sha256"])

    def test_inconsistent_starting_capital_blocks_summary(self):
        summary = json.loads((self.folder / "summary.json").read_bytes())
        summary["capital"] += 1
        self.assert_rehashed_rejected(summary, "MORNING_ACCOUNT")

    def test_incomplete_costs_are_unknown(self):
        for status in ("failed", "cancelled", "queued", "running", "absent"):
            job = dict(self.job, state=status, digest=None, variants=0, progress=38)
            if status == "failed":
                job["error"] = "DISK_BUSY"
            note, body = self.note([] if status == "absent" else [job])
            self.assertEqual(note["status"], status)
            self.assertEqual(note["ideas"], [])
            self.assertIsNone(note["paidCalls"])
            self.assertNotIn("summary.json", body)
            if status == "failed":
                self.assertIn("DISK_BUSY", body)

    def test_synthetic_root_cannot_be_reported_as_live(self):
        state = compact(dict(test=False, jobs=[self.job]))
        self.state.write_bytes(state)
        marker = self.root / "SYNTHETIC-DEMO.txt"
        marker.write_text("Test data", encoding="ascii")
        try:
            result = m.generate(self.root, self.state, sha(state), self.day, False)
            path = Path(result["report"]).with_name("receipt.json")
            self.assertIs(json.loads(path.read_bytes())["demo"], True)
        finally:
            marker.unlink()

    def assert_rehashed_rejected(self, summary, code):
        raw = compact(summary)
        folder = self.folder.parent / sha(raw)
        folder.mkdir()
        (folder / "summary.json").write_bytes(raw)
        for row in summary["rows"]:
            name = row["id"] + ".json"
            (folder / name).write_bytes((self.folder / name).read_bytes())
        with self.assertRaisesRegex(DataError, code):
            self.note([dict(self.job, digest=sha(raw))])

    def test_proposal_belongs_to_the_requested_day_and_is_not_a_neighbor(self):
        summary = json.loads((self.folder / "summary.json").read_bytes())
        for arm in m.ARMS:
            row = next(r for r in summary["rows"] if r["proposal"]["arm"] == arm)
            for obj, change in ((row["proposal"], {"day": "2026-12-23"}),
                                (row, {"core": False}), (row, {"core": 1})):
                with self.subTest(arm=arm, change=change), patch.dict(obj, change):
                    self.assert_rehashed_rejected(summary, "MORNING_PROPOSAL")

    def test_rehashed_numeric_types_do_not_count_as_integer_totals(self):
        summary = json.loads((self.folder / "summary.json").read_bytes())
        group = summary["research"]["arms"]["baseline"]
        for obj, field in ((summary, "days"), (summary["research"], "budget"),
                           (group, "count"), (group, "positive"), (group, "investigate")):
            with self.subTest(field=field), patch.dict(obj, {field: float(obj[field])}):
                self.assert_rehashed_rejected(summary, "MORNING_(SERIES|BUDGET|ARM)")

    def test_fail_closed_job_and_state_binding(self):
        for change in (
            dict(id="other"), dict(dataset="b" * 64), dict(variants=True),
            dict(spec=dict(self.job["spec"], day="2026-12-23")),
            dict(created="2026-12-20T19:00:00Z"), dict(attempts=0),
        ):
            with self.subTest(change=change), self.assertRaises(DataError):
                self.note([dict(self.job, **change)])
        with self.assertRaisesRegex(DataError, "DUPLICATE_JOB"):
            self.note([self.job, self.job])
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            m.generate(self.root, self.state, "0" * 64, self.day, True)

    def test_corrupted_detail_blocks_before_export(self):
        summary = json.loads((self.folder / "summary.json").read_bytes())
        path = self.folder / (summary["rows"][0]["id"] + ".json")
        original = path.read_bytes()
        try:
            path.write_bytes(original + b" ")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                self.note([self.job])
        finally:
            path.write_bytes(original)

    def test_model_absent_and_forged_arm_totals(self):
        report = json.loads((self.folder / "summary.json").read_bytes())
        group = [r for r in report["rows"] if r["proposal"]["arm"] == "baseline"]
        report["rows"] = group
        report["research"]["model"] = False
        report["research"]["arms"]["researcher"] = dict(
            count=0, meanEdge=None, investigate=0, positive=0,
        )
        for offset in (0, 10):
            report["research"]["arms"]["baseline"]["meanEdge"] += offset
            raw = compact(report)
            key = sha(raw)
            folder = self.folder.parent / key
            folder.mkdir()
            (folder / "summary.json").write_bytes(raw)
            for row in group:
                name = row["id"] + ".json"
                (folder / name).write_bytes((self.folder / name).read_bytes())
            job = dict(self.job, variants=3, digest=key)
            if offset:
                with self.assertRaisesRegex(DataError, "MORNING_MEAN"):
                    self.note([job])
            else:
                note, body = self.note([job])
                self.assertEqual(note["status"], "CONTROL_ONLY")
                self.assertIn("3 из 6", body)

    def test_untrusted_reasons_are_plain_text(self):
        safe = m.safe_text("[open](file://example)\n<script>")
        self.assertNotIn("[open](", safe)
        self.assertNotIn("<script>", safe)
        self.assertNotIn("\n", safe)


if __name__ == "__main__":
    unittest.main()
