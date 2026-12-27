"""The patched UTC clock exercises the calendar only; it is never evidence of a pilot."""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import observation as obs
from vision import DAY, DataError


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.time = self.enterContext(patch.object(obs, "clock"))
        self.first = datetime(2026, 12, 20, 0, 20, tzinfo=UTC)
        self.time.return_value = self.first - DAY
        self.spec = obs.start(self.root, "synthetic")

    def move(self, days=0, minutes=0):
        self.time.return_value = self.first + days * DAY + timedelta(minutes=minutes)

    def test_optional_report_cutoff_is_the_verified_instant_outside_the_window_hash(self):
        self.move()
        obs.observe(self.root)
        plain = obs.report(self.root, first_30=True)
        self.assertNotIn("checked_utc", plain)
        for minutes in (1, 2):
            self.move(minutes=minutes)
            self.time.reset_mock()
            result = obs.report(self.root, first_30=True, include_checked=True)
            self.time.assert_called_once_with()
            self.assertEqual(result.pop("checked_utc"), self.time.return_value.isoformat())
            self.assertEqual(result, plain)

    def test_activation_retries_and_stale_clock(self):
        self.assertEqual(obs.start(self.root, "synthetic"), self.spec)
        with self.assertRaisesRegex(DataError, "OBS_SOURCE_LOCKED"):
            obs.start(self.root, "local")
        self.move(0, -1)
        with self.assertRaisesRegex(DataError, "OBS_TOO_EARLY"):
            obs.observe(self.root)
        self.move()
        one = obs.observe(self.root)
        self.assertTrue(all(r["target"] is None for r in one["rows"].values()))
        self.move(1)
        two = obs.observe(self.root)
        self.assertEqual(two["rows"]["SIM-A:hold"]["action"], "BUY")
        self.move(1, 200)
        with patch.object(obs, "inputs", side_effect=AssertionError("duplicate")):
            self.assertEqual(obs.observe(self.root), two)
        self.move()
        with self.assertRaisesRegex(DataError, "OBS_CLOCK"):
            obs.observe(self.root)

    def test_concurrent_commands_have_one_event(self):
        self.move()
        with ThreadPoolExecutor(max_workers=3) as pool:
            calls = list(pool.map(lambda _: obs.observe(self.root), range(3)))
        self.assertEqual(calls, [calls[0]] * 3)
        info = obs.report(self.root)
        self.assertEqual(info["calendar"][0]["attempts"], 1)
        self.assertEqual(info["timely_first_30"], 1)

    def test_unexpected_triggers_never_report_a_phantom_observation(self):
        self.move()
        obs.observe(self.root)
        self.move(1)
        before = obs.report(self.root)
        with closing(sqlite3.connect(self.root / "calendar.sqlite3")) as peer:
            for event in ("INSERT ON event", "UPDATE ON pilot"):
                peer.execute(f"CREATE TRIGGER skip BEFORE {event} BEGIN SELECT RAISE(IGNORE); END")
                with self.assertRaisesRegex(DataError, "OBS_SCHEMA"):
                    obs.start(self.root, "synthetic")
                with patch.object(obs, "inputs", side_effect=AssertionError("read before schema check")), \
                        self.assertRaisesRegex(DataError, "OBS_SCHEMA"):
                    obs.observe(self.root)
                self.assertEqual(obs.report(self.root), before)
                peer.execute("DROP TRIGGER skip")
        event = obs.observe(self.root)
        self.assertEqual((event["attempt"], event["rows"]["SIM-A:hold"]["action"]), (1, "BUY"))
        self.assertEqual(obs.observe(self.root), event)
        self.assertEqual(obs.report(self.root)["controls_to_date"]["SIM-A:hold"]["fills"], 1)

    def test_ignored_head_update_rolls_back_attempt_and_all_six_accounts(self):
        self.move()
        obs.observe(self.root)
        self.move(1)
        before = obs.report(self.root)
        guard = obs.check_journal_writes

        def interrupt(db, tables, code):
            guard(db, tables, code)
            # Simulate a suppressed write after the schema check, on this connection.
            db.execute("""CREATE TEMP TRIGGER skip BEFORE UPDATE ON main.pilot
                          BEGIN SELECT RAISE(IGNORE); END""")

        with patch.object(obs, "check_journal_writes", interrupt), self.assertRaisesRegex(DataError, "OBS_WRITE"):
            obs.observe(self.root)
        self.assertEqual(obs.report(self.root), before)
        self.assertEqual(obs.observe(self.root)["attempt"], 1)
        self.assertEqual(obs.report(self.root)["timely_first_30"], 2)

    def test_start_refuses_to_register_over_orphan_events(self):
        self.move()
        obs.observe(self.root)
        with obs.connection(self.root) as db:
            db.execute("DELETE FROM pilot")
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            obs.start(self.root, "synthetic")
        with obs.connection(self.root, read_only=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pilot").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM event").fetchone(), (1,))

    def test_cannot_retroactively_count_gap_or_execute_stale_target(self):
        self.move()
        obs.observe(self.root)
        self.move(2)
        after = obs.observe(self.root)["rows"]["SIM-A:hold"]
        self.assertEqual((after["action"], after["signal_day"], after["target"]), ("NONE", None, None))
        self.move(3)
        self.assertEqual(obs.observe(self.root)["rows"]["SIM-A:hold"]["action"], "BUY")
        self.move(5)
        held = obs.observe(self.root)["rows"]["SIM-A:hold"]
        self.assertEqual(held["action"], "NONE")
        self.assertGreater(float(held["quantity"]), 0)
        self.assertEqual(obs.report(self.root)["missing_first_30"], ["2026-12-21", "2026-12-24"])

    def test_retry_limit_late_input_and_zero_volume(self):
        self.move()
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")) as mock:
            for _ in range(4):
                self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
            self.assertEqual(mock.call_count, 3)
        self.move(1)
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            obs.observe(self.root)
        self.move(1, 161)
        late = obs.observe(self.root)
        self.assertEqual((late["timely"], late["attempt"]), (False, 2))
        self.move(2)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["tradable"] = False
        with patch.object(obs, "inputs", return_value=batch):
            self.assertEqual(obs.observe(self.root)["rows"]["SIM-A:hold"]["action"], "BLOCKED")
        info = obs.report(self.root)
        self.assertEqual(info["timely_first_30"], 1)
        self.assertEqual(info["late_first_30"], ["2026-12-21"])
        self.assertEqual(info["calendar"][0]["errors"], ["OBS_MISSING"] * 3)
        self.assertEqual(info["controls_to_date"]["SIM-A:hold"]["blocked"], 1)

    def test_revisions_and_bad_accounting_are_visible(self):
        self.move()
        obs.observe(self.root)
        self.move(1)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["closes"][0] = "999"
        with patch.object(obs, "inputs", return_value=batch):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_REVISION")
        original = obs.account

        def bad(*args):
            row = original(*args)
            return dict(row, cost="123") if args[0] else row

        with patch.object(obs, "account", side_effect=bad):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_BALANCE")
        self.assertEqual(obs.observe(self.root)["attempt"], 3)
        report = obs.report(self.root)
        self.assertEqual(report["calendar"][-1]["errors"], ["OBS_REVISION", "OBS_BALANCE"])
        self.assertEqual(report["controls_to_date"]["SIM-A:hold"]["fills"], 1)

    def test_bad_signal_never_becomes_a_cash_trade_after_retry(self):
        real = obs.account

        def change_decision(previous, bar, target, next_target):
            row = real(previous, bar, target, next_target)
            if previous is None and next_target == 0:
                row["next_target"] = 1
            return row

        self.move()
        with patch.object(obs, "account", side_effect=change_decision):
            rejected = obs.observe(self.root)
            self.assertEqual(rejected["status"], "OBS_SIGNAL")
            self.assertNotIn("rows", rejected)
            self.assertEqual(obs.report(self.root)["controls_to_date"], {})
        self.assertEqual(obs.observe(self.root)["attempt"], 2)
        self.move(1)
        result = obs.observe(self.root)
        self.assertEqual(obs.observe(self.root), result)
        review = obs.report(self.root, first_30=True)
        self.assertEqual(review["calendar"][0]["errors"], ["OBS_SIGNAL"])
        self.assertEqual(review["recovered_first_30"], [str(self.first.date())])
        for symbol in ("SIM-A", "SIM-B"):
            cash = review["controls_first_30"][symbol + ":cash"]
            self.assertEqual((cash["fills"], cash["long_signals"], cash["last"]["action"]), (0, 0, "NONE"))
            self.assertEqual(Fraction(cash["last"]["cash"]), Fraction(obs.INITIAL))
            self.assertEqual(review["controls_first_30"][symbol + ":hold"]["fills"], 1)

    def test_decisions_calendar_and_risk_checked_against_independent_inputs(self):
        self.move()
        previous = obs.observe(self.root)["rows"]
        self.move(1)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        snapshot = obs.encode([previous, batch])
        real = obs.account
        cases = [
            ("target", False, "OBS_SIGNAL"), ("target", None, "OBS_SIGNAL"),
            ("next_target", False, "OBS_SIGNAL"), ("next_target", 1, "OBS_SIGNAL"),
            ("signal_day", None, "OBS_SIGNAL"), ("day", "2026-01-02", "OBS_EXECUTION"),
            ("tradable", 1, "OBS_EXECUTION"), ("tradable", False, "OBS_EXECUTION"),
            ("peak", "12345", "OBS_BALANCE"), ("drawdown_pct", "42", "OBS_BALANCE"),
            ("cost", False, "OBS_BALANCE"), ("quantity", 0, "OBS_BALANCE"),
            ("mutate_previous", "12500", "OBS_BALANCE"), ("mutate_bar", "123", "OBS_EXECUTION"),
        ]
        for field, value, code in cases:
            previous, batch = json.loads(snapshot)

            def fault(old, bar, target, next_target):
                if target != 0 or next_target != 0:
                    return real(old, bar, target, next_target)
                if field == "mutate_previous":
                    old["cash"] = value
                elif field == "mutate_bar":
                    bar["close"] = value
                row = real(old, bar, target, next_target)
                if field in row:
                    row[field] = value
                return row

            with self.subTest(field=field, value=value), patch.object(obs, "account", side_effect=fault):
                with self.assertRaisesRegex(DataError, code):
                    obs.positions(previous, obs.clock().date(), batch)
                self.assertEqual(obs.encode([previous, batch]), snapshot)

    def test_replay_rejects_a_persistent_engine_error_in_a_matching_journal(self):
        self.move()
        event = obs.observe(self.root)
        real = obs.account

        def fault(*args):
            return dict(real(*args), drawdown_pct="42")

        for row in event["rows"].values():
            row["drawdown_pct"] = "42"
        with obs.connection(self.root) as db:
            raw = obs.encode(event)
            spec = db.execute("SELECT spec FROM pilot").fetchone()[0]
            digest = obs.sha(obs.sha(spec).encode() + raw)
            db.execute("UPDATE event SET payload=?, digest=?", (raw, digest))
            db.execute("UPDATE pilot SET head=?", (digest,))
        with patch.object(obs, "account", side_effect=fault):
            with self.assertRaisesRegex(DataError, "OBS_BALANCE"):
                obs.report(self.root, first_30=True)
        with self.assertRaisesRegex(DataError, "OBS_REPLAY"):
            obs.report(self.root)

    def test_pilot_fixed_window_29_timely_never_approves_synthetic(self):
        for index in range(31):
            self.move(index, 161 if index in (29, 30) else 160)
            self.assertEqual(obs.observe(self.root)["status"], "READY")
        result = obs.report(self.root)
        self.assertEqual(result["status"], "DEMO_ONLY")
        self.assertFalse(result["accepted"])
        self.assertEqual((len(result["calendar"]), result["due_days"]), (31, 30))
        self.assertEqual(result["timely_first_30"], 29)
        self.assertEqual(result["late_first_30"], ["2027-01-18"])
        self.assertEqual(len(result["controls_to_date"]), 6)
        for label in ("SIM-A", "SIM-B"):
            self.assertEqual(result["controls_to_date"][label + ":hold"]["fills"], 1)
            self.assertEqual(result["controls_to_date"][label + ":cash"]["fills"], 0)

    def test_first_30_stays_fixed_on_extension_but_checks_the_whole_journal(self):
        events = []
        for i in range(30):
            self.move(i, 161 if i == 28 else 160)
            if i == 3:
                with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
                    obs.observe(self.root)
            events.append(obs.observe(self.root))
        original = obs.report(self.root, first_30=True)
        self.assertEqual((original["status"], original["timely_first_30"]), ("DEMO_ONLY", 29))
        self.assertFalse(original["accepted"])
        self.assertEqual(original["recovered_first_30"], ["2026-12-23"])
        self.assertEqual(original["error_attempts_first_30"], 1)
        self.assertEqual(original["ready_first_30"], 30)
        self.assertEqual(original["last_report_date"], "2027-01-18")
        payload = {k: v for k, v in original.items() if k not in ("window_sha256", "head")}
        self.assertEqual(obs.sha(obs.encode(payload)), original["window_sha256"])
        self.assertEqual(len(original["controls_first_30"]), 6)
        for key, info in original["controls_first_30"].items():
            rows = [e["rows"][key] for e in events]
            self.assertEqual(info["last"], rows[-1])
            self.assertEqual(info["long_signals"], sum(r["next_target"] for r in rows))
            self.assertEqual(info["fills"], sum(r["action"] in ("BUY", "SELL") for r in rows))
            self.assertEqual(Fraction(info["max_drawdown_pct"]),
                             max(Fraction(r["drawdown_pct"]) for r in rows))
            self.assertEqual(Fraction(info["costs"]), sum(Fraction(r["cost"]) for r in rows))
            for name, part in (("costs_days_1_15", rows[:15]), ("costs_days_16_30", rows[15:])):
                self.assertEqual(Fraction(info[name]), sum(Fraction(r["cost"]) for r in part))
        self.move(30)
        obs.observe(self.root)
        before = (self.root / "calendar.sqlite3").read_bytes()
        current = obs.report(self.root, anchor=original["head"], first_30=True)
        self.assertEqual(before, (self.root / "calendar.sqlite3").read_bytes())
        self.assertNotEqual(current["head"], original["head"])
        self.assertEqual(current["verified_anchor"], original["head"])
        self.assertEqual(current["window_sha256"], original["window_sha256"])
        self.assertEqual(current["controls_first_30"], original["controls_first_30"])
        self.assertEqual(current["calendar"], original["calendar"])
        self.assertEqual(len(obs.report(self.root)["calendar"]), 31)
        with obs.connection(self.root) as db:
            db.execute("UPDATE event SET digest='bad' WHERE seq=(SELECT max(seq) FROM event)")
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            obs.report(self.root, first_30=True)

    def test_first_30_preserves_gaps_no_data_and_blocked_actions(self):
        self.move(1)
        empty = obs.report(self.root, first_30=True)
        self.assertEqual(empty["missing_first_30"], ["2026-12-20"])
        self.assertEqual(empty["controls_first_30"], {})
        self.assertEqual(empty["calendar"][1]["status"], "PENDING")
        obs.observe(self.root)
        self.move(2)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["tradable"] = False
        with patch.object(obs, "inputs", return_value=batch):
            obs.observe(self.root)
        self.move(4)
        obs.observe(self.root)
        info = obs.report(self.root, first_30=True)
        hold = info["controls_first_30"]["SIM-A:hold"]
        self.assertEqual((hold["blocked"], hold["fills"], hold["long_signals"]), (1, 0, 3))
        self.assertIsNone(hold["last"]["target"])
        self.assertEqual(info["missing_first_30"], ["2026-12-20", "2026-12-23"])
        self.assertEqual(info["status"], "IN_PROGRESS")
        self.assertNotIn("controls_to_date", info)
        self.assertNotIn("window_sha256", obs.report(self.root))
        with self.assertRaisesRegex(DataError, "OBS_ANCHOR"):
            obs.report(self.root, anchor="f" * 64, first_30=True)

    def test_execution_audit_keeps_errors_and_distinguishes_blocked_from_filled(self):
        self.move()
        obs.observe(self.root)
        initial = obs.report(self.root, execution_audit=True)
        self.assertIsNone(initial["execution"]["max_abs_difference"])
        self.assertEqual(initial["execution"]["orders"], [])
        self.move(1)
        batch = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        batch["SIM-A"]["tradable"] = False
        real = obs.account

        def bad_close(*args):
            row = real(*args)
            return dict(row, close="1") if row["action"] == "BUY" else row

        with patch.object(obs, "account", side_effect=bad_close):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_EXECUTION")
        with patch.object(obs, "inputs", return_value=batch):
            saved = obs.observe(self.root)
        self.move(3)  # No trade on a stale signal after a missing date.
        obs.observe(self.root)
        result = obs.report(self.root, execution_audit=True)
        self.assertEqual(result["report"], obs.report(self.root, first_30=True))
        self.assertFalse(result["report"]["accepted"])
        audit = result["execution"]
        self.assertEqual(audit["errors"], [
            dict(day="2026-12-21", attempt=1, status="OBS_EXECUTION")])
        self.assertEqual(audit["max_abs_difference"], "0")
        orders = {r["control"]: r for r in audit["orders"]}
        self.assertEqual(len(orders), len(audit["orders"]))
        totals = result["report"]["controls_first_30"].values()
        self.assertEqual(audit["compared"], sum(r["fills"] for r in totals))
        self.assertEqual(audit["blocked"], len(orders) - audit["compared"])
        for symbol in ("SIM-A", "SIM-B"):
            key = symbol + ":hold"
            row = orders[key]
            self.assertEqual((row["day"], row["candle"], row["signal_day"]),
                             ("2026-12-21", "2026-12-20", "2026-12-19"))
            self.assertEqual(row["expected_close"], batch[symbol]["closes"][-1])
            self.assertEqual(row["action"], saved["rows"][key]["action"])
        blocked, filled = orders["SIM-A:hold"], orders["SIM-B:hold"]
        self.assertEqual((blocked["action"], blocked["simulated_close"], blocked["difference"]),
                         ("BLOCKED", None, None))
        self.assertEqual((filled["action"], filled["simulated_close"], filled["difference"]),
                         ("BUY", filled["expected_close"], "0"))

    def test_execution_audit_cutoff_leaves_window_and_evidence_unchanged(self):
        self.move(28)
        obs.observe(self.root)
        self.move(29)
        obs.observe(self.root)
        plain = obs.report(self.root, execution_audit=True)
        head = plain["report"]["head"]
        anchored = obs.report(self.root, anchor=head, execution_audit=True)
        self.assertNotIn("checked_utc", anchored["report"])
        self.assertEqual(anchored["report"]["window_sha256"], plain["report"]["window_sha256"])
        self.move(30)
        self.time.reset_mock()
        checked = obs.report(self.root, anchor=head, execution_audit=True, include_checked=True)
        self.time.assert_called_once_with()
        self.assertEqual(checked["report"].pop("checked_utc"), self.time.return_value.isoformat())
        self.assertEqual(checked["report"]["verified_anchor"], head)
        self.assertEqual(checked, anchored)

    def test_execution_audit_is_fixed_to_first_30_and_checks_the_full_chain(self):
        self.move(28)
        obs.observe(self.root)
        self.move(29)
        obs.observe(self.root)
        first = obs.report(self.root, execution_audit=True)
        self.move(30)
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            obs.observe(self.root)
        obs.observe(self.root)
        second = obs.report(self.root, anchor=first["report"]["head"], execution_audit=True)
        self.assertEqual(first["execution"], second["execution"])
        self.assertEqual(first["report"]["window_sha256"], second["report"]["window_sha256"])
        self.assertNotEqual(first["report"]["head"], second["report"]["head"])
        with self.assertRaisesRegex(DataError, "OBS_ANCHOR"):
            obs.report(self.root, anchor="f" * 64, execution_audit=True)
        with obs.connection(self.root) as db:
            db.execute("UPDATE event SET digest=? WHERE seq=4", ("0" * 64,))
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            obs.report(self.root, execution_audit=True)

    def test_first_30_does_not_borrow_a_balance_from_day_31(self):
        self.move(29)
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            obs.observe(self.root)
        self.move(30)
        obs.observe(self.root)
        window = obs.report(self.root, first_30=True)
        self.assertEqual(window["status"], "TIMING_FAILED")
        self.assertEqual(window["controls_first_30"], {})
        self.assertEqual((window["ready_first_30"], window["error_attempts_first_30"]), (0, 1))
        self.assertEqual(len(window["missing_first_30"]), 30)
        self.assertEqual(window["calendar"][-1]["status"], "OBS_MISSING")
        self.assertEqual(len(obs.report(self.root)["controls_to_date"]), 6)

    def test_missing_deadlines_and_deleted_tail(self):
        self.move(29, 160)
        current = obs.report(self.root)
        self.assertEqual(current["status"], "TIMING_FAILED")
        self.assertEqual(len(current["missing_first_30"]), 29)
        self.assertEqual(current["calendar"][-1]["status"], "PENDING")
        self.time.return_value += timedelta(microseconds=1)
        missing = obs.report(self.root)
        self.assertEqual((missing["status"], len(missing["missing_first_30"])), ("TIMING_FAILED", 30))
        obs.observe(self.root)
        with closing(sqlite3.connect(self.root / "calendar.sqlite3")) as db, db:
            db.execute("DELETE FROM event")
        with self.assertRaisesRegex(DataError, "OBS_CHAIN"):
            obs.report(self.root)

    def test_clock_rollover_does_not_consume_attempt(self):
        self.time.side_effect = [self.first, self.first + DAY]
        with self.assertRaisesRegex(DataError, "OBS_CLOCK"):
            obs.observe(self.root)
        self.time.side_effect = None
        self.move(1)
        self.assertEqual(obs.report(self.root)["missing_first_30"], ["2026-12-20"])

    def test_hash_consistent_30_empty_days_are_not_successes(self):
        with obs.connection(self.root) as db:
            digest = db.execute("SELECT head FROM pilot").fetchone()[0]
            for index in range(30):
                self.move(index)
                now = obs.clock()
                raw = obs.encode(dict(
                    attempt=1, mode="DEMO", source="synthetic", recorded=now.isoformat(),
                    candle=str(now.date() - DAY), timely=True, status="READY", rows={}, batch={},
                ))
                digest = obs.sha(digest.encode() + raw)
                db.execute("INSERT INTO event VALUES(?,?,?)", (index + 1, raw, digest))
            db.execute("UPDATE pilot SET head=?", (digest,))
        with self.assertRaisesRegex(DataError, "OBS_BATCH"):
            obs.report(self.root)

    def test_invalid_inputs_cannot_be_committed_as_ready(self):
        self.move()
        with patch.object(obs, "inputs", return_value={}):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_BATCH")
        with patch.object(obs, "positions", return_value={}):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_REPLAY")
        self.assertEqual(obs.report(self.root)["timely_first_30"], 0)
        self.assertEqual(len(obs.observe(self.root)["rows"]), 6)

    def test_restore_checks_rows_and_types_even_with_updated_digest(self):
        self.move()
        original = obs.observe(self.root)
        for rows in ({}, dict(original["rows"], extra={}),
                     {k: dict(v, tradable=1) for k, v in original["rows"].items()}):
            with obs.connection(self.root) as db:
                raw = obs.encode(dict(original, rows=rows))
                digest = obs.sha(obs.sha(obs.encode(self.spec)).encode() + raw)
                db.execute("UPDATE event SET payload=?, digest=?", (raw, digest))
                db.execute("UPDATE pilot SET head=?", (digest,))
            with self.assertRaisesRegex(DataError, "OBS_REPLAY"):
                obs.report(self.root)

    def test_report_anchor_accepts_only_a_verified_prefix(self):
        registration = obs.report(self.root)["head"]
        self.move()
        obs.observe(self.root)
        first = obs.report(self.root)["head"]
        self.move(1)
        obs.observe(self.root)
        latest = obs.report(self.root)["head"]
        for anchor in (registration, first, latest):
            with self.subTest(anchor=anchor):
                result = obs.report(self.root, anchor=anchor)
                self.assertEqual((result["verified_anchor"], result["head"]), (anchor, latest))
                detail = obs.report(self.root, self.first.date(), anchor)
                self.assertEqual(detail["verified_anchor"], anchor)
        # A self-consistent shortened copy passes ordinary integrity checks.
        with obs.connection(self.root) as db:
            db.execute("DELETE FROM event WHERE seq=2")
            db.execute("UPDATE pilot SET head=?", (first,))
        self.assertEqual(obs.report(self.root)["head"], first)
        with self.assertRaisesRegex(DataError, "OBS_ANCHOR"):
            obs.report(self.root, anchor=latest)
        with self.assertRaisesRegex(DataError, "INVALID_ID"):
            obs.report(self.root, anchor="bad")

    def test_report_is_a_read_only_snapshot_while_writer_is_pending(self):
        self.move()
        obs.observe(self.root)
        original = obs.report(self.root)
        with obs.connection(self.root) as writer:
            writer.execute("UPDATE pilot SET head='pending'")
            self.assertEqual(obs.report(self.root), original)
            writer.rollback()
        with obs.connection(self.root, read_only=True) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE pilot SET head='forbidden'")
        self.assertEqual(obs.report(self.root), original)

    def test_rehashed_events_require_exact_attempt_clock_and_status(self):
        self.move(0, 160)
        original = obs.observe(self.root)
        self.move(1)
        for change in (dict(attempt=True), dict(attempt=1.0), dict(extra=1),
                       dict(status="PENDING"), dict(status="OBS_INPUT"),
                       dict(recorded="2026-12-20T03:00:00.0000001+00:00"),
                       dict(recorded="2026-12-20T03:00:00"), dict(recorded=None)):
            self.check_corrupt_event(obs.encode(dict(original, **change)), "OBS_(CLOCK|EVENT)")
        raw = obs.encode(original)
        for name in ("attempt", "timely", "tradable"):
            field = f'"{name}":'.encode()
            self.check_corrupt_event(raw.replace(field, field + b' null, ' + field, 1), "OBS_EVENT")

    def check_corrupt_event(self, raw, code):
        with obs.connection(self.root) as db:
            digest = obs.sha(obs.sha(obs.encode(self.spec)).encode() + raw)
            db.execute("UPDATE event SET payload=?, digest=?", (raw, digest))
            db.execute("UPDATE pilot SET head=?", (digest,))
        with self.assertRaisesRegex(DataError, code):
            obs.report(self.root)

    def test_error_events_cannot_impersonate_calendar_states(self):
        self.move()
        with patch.object(obs, "inputs", side_effect=DataError("PENDING")):
            event = obs.observe(self.root)
        self.assertEqual(event["status"], "OBS_INPUT")
        self.move(1)
        self.assertEqual(obs.report(self.root)["missing_first_30"], ["2026-12-20"])
        for status in ("PENDING", "MISSING_RUN", "DEMO_ONLY", None):
            self.check_corrupt_event(obs.encode(dict(event, status=status)), "OBS_EVENT")

    def test_registration_is_unambiguous_even_if_head_is_recomputed(self):
        raw = obs.encode(self.spec)
        for body in (raw.replace(b'"bps": 10', b'"bps": 10.0'),
                     raw.replace(b'"schema": 1', b'"schema": 0, "schema": 1'),
                     obs.encode(dict(self.spec, extra=True)),
                     obs.encode(dict(self.spec, started="2026-12-19T07:20:00+07:00"))):
            with obs.connection(self.root) as db:
                db.execute("UPDATE pilot SET spec=?, head=?", (body, obs.sha(body)))
            with self.assertRaisesRegex(DataError, "OBS_(CLOCK|SPEC)"):
                obs.report(self.root)

    def test_publication_time_is_exact_and_requires_an_offset(self):
        for value in ("2026-12-20T00:20:00Z", "2026-12-20T00:20+00:00",
                      "2026-12-19T20:20:00-04:00", "2026-12-20T05:50:00.0000000+0530"):
            with self.subTest(value=value):
                self.assertEqual(obs.publication_time(value), self.first)
        for value in ("2026-12-20T00:20:00", "2026-12-20T00:20:00-00:00:00.000001",
                      "2026-12-20T00:20:00+24", "2026-12-20T01:20:00+0060",
                      "2026-12-20T00:20:00.0000001Z", "2026-12-32T00:20:00Z", None):
            with self.subTest(value=value), self.assertRaisesRegex(DataError, "OBS_AVAILABILITY"):
                obs.publication_time(value)

    def test_complete_source_profiles(self):
        self.move()
        valid = obs.inputs(self.root, "synthetic", self.first.date(), obs.clock())
        for invalid in (
            dict(closes=["1"] * 19), dict(closes=["3"] * 21), dict(closes=["nan"] * 20),
            dict(closes=["0"] * 20), dict(tradable=1), dict(snapshot="a" * 64),
        ):
            batch = json.loads(json.dumps(valid))
            batch["SIM-A"].update(invalid)
            with self.assertRaises(DataError):
                obs.validate_batch("synthetic", obs.clock(), batch)
        local = {s + "/USDT": dict(valid["SIM-A"], snapshot=str(i) * 64,
                                    available_utc=self.first.isoformat())
                 for i, s in enumerate(obs.PAIRS)}
        self.assertEqual(len(obs.validate_batch("local", self.first, local)), 6)
        for name in ("snapshot", "available_utc", "tradable", "closes"):
            batch = json.loads(json.dumps(local))
            del batch["BTC/USDT"][name]
            with self.assertRaises(DataError):
                obs.validate_batch("local", self.first, batch)
        for invalid in (dict(snapshot=None), dict(snapshot="1" * 64),
                        dict(available_utc="2026-12-20T00:20:00-00:00:00.500000"),
                        dict(available_utc="bad"), dict(available_utc=(self.first + DAY).isoformat())):
            batch = json.loads(json.dumps(local))
            batch["BTC/USDT"].update(invalid)
            with self.assertRaises(DataError):
                obs.validate_batch("local", self.first, batch)

    def test_open_day_is_pending_while_a_timely_retry_is_possible(self):
        self.move(0, -1)
        self.assertEqual(obs.report(self.root)["calendar"], [])
        self.move()
        self.assertEqual(obs.report(self.root)["calendar"][0]["status"], "PENDING")
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            for attempt in (1, 2):
                obs.observe(self.root)
                pending = obs.report(self.root)
                self.assertEqual(pending["missing_first_30"], [])
                self.assertEqual(pending["calendar"][0]["status"], "PENDING")
                self.assertEqual(pending["calendar"][0]["errors"], ["OBS_MISSING"] * attempt)
            obs.observe(self.root)
        failed = obs.report(self.root)
        self.assertEqual(failed["missing_first_30"], ["2026-12-20"])
        self.assertEqual(failed["calendar"][0]["status"], "OBS_MISSING")

    def test_local_snapshot_id_cannot_be_reused_across_dates_even_on_another_pair(self):
        root = self.root / "local"
        obs.start(root, "local")

        def batch(index):
            self.move(index)
            return {symbol + "/USDT": dict(closes=["10"] * 20, tradable=True,
                                            available_utc=self.time.return_value.isoformat(),
                                            snapshot=obs.sha(f"{symbol}-{index}".encode()))
                    for symbol in obs.PAIRS}

        first = batch(0)
        with patch.object(obs, "inputs", return_value=first):
            self.assertEqual(obs.observe(root)["status"], "READY")
        old = first["BTC/USDT"]["snapshot"]
        for symbol in ("BTC/USDT", "ETH/USDT"):
            stale = batch(29)
            stale[symbol]["snapshot"] = old
            with patch.object(obs, "inputs", return_value=stale):
                self.assertEqual(obs.observe(root)["status"], "OBS_SNAPSHOT")
        with patch.object(obs, "inputs", return_value=batch(29)):
            self.assertEqual(obs.observe(root)["status"], "READY")
        verified = obs.report(root, first_30=True)
        self.assertEqual(verified["timely_first_30"], 2)
        self.assertEqual(verified["calendar"][-1]["errors"], ["OBS_SNAPSHOT"] * 2)

        # Replay checks even an internally consistent continuation past day 30.
        with patch.object(obs, "inputs", return_value=batch(30)):
            later = obs.observe(root)
        later["batch"]["ETH/USDT"]["snapshot"] = old
        payload = obs.encode(later)
        head = obs.sha(verified["head"].encode() + payload)
        with obs.connection(root) as db:
            db.execute("UPDATE event SET payload=?, digest=? WHERE seq=5", (payload, head))
            db.execute("UPDATE pilot SET head=? WHERE id=1", (head,))
        with self.assertRaisesRegex(DataError, "OBS_SNAPSHOT"):
            obs.report(root, first_30=True, anchor=head)

    def test_deadline_is_inclusive_for_both_report_and_observe(self):
        for i in range(28):
            self.move(i)
            obs.observe(self.root)
        self.move(29, 160)
        pending = obs.report(self.root)
        self.assertEqual(pending["status"], "IN_PROGRESS")
        self.assertEqual(pending["calendar"][-1]["status"], "PENDING")
        self.assertEqual(pending["missing_first_30"], ["2027-01-17"])
        self.time.return_value += timedelta(microseconds=1)
        missed = obs.report(self.root)
        self.assertEqual(missed["status"], "TIMING_FAILED")
        self.assertEqual(missed["calendar"][-1]["status"], "MISSING_RUN")
        self.assertEqual(missed["missing_first_30"], ["2027-01-17", "2027-01-18"])
        self.move(29, 160)
        self.assertTrue(obs.observe(self.root)["timely"])
        self.assertEqual(obs.report(self.root)["status"], "DEMO_ONLY")
