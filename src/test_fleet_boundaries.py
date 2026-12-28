"""Offline regression checks for leader selection and the last paper batch."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fleet_paper as paper
from test_fleet_paper import ASSETS, STUDY, pack, report


class FleetBoundaries(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "fleet" / "paper" / STUDY
        self.study = report()
        self.enterContext(patch.object(paper.fleet, "read", return_value=self.study))
        self.poll = self.enterContext(patch.object(paper.quotes, "poll"))
        self.ticker = self.enterContext(patch.object(paper.quotes, "ticker"))
        self.ticker.return_value = dict.fromkeys(ASSETS, 10000)
        self.enterContext(patch.object(paper.time, "sleep", side_effect=AssertionError("sleep")))

    def poll_once(self, batch, **kwargs):
        self.poll.return_value = batch
        return paper.run(self.root, STUDY, **kwargs)

    def verify_terminal(self, result, steps):
        self.assertEqual(result["error"], "PAPER_LIMIT")
        self.assertEqual(result["retryAt"], 0)
        self.assertEqual(json.loads((self.folder / "status.json").read_bytes()), result)
        self.assertEqual(result["session"]["steps"], steps)
        engine = paper.Paper(self.folder, STUDY, self.study)
        engine.restore(paper.pointer(self.folder))
        self.assertEqual(engine.view(), result["session"])

    def test_exact_limit_commits_final_batch_before_ticker_failure(self):
        with patch.object(paper, "MAX_STEPS", 4):
            self.poll_once(pack(0, paper.WARMUP))
            self.poll_once(pack(2, 2))
            self.ticker.reset_mock()
            self.ticker.side_effect = paper.quotes.QuoteError("FLEET_RATE_LIMIT", retry_after=90)
            final = self.poll_once(pack(4, 2))
            self.verify_terminal(final, 4)
            self.ticker.assert_not_called()
            self.assertFalse((self.folder.parent / "rate-limit").exists())
            self.poll.reset_mock()
            resume = paper.run(self.root, STUDY, watch=True)
            self.assertEqual(resume["session"], final["session"])
            self.poll.assert_not_called()

    def test_watch_exits_on_last_step_without_waiting_for_another_tick(self):
        with patch.object(paper, "MAX_STEPS", 1):
            self.poll_once(pack(0, paper.WARMUP))
            self.ticker.reset_mock()
            self.verify_terminal(self.poll_once(pack(1, 1), watch=True), 1)
            self.ticker.assert_not_called()

    def test_overshoot_after_restore_keeps_previous_chain_and_allows_fresh_start(self):
        with patch.object(paper, "MAX_STEPS", 4):
            self.poll_once(pack(0, paper.WARMUP))
            active = self.poll_once(pack(3, 3))
            self.assertIsNone(active["error"])
            previous = active["session"]
            files = sorted((self.folder / "events").iterdir())
            self.ticker.reset_mock()
            for watch in (True, False):
                final = self.poll_once(pack(5, 2), watch=watch)
                self.verify_terminal(final, 3)
                self.assertEqual(previous, final["session"])
                self.assertEqual(sorted((self.folder / "events").iterdir()), files)
            self.ticker.assert_not_called()
            fresh = self.poll_once(pack(5, paper.WARMUP), fresh=True)
            self.assertEqual(fresh["session"]["steps"], 0)
            self.assertNotEqual(fresh["session"]["head"], previous["head"])
            old = paper.Paper(self.folder, STUDY, self.study)
            old.restore(previous["head"])
            self.assertEqual(old.view(), previous)

    def test_distinct_rules_survive_real_signal_generation_fills_and_replay(self):
        def candidate(family):
            return dict(eligible=family == "trend",
                        gene=[family, "momentum", 5, "mean", 5, "strict", 5000, 0, 16, "none", "none"])

        def falling(last, count):
            batch = pack(last, count)
            for rows in batch["bars"].values():
                for index, row in enumerate(rows, last-count+1):
                    row["close"] = str(10000 - index * 10)
            return batch

        model = self.study["model"]
        model["leaders"] = {a: candidate("short") for a in ASSETS}
        model["winners"] = {a: candidate("trend") for a in ASSETS}
        start = self.poll_once(falling(0, paper.WARMUP))["session"]
        self.assertEqual(start["pending"]["portfolio"], dict.fromkeys(ASSETS, 0))
        self.assertEqual(start["pending"]["observation"], dict.fromkeys(ASSETS, -1500))
        end = self.poll_once(falling(2, 2))["session"]
        self.assertEqual(end["accounts"]["portfolio"]["fills"], 0)
        self.assertEqual(end["accounts"]["observation"]["fills"], 2)
        self.assertTrue(all(q < 0 for q in end["accounts"]["observation"]["positions"].values()))
        restored = paper.Paper(self.folder, STUDY, self.study)
        restored.restore(end["head"])
        self.assertEqual(restored.view(), end)
