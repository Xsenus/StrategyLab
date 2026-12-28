"""Synthetic accounting and provenance checks, with no online services."""

from copy import deepcopy
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import league
import league_benchmark as publication
import league_comparison as bench
import league_formula as formula
import league_play as play


def complete(prompt, grammar, seed):
    return ",".join(
        json.loads(line.split(" ::= ")[1].split(" | ")[0])
        for line in grammar.splitlines()[1:]
    )


def prices():
    t = np.arange(
        play.stamp(date(2026, 8, 1)),
        play.stamp(date(2026, 12, 1)),
        3600,
        dtype=np.int64,
    )
    p = 100 + np.sin(np.arange(len(t)) / 9)
    return dict(
        time=t,
        open=p,
        close=p + 0.04,
        low=p - 0.1,
        high=p + 0.1,
        volume=np.ones(len(t)),
        funding=np.zeros(len(t)),
        funding_event=np.zeros(len(t), dtype=bool),
        funding_gap=np.zeros(len(t), dtype=bool),
    )


class Comparison(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bars = prices()
        self.folder = self.root / "league"
        self.day = "2026-12-28"
        self.enterContext(patch.object(league.feed, "load", return_value=self.bars))
        self.enterContext(
            patch.object(league.feed, "sync_all", side_effect=AssertionError("network"))
        )
        self.enterContext(
            patch.object(league, "advisor", side_effect=AssertionError("model"))
        )

    def save(self, decoder=None, assets=("BTC", "ETH")):
        self.enterContext(patch.object(league.feed, "ASSETS", assets))
        end = league.cycle(self.day)
        ideas = formula.propose(decoder, end.toordinal())
        spec = dict(
            first=league.bounds(end, None).isoformat(),
            until=end.isoformat(),
            snapshots={a: str(i) for i, a in enumerate(assets)},
            predecessor=None,
            ideas=ideas,
            seed=end.toordinal(),
            code=league.versions(),
        )
        _, key = league.write(self.folder / "slates" / end.isoformat(), spec)
        prefix = play.prefix(self.bars)
        return league.write(
            self.folder / "reports" / self.day,
            dict(
                day=self.day,
                decided=self.day,
                schema="league-v1",
                slate=key,
                previous=None,
                ideas=ideas,
                first=spec["first"],
                until=spec["until"],
                code=spec["code"],
                rows={a: dict(prefix=prefix) for a in assets},
            ),
        )

    def test_publish_once_for_season_replay_and_verify_binding(self):
        original, key = self.save(complete)
        first = publication.publish(self.root, self.day, expected=key)
        later = "2026-12-29"
        league.write(
            self.folder / "reports" / later, dict(original, day=later, previous=key)
        )
        with patch.object(bench, "compare", side_effect=AssertionError("recomputed")):
            self.assertEqual(publication.publish(self.root, later), first)
        self.assertEqual(publication.publish(self.root, later, verify=True), first)
        with self.assertRaisesRegex(ValueError, "BENCH_DAY"):
            publication.publish(self.root, later, expected=key)
        changed = bench.compare(self.root, self.day)
        changed["arms"]["grid"]["trades"] += 1
        with patch.object(bench, "compare", return_value=changed):
            with self.assertRaisesRegex(ValueError, "BENCH_REPLAY"):
                publication.publish(self.root, later, verify=True)

    def test_publication_requires_equal_budgets_and_same_report(self):
        self.save()
        changes = bench.compare(self.root, self.day)
        changes["arms"]["ai"]["checks"] -= 1
        with patch.object(bench, "compare", return_value=changes):
            with self.assertRaisesRegex(ValueError, "BENCH_BUDGET"):
                publication.publish(self.root, self.day)
            changes["slate"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "BENCH_ORIGIN"):
                publication.publish(self.root, self.day)
        self.assertFalse((self.folder / "comparisons").exists())

    def test_same_budget_and_actual_executions(self):
        self.save(complete, league.feed.ASSETS)
        before = {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        result = bench.compare(self.root)
        self.assertEqual(result["contracts"], 50)
        self.assertTrue(result["comparisonIsAI"])
        self.assertEqual(result["arms"]["ai"]["mode"], "model")
        for arm in result["arms"].values():
            self.assertEqual((arm["ideas"], arm["checks"]), (8, 400))
            self.assertEqual(arm["duplicates"], 0)
            self.assertGreater(arm["trades"], 0)
            self.assertGreater(arm["executableShare"], 0)
            self.assertEqual(arm["reproducibleShare"], 1)
            self.assertEqual(arm["digest"], arm["replayDigest"])
            self.assertEqual(arm["cpuMsPerCheck"], arm["cpuMs"] / 400)
            self.assertGreaterEqual(arm["replayCpuMs"], 0)
        self.assertEqual(
            before, {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        )

    def test_daily_reference_replays_with_no_ai_or_trades(self):
        self.bars["volume"].fill(0)
        previous, key = self.save()
        _, later = league.write(
            self.folder / "reports" / "2026-12-29",
            dict(previous, day="2026-12-29", previous=key),
        )
        saved = bench.compare(self.root, self.day)
        latest = bench.compare(self.root)
        self.assertEqual(saved["report"], key)
        self.assertEqual(latest["report"], later)
        self.assertEqual(latest["decided"], self.day)
        self.assertFalse(latest["comparisonIsAI"])
        self.assertEqual(latest["arms"]["ai"]["mode"], "fallback")
        for name, arm in latest["arms"].items():
            self.assertEqual(arm["executable"], 0)
            self.assertEqual(arm["behavioralDuplicates"], 0)
            self.assertIsNone(arm["executableReproducibleShare"])
            self.assertEqual(arm["digest"], saved["arms"][name]["digest"])

    def test_cli_only_cpu_measurements_can_change(self):
        self.save(complete)
        direct = bench.compare(self.root)
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        args = ["league_comparison.py", "--root", str(self.root), "--day", self.day]
        with patch("sys.stdout", stdout), patch("sys.argv", args):
            self.assertEqual(bench.main(), 0)
        actual = json.loads(stdout.buffer.getvalue())
        stdout.close()
        for report in direct, actual:
            for arm in report["arms"].values():
                for key in "cpuMs", "cpuMsPerCheck", "replayCpuMs":
                    del arm[key]
        self.assertEqual(direct, actual)

    def test_reject_corrupt_slate_and_revised_history(self):
        self.save()
        self.bars["close"][0] += 0.01
        with self.assertRaisesRegex(ValueError, "COMPARISON_MARKET"):
            bench.compare(self.root)
        (self.folder / "slates" / "2026-12-01" / "report.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "FORWARD_HASH"):
            bench.compare(self.root)

    def test_independent_repeat_disagreement_and_duplicate_accounting(self):
        ideas = bench._grid()
        ideas[1] = ideas[0]
        first = bench._check(self.bars, date(2026, 9, 1), ideas)
        self.assertEqual(first[0], first[1])
        self.assertGreater(first[0]["trades"], 0)
        second = deepcopy(first)
        second[2]["proof"] = "drift"
        row = bench._summary(ideas, "grid", {"BTC": [first, second]}, [10, 20])
        self.assertEqual(row["duplicates"], 1)
        self.assertGreaterEqual(row["behavioralDuplicates"], 1)
        self.assertEqual(row["reproducible"], 7)
        self.assertNotEqual(row["digest"], row["replayDigest"])

    def test_mixed_roles_do_not_claim_ai_benchmark(self):
        def mixed(p, g, s):
            return complete(p, g, s) if "Автор" in p else ""

        self.save(mixed)
        result = bench.compare(self.root)
        self.assertEqual(result["arms"]["ai"]["mode"], "mixed")
        self.assertFalse(result["comparisonIsAI"])
