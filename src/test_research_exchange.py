"""Cross-platform tests of the research queue wire protocol on artificial bars."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import agents_lab
from grid_exchange import HEADER, MAX_FRAME
from night_verifier import rebuild, receipt
from research import candidate_pool
from research_exchange import MAX_CALL, Plan, Receiver, Task
from search import compact, search
from test_night import candles
from test_night_verifier import SPEC, VERSION
from vision import DataError, sha


def packet(kind, data):
    return HEADER.pack(kind, len(data)) + data


def metric(idea, **extra):
    return dict(idea, edge=0, stress=0, late=0, dd=0, holdDD=0, cycles=0, **extra)


class ResearchExchange(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.previous = ["BTC-sma-and-momentum-5"]

    def simulate(self, plan, verifying):
        replies = []
        progress = []

        def reply(index, data):
            self.assertEqual(len(replies) + 1, index)
            replies.append(json.loads(data))

        receiver = Receiver(plan, verifying, agents_lab, reply, progress.append)
        task = Task(candles(), plan.enabled, lambda: replies[-1])

        def send(kind, raw):
            message = packet(kind, raw)
            for i in range(0, len(message), 193):
                receiver.feed(message[i:i + 193])

        with patch("research_exchange.frame", side_effect=send):
            if verifying:
                send(b"V", rebuild(task.series, SPEC, self.previous, VERSION, model_factory=task.model))
            else:
                search(None, SPEC, VERSION, task.progress, self.previous, research_task=task)
        receiver.complete()
        self.assertEqual(len(replies), 7 if plan.enabled else 0)
        self.assertEqual(progress, [n for tag, n in plan.sequence(verifying) if tag == b"P"])
        return receiver

    def test_fragmented_worker_and_independent_replay_agree_before_first_write(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                plan = Plan(SPEC, VERSION, self.previous, enabled)
                primary = self.simulate(plan, False)
                verifier = self.simulate(plan, True)
                root = self.home / str(enabled)
                report, details = primary.result
                self.assertEqual(verifier.result, receipt(report, details))
                # Valid receipt with a different call transcript, stale receipt,
                # extra byte or a lost verifier must all fail before writing.
                for field, change in (
                    ("calls", verifier.calls + [("unexpected", "")]),
                    ("result", verifier.result + b"\n"), ("buffer", b"x"), ("result", None),
                ):
                    with patch.object(verifier, field, change), self.assertRaises(DataError):
                        plan.publish(root, primary, verifier)
                with self.assertRaises(DataError):
                    plan.publish(root, primary, primary)
                self.assertFalse(root.exists())
                digest = plan.publish(root, primary, verifier)
                target = root / "search" / digest
                summary = (target / "summary.json").read_bytes()
                self.assertEqual(sha(summary), digest)
                data = json.loads(summary)
                self.assertEqual(len(data.pop("fingerprint")), 64)
                self.assertEqual(data, report)
                self.assertEqual(len(details), 6 if enabled else 3)
                for name, raw in details.items():
                    self.assertEqual((target / name).read_bytes(), raw)

    def test_reject_incomplete_duplicate_oversize_and_wrong_role_frames(self):
        plan = Plan(SPEC, VERSION, self.previous, False)
        ok = packet(b"V", b"receipt")
        for raw in (ok[:-1], ok + b"?", ok + ok, packet(b"R", b"{}"), packet(b"P", b"95"),
                    packet(b"V", b"x" * (MAX_CALL + 1)), HEADER.pack(b"V", 0), HEADER.pack(b"V", MAX_FRAME + 1)):
            receiver = Receiver(plan, True, None, None, None)
            with self.assertRaises(DataError):
                receiver.feed(raw)
                receiver.complete()

    def test_no_model_call_for_changed_calibration_or_extra_data(self):
        model = Mock()
        plan = Plan(SPEC, VERSION, self.previous, True)
        pool = sha(compact(list(plan.available.values())))
        rows = [metric(idea) for idea in plan.calibration]
        for key, training in (("x", rows), (pool, rows[:-1]), (pool, rows[::-1])):
            with self.assertRaises(DataError):
                Receiver(plan, True, model, None, None).feed(packet(b"A", compact([key, training])))
        for field in (dict(prices=[]), dict(path="../x"), dict(edge="x"), dict(cycles=True), dict(period=0)):
            with self.assertRaises(DataError):
                changed = [dict(rows[0], **field), *rows[1:]]
                Receiver(plan, True, model, None, None).feed(packet(b"A", compact([pool, changed])))
        self.assertEqual(model.mock_calls, [])

    def test_critique_must_match_next_proposal_and_diagnostic_window(self):
        plan = Plan(SPEC, VERSION, self.previous, True)
        model = Mock(wraps=agents_lab)
        proposal = [sha(compact(list(plan.available.values()))), [metric(idea) for idea in plan.calibration]]
        for extra, days, index in ((dict(secret=1), 366, 0), ({}, 365, 0), ({}, 366, 1)):
            receiver = Receiver(plan, True, model, lambda *args: None, None)
            receiver.feed(packet(b"A", compact(proposal)))
            row = metric(plan.available[receiver.ids[index]], net=0, **extra)
            with self.assertRaises(DataError):
                receiver.feed(packet(b"C", compact([row, [0] * days])))
        model.critique.assert_not_called()

    def test_reject_changed_spec_previous_and_exhausted_pool(self):
        for spec, previous in ((dict(SPEC, mode="explore"), []), (SPEC, ["../x"]),
                               (dict(SPEC, min=5.0), []), (SPEC, {})):
            with self.assertRaises(DataError):
                Plan(spec, VERSION, previous, False)
        with self.assertRaisesRegex(DataError, "POOL_EXHAUSTED"):
            Plan(SPEC, VERSION, [r["id"] for r in candidate_pool()][:-5], True)

    def test_host_derives_paths_and_rejects_malformed_details(self):
        plan = Plan(SPEC, VERSION, self.previous, False)
        primary = self.simulate(plan, False)
        report, details = primary.result
        texts = [details[row["id"] + ".json"].decode() for row in report["rows"]]
        for fields in (dict(id="../outside"), dict(hash="0" * 64), dict(id=report["rows"][1]["id"])):
            changed = deepcopy(report)
            changed["rows"][0].update(fields)
            with self.assertRaises(DataError):
                primary.report(changed, texts)
        detail = json.loads(texts[0])
        del detail["trades"]
        texts[0] = compact(detail).decode()
        report["rows"][0]["hash"] = sha(texts[0].encode())
        with self.assertRaises(DataError):
            primary.report(report, texts)
        self.assertEqual(list(self.home.iterdir()), [])
