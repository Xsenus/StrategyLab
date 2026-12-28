"""Pinned history replay with synthetic data only."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import forward
import forward_audit as audit
import forward_rules as rules
from search_checkpoint import compact
from vision import encode, sha


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "forward"
        self.days = ["2026-12-28", "2026-12-29", "2026-12-31", "2027-02-02"]
        self.enterContext(patch.object(rules.feed, "ASSETS", ("BTC",)))
        self.enterContext(patch.object(rules, "versions", return_value={}))
        for name in ("sync", "sync_all"):
            self.enterContext(
                patch.object(rules.feed, name, side_effect=AssertionError("online"))
            )
        self.enterContext(patch.object(rules, "START", date(2026, 11, 30)))
        self.enterContext(patch.object(rules.feed, "load", side_effect=self.bars))
        self.enterContext(patch.object(rules, "review", side_effect=self.review))
        self.enterContext(
            patch.object(rules, "simulate_period", side_effect=self.simulate)
        )
        self.ends = {}
        self.training = self.snapshot(rules.CUT)
        self.plan = dict(
            schema="forward-plan-v1",
            config=rules.CONFIG,
            versions={},
            rows={
                "BTC": dict(
                    training=self.training,
                    seed=rules.CONFIG["seed"],
                    key="k",
                    prefix=rules.fingerprint(self.bars(None, None, None), rules.CUT),
                )
            },
        )
        _, self.key = forward.write(self.folder / "plan", self.plan)
        self.fit = self.enterContext(patch.object(rules, "fit", return_value=self.plan))
        self.records = []
        previous = digest = None
        for day in self.days:
            self.end = max(date.fromisoformat(day) - forward.DAY, rules.FIRST_END)
            snapshots = {} if day == self.days[1] else {"BTC": self.snapshot(self.end)}
            report = forward.build(
                self.root, day, self.plan, self.key, previous, digest, replay=snapshots
            )
            previous, digest = forward.write(self.folder / "reports" / day, report)
            self.records.append((report, digest))
        self.last = digest

    def snapshot(self, end):
        raw = encode(
            dict(
                schema=rules.feed.SCHEMA,
                asset="BTC",
                first=rules.START.isoformat(),
                until=end.isoformat(),
            )
        )
        digest = sha(raw)
        path = self.folder / "market" / "snapshots" / digest
        path.mkdir(parents=True, exist_ok=True)
        (path / "manifest.json").write_bytes(raw)
        self.ends[digest] = end
        return digest

    def bars(self, root, asset, pin):
        end = rules.CUT if pin is None else self.ends[pin]
        size = (end - rules.START).days * 24
        data = {k: np.ones(size) for k in ("open", "high", "low", "close", "volume")}
        data["time"] = rules.seconds(rules.START) + np.arange(size) * 3600
        return data

    def review(self, plan, first, end, number, load):
        load("BTC")
        return dict(number=number, approved=["BTC"])

    def simulate(self, bars, item, start, end):
        return None, {rules.seconds(date(2026, 12, 29)): {"net": 0.05}}, None

    def rewrite(self, index, **changes):
        # Recompute all local digests so the failure cannot be attributed to stale links.
        prior = None
        for i, (record, _) in enumerate(self.records):
            row = dict(record, previous=prior)
            if index == i:
                row.update(changes)
            path = self.folder / "reports" / self.days[i]
            prior = sha(compact(row))
            (path / "report.json").write_bytes(compact(row))
            (path / "sha256").write_text(prior, encoding="ascii")
        return prior

    def test_rebuild_moves_forward_once_and_counts_gaps(self):
        result = audit.audit(self.root, self.days[-1], self.last, refit=True)
        self.assertEqual(result["status"], "FORWARD_REFIT_VERIFIED")
        self.assertEqual(result["reviews"], 2)
        self.assertEqual(result["reports"], 4)
        self.assertEqual(result["snapshots"], 3)
        self.assertEqual(result["equity"], 10100)
        self.assertEqual(result["fills"], 1)
        self.assertEqual([r["missing"] for r in result["gaps"]], [1, 32])
        self.fit.assert_called_once_with(self.root, {"BTC": self.training})

    def test_old_balance_is_recomputed_even_if_tail_and_links_are_consistent(self):
        paper = dict(self.records[1][0]["paper"], equity=10001)
        pin = self.rewrite(1, paper=paper)
        self.assertEqual(forward.verify(self.root, self.days[-1]), pin)
        with self.assertRaises(audit.Difference) as fail:
            audit.audit(self.root, self.days[-1], pin)
        self.assertEqual(
            fail.exception.detail,
            dict(status="FORWARD_REPLAY", day=self.days[1], section="paper"),
        )

    def test_pin_and_chain_checked_before_training(self):
        with self.assertRaisesRegex(audit.Difference, "FORWARD_PIN"):
            audit.audit(self.root, self.days[-1], "b" * 64, refit=True)
        self.rewrite(1, schema="other")
        with self.assertRaisesRegex(audit.Difference, "FORWARD_CHAIN"):
            audit.audit(self.root, self.days[-1], self.last, refit=True)
        self.fit.assert_not_called()

    def test_null_or_missing_inputs_are_never_fetched(self):
        for inputs in (None, [], {}, {"BTC": "../"}, {"ETH": "b" * 64}):
            pin = self.rewrite(0, snapshots=inputs)
            with self.assertRaisesRegex(audit.Difference, "FORWARD_(INPUTS|BUILD)"):
                audit.audit(self.root, self.days[-1], pin)

    def test_refit_diff_and_pinned_prefix(self):
        self.fit.return_value = deepcopy(self.plan)
        self.fit.return_value["rows"]["BTC"]["key"] = "other"
        with self.assertRaisesRegex(audit.Difference, "FORWARD_REFIT"):
            audit.audit(self.root, self.days[-1], self.last, refit=True)
        (self.folder / "reports" / self.days[-1] / "report.json").unlink()
        args = ["--root", str(self.root), self.days[0], "--sha256", self.records[0][1]]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(audit.main(args), 0)
        self.assertEqual(json.loads(out.getvalue())["reports"], 1)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(
                audit.main(
                    ["--root", str(self.root), self.days[-1], "--sha256", self.last]
                ),
                3,
            )
        self.assertEqual(json.loads(err.getvalue())["status"], "FORWARD_DOCUMENT")
        self.assertNotIn(str(self.root), err.getvalue())

    def test_unused_snapshot_and_bad_replay_date_block(self):
        pin = self.rewrite(1, snapshots={"BTC": self.snapshot(rules.FIRST_END)})
        with self.assertRaisesRegex(audit.Difference, "FORWARD_REPLAY"):
            audit.audit(self.root, self.days[-1], pin)
        with self.assertRaises(ValueError):
            audit.audit(self.root, "20261228", pin)

    def test_reject_future_snapshot_before_loading_any_archive(self):
        pin = self.rewrite(0, snapshots={"BTC": self.snapshot(date(2027, 1, 1))})
        with patch.object(rules.feed, "load", side_effect=AssertionError("archive")):
            with self.assertRaisesRegex(audit.Difference, "FORWARD_BUILD"):
                audit.audit(self.root, self.days[-1], pin)
