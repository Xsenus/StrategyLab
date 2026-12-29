"""Synthetic training snapshots only. The standard search is the test oracle."""

import json
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import forward
import forward_attempts as attempts
from forward_attempts import evolution, feed, rules
from search_checkpoint import compact
from test_forward_evolution import hours, predict
from vision import encode, sha


class AttemptExport(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.root / "forward"
        self.out = self.root / "attempts"
        self.enterContext(patch.object(rules, "CUT", date(2024, 5, 1)))
        self.enterContext(
            patch.dict(
                rules.CONFIG, population=4, generations=2, until=rules.CUT.isoformat()
            )
        )
        self.enterContext(patch.object(rules, "predict", predict))
        self.enterContext(
            patch.object(rules, "versions", return_value={"synthetic": 1})
        )
        for module, name in (
            (feed, "sync_all"),
            (feed, "sync"),
            (rules, "review"),
            (forward, "build"),
        ):
            self.enterContext(
                patch.object(module, name, side_effect=AssertionError(name))
            )
        self.bars = hours((rules.CUT - rules.START).days * 24)
        self.bars["volume"][::36] = 0
        self.load = self.enterContext(
            patch.object(feed, "load", return_value=self.bars)
        )
        self.pins = {a: self.snapshot(a, rules.CUT) for a in feed.ASSETS}

    def snapshot(self, asset, end):
        body = encode(
            dict(
                schema=feed.SCHEMA,
                asset=asset,
                first=rules.START.isoformat(),
                until=end.isoformat(),
            )
        )
        path = self.folder / "market" / "snapshots" / sha(body)
        path.mkdir(parents=True)
        (path / "manifest.json").write_bytes(body)
        return sha(body)

    def freeze(self, plan=None):
        if plan is None:
            plan = rules.fit(self.root, self.pins)
        self.load.reset_mock()
        return forward.write(self.folder / "plan", plan)[1]

    def test_all_14400_attempts_match_scores_and_order_from_standard_search(self):
        self.enterContext(patch.dict(rules.CONFIG, population=48, generations=6))
        recorded = []
        assess = evolution._assess

        def remember(bars, data, gene, simulate):
            score = assess(bars, data, gene, simulate)
            recorded.append(sha(compact([gene, score])))
            return score

        with patch.object(evolution, "_assess", remember):
            pin = self.freeze()
        self.assertEqual(len(recorded), 14400)
        with patch.object(evolution, "evolve", side_effect=AssertionError("reselect")):
            receipt = attempts.export(self.root, pin, self.out)
        self.assertEqual(receipt["trials"], 14400)
        self.assertEqual(receipt["selected"], 50)
        self.assertGreater(receipt["skippedVolume"], 0)
        self.assertEqual(self.load.call_count, 50)
        raw = (self.out / "manifest.json").read_bytes()
        self.assertEqual(sha(raw), receipt["manifestSha256"])
        meta = json.loads(raw)
        plan, _ = forward.read(self.folder / "plan")
        seen = set()
        actual = []
        for asset in feed.ASSETS:
            contract = meta["contracts"][asset]
            data = (self.out / (asset + ".jsonl")).read_bytes()
            self.assertEqual(sha(data), contract["sha256"])
            rows = [json.loads(line) for line in data.splitlines()]
            self.assertEqual(len(rows), 288)
            for i, row in enumerate(rows):
                actual.append(sha(compact([row["gene"], row["train"]])))
                self.assertEqual(row["trial"], i + 1)
                self.assertEqual(row["slot"], i % 48 + 1)
                self.assertEqual(row["generation"], i // 48 + 1)
                self.assertEqual(row["key"], sha(compact([asset, row["gene"]])))
                self.assertEqual(
                    row["signals"] - row["train"]["trades"], row["skippedVolume"]
                )
                self.assertNotIn(row["computation"], seen)
                seen.add(row["computation"])
            ranked = sorted(rows, key=lambda row: row["finalRank"])
            self.assertEqual([row["finalRank"] for row in ranked], list(range(1, 289)))
            self.assertEqual(ranked[0]["key"], plan["rows"][asset]["key"])
            self.assertEqual([r for r in rows if r["selected"]], [ranked[0]])
            for i, window in enumerate(contract["generations"], 1):
                prior = [r for r in ranked if r["generation"] <= i]
                self.assertEqual(window["elite"], [r["trial"] for r in prior[:12]])
                self.assertEqual(window["leader"], prior[0]["trial"])
                for rank, row in enumerate(prior, 1):
                    if row["generation"] == i:
                        self.assertEqual(row["rankAtGeneration"], rank)
        self.assertEqual(recorded, actual)
        self.assertFalse((self.folder / "reports").exists())

    def test_duplicate_draws_and_ties(self):
        self.bars["volume"][:] = 0
        draw = evolution._offspring
        first = []

        def duplicate(rng, elites, slot):
            if slot == 1 and len(first) == 1:
                first.append(first[0])
                return first[0]
            gene = draw(rng, elites, slot)
            if not first:
                first.append(gene)
            return gene

        with patch.object(evolution, "_offspring", duplicate):
            _, rows, windows = attempts._trials("BTC", self.bars, 13, "context")
        self.assertEqual(windows[0]["duplicateDraws"], 1)
        self.assertEqual(rows[1]["duplicateOf"], [1])
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(w["withoutTrades"] == 4 for w in windows))
        ranked = sorted(
            rows, key=lambda r: tuple(r["gene"][k] for k in evolution.SPACE)
        )
        self.assertEqual([r["finalRank"] for r in ranked], list(range(1, 9)))
        with patch.object(evolution, "_offspring", return_value=first[0]):
            with self.assertRaisesRegex(ValueError, "EVOLUTION_DUPLICATES"):
                attempts._trials("BTC", self.bars, 13, "context")

    def test_cli_verification_and_tampered_loser_even_after_rehash(self):
        pin = self.freeze()
        args = ["--plan", pin, "--root", str(self.root)]
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(attempts.main([*args, "--destination", str(self.out)]), 0)
        digest = json.loads(stdout.getvalue())["manifestSha256"]
        stdout = StringIO()
        with (
            redirect_stdout(stdout),
            patch.object(attempts, "publish", side_effect=AssertionError),
        ):
            self.assertEqual(
                attempts.main(
                    [
                        *args,
                        "--verify",
                        str(self.out),
                        "--sha256",
                        digest,
                    ]
                ),
                0,
            )
        self.assertEqual(
            json.loads(stdout.getvalue())["status"], "FORWARD_ATTEMPTS_VERIFIED"
        )
        target = self.out / "BTC.jsonl"
        rows = [json.loads(line) for line in target.read_bytes().splitlines()]
        next(r for r in rows if not r["selected"])["train"]["score"] += 1
        body = b"".join(compact(row) + b"\n" for row in rows)
        target.write_bytes(body)
        self.load.reset_mock()
        with self.assertRaisesRegex(ValueError, "FORWARD_ATTEMPT_HASH"):
            attempts.verify(self.root, pin, self.out, digest)
        self.load.assert_not_called()
        path = self.out / "manifest.json"
        meta = json.loads(path.read_bytes())
        meta["contracts"]["BTC"]["sha256"] = sha(body)
        path.write_bytes(compact(meta))
        with self.assertRaisesRegex(ValueError, "FORWARD_ATTEMPT_REPLAY"):
            attempts.verify(self.root, pin, self.out, sha(compact(meta)))

    def test_all_manifests_preflighted_before_first_archive(self):
        plan = rules.fit(self.root, self.pins)
        last = feed.ASSETS[-1]
        plan["rows"][last]["training"] = self.snapshot(
            last, rules.CUT + timedelta(days=1)
        )
        pin = self.freeze(plan)
        with self.assertRaisesRegex(ValueError, "FORWARD_TRAINING_ONLY"):
            attempts.export(self.root, pin, self.out)
        self.load.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_reject_rehashed_plan_with_modified_early_generation(self):
        plan = rules.fit(self.root, self.pins)
        plan["rows"]["BTC"]["history"][0]["score"] += 1
        pin = self.freeze(plan)
        with self.assertRaisesRegex(ValueError, "FORWARD_ATTEMPT_MISMATCH"):
            attempts.export(self.root, pin, self.out)
        self.assertEqual(self.load.call_count, 1)
        self.assertFalse(self.out.exists())

    def test_stale_digest_changed_prices_and_invalid_destination(self):
        pin = self.freeze()
        with self.assertRaisesRegex(ValueError, "FORWARD_ATTEMPT_DESTINATION"):
            attempts.export(self.root, pin, self.folder / "plan")
        with self.assertRaisesRegex(ValueError, "FORWARD_PLAN_HASH"):
            attempts.export(self.root, "f" * 64, self.out)
        self.load.assert_not_called()
        self.bars["volume"][1] *= 3
        with self.assertRaisesRegex(ValueError, "FORWARD_TRAINING_CHANGED"):
            attempts.export(self.root, pin, self.out)
        self.assertFalse(self.out.exists())

    def test_mismatched_winner_or_revised_dependencies_never_publish(self):
        pin = self.freeze()
        with patch.object(
            rules, "versions", side_effect=[{"synthetic": 1}, {"synthetic": 2}]
        ):
            with self.assertRaisesRegex(ValueError, "FORWARD_CHANGED"):
                attempts.export(self.root, pin, self.out)
        self.assertFalse(self.out.exists())
        with patch.object(evolution, "_assess", wraps=evolution._assess) as assess:
            assess.return_value = dict(
                score=0.0,
                trades=0,
                wins=0,
                netPct=0.0,
                drawdownPct=0.0,
                stressPct=0.0,
                stressDrawdownPct=0.0,
                periodsPct=[0.0, 0.0, 0.0],
            )
            with self.assertRaisesRegex(ValueError, "FORWARD_ATTEMPT_MISMATCH"):
                attempts.export(self.root, pin, self.out)
        self.assertFalse(self.out.exists())
