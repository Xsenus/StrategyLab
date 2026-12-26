"""Offline identification of report producers without importing another checkout."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from test_history import vision
from research import NIGHT
from search import PLAN, PLAN_SHA, compact

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "checks"))
import replay_sources as sources  # noqa: E402


class MatchSource(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backup = self.home / "архив"
        self.tree = self.home / "PRIVATE копия"
        self.src = self.tree / "src"
        self.src.mkdir(parents=True)
        (self.tree / "protocol").mkdir()
        (self.tree / "protocol/search-v1.json").write_bytes(PLAN.read_bytes())

    def report(self, model=True, windows=(), **changes):
        names = ("search search_checkpoint portfolio dataset vision lab lean_sma qt_reference indicators "
                 "research verify_research idea_catalog night_verifier").split()
        if model:
            names.append("agents_lab")
        code = {}
        for name in [*names, *windows]:
            raw = b"raise RuntimeError('must never import me')\r\n# " + name.encode()
            (self.src / (name + ".py")).write_bytes(raw)
            code[name] = vision.sha(raw)
        spec = dict(NIGHT, day="2026-02-01")
        previous = ["BTC-sma-and-momentum-25", "ETH-sma-and-momentum-25"]
        key = dict(version="a" * 64, spec=spec, previous=previous, protocol=PLAN_SHA,
                   code=code, python=sys.version.split()[0], numpy=np.__version__)
        key.update(changes)
        return dict(spec=spec, dataset=key["version"], protocol=PLAN_SHA,
                    research=dict(previous=previous, model=model), fingerprint=vision.sha(compact(key)))

    def save(self, data):
        digest = vision.sha(data)
        folder = self.backup / "search" / digest
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "summary.json").write_bytes(data)
        return digest

    def cli(self, digest, *trees, code=0):
        args = [sys.executable, "-I", "-B", ROOT / "checks/replay_sources.py",
                "--backup", self.backup, "--digest", digest]
        for tree in trees:
            args.extend(["--source", tree])
        run = subprocess.run(args, cwd=self.tree, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, code, run.stderr)
        self.assertFalse(run.stdout if code else run.stderr)
        self.assertNotIn(b"PRIVATE", run.stdout + run.stderr)
        return json.loads(run.stderr if code else run.stdout)

    def test_selects_all_matches_by_position_without_imports_or_snapshots(self):
        pin = self.save(compact(self.report()))
        result = self.cli(pin, ROOT, self.home / "PRIVATE missing", self.tree, self.tree)
        self.assertEqual(result["status"], "FINGERPRINT_MATCH")
        self.assertEqual(result["candidates"], [
            dict(candidate=1, status="DIFFERENT"), dict(candidate=2, status="UNAVAILABLE"),
            dict(candidate=3, status="MATCH", profile="direct"),
            dict(candidate=4, status="MATCH", profile="direct")])
        self.assertEqual(list(self.backup.iterdir()), [self.backup / "search"])
        self.assertFalse(list(self.tree.rglob("__pycache__")))

    def test_distinguishes_two_windows_profiles_and_model_free_queue(self):
        model = ("model_windows", "worker_windows")
        queue = (*model, "grid_exchange", "grid_windows", "research_exchange", "research_windows", "research_entry")
        for enabled, extra, profile in [(True, model, "windows-model"), (True, queue, "windows-queue"),
                                        (False, queue, "windows-queue"), (False, (), "direct")]:
            body = self.report(enabled, extra)
            digest = self.save(compact(body))
            row, = sources.identify(self.backup, digest, [self.tree])["candidates"]
            self.assertEqual((row["status"], row["profile"]), ("MATCH", profile))
            self.assertEqual(row.get("modelPresent"), True if not enabled and not extra else None)
            if extra:
                (self.src / (extra[-1] + ".py")).unlink()
                result = sources.identify(self.backup, digest, [self.tree])
                self.assertEqual(result["error"], "REPLAY_ENVIRONMENT_CHANGED")

        (self.src / "agents_lab.py").unlink()
        direct = sources.identify(self.backup, digest, [self.tree])
        self.assertIs(direct["candidates"][0]["modelPresent"], False)

    def test_actual_bytes_protocol_and_runtime_are_part_of_the_match(self):
        for changed in [dict(python="other"), dict(numpy="other"), dict(previous=[])]:
            pin = self.save(compact(self.report(**changed)))
            self.assertEqual(sources.identify(self.backup, pin, [self.tree])["error"], "REPLAY_ENVIRONMENT_CHANGED")
        pin = self.save(compact(self.report()))
        module = self.src / "search.py"
        module.write_bytes(module.read_bytes().replace(b"\r\n", b"\n"))
        self.assertEqual(self.cli(pin, self.tree, code=3)["candidates"][0]["status"], "DIFFERENT")
        (self.tree / "protocol/search-v1.json").write_bytes(b"other")
        self.assertEqual(self.cli(pin, self.tree, code=3)["candidates"][0]["status"], "PROTOCOL_CHANGED")

    def test_source_links_directories_and_oversized_inputs_do_not_match(self):
        pin = self.save(compact(self.report()))
        path = self.src / "search.py"
        with path.open("wb") as file:
            file.truncate(4 * 1024 * 1024 + 1)
        self.assertEqual(sources.identify(self.backup, pin, [self.tree])["candidates"][0]["status"], "UNAVAILABLE")
        self.report()
        moved = path.rename(self.home / "moved.py")
        try:
            path.symlink_to(moved)
        except OSError:
            path.mkdir()
        self.assertEqual(sources.identify(self.backup, pin, [self.tree])["candidates"][0]["status"], "UNAVAILABLE")

    def test_summary_is_pinned_before_comparing_sources(self):
        body = self.report()
        raw = compact(body)
        pin = self.save(raw)
        (self.backup / "search" / pin / "summary.json").write_bytes(raw + b" ")
        self.assertEqual(self.cli(pin, self.tree, code=3)["error"], "DIGEST_MISMATCH summary.json")
        for data in [raw + b" ", compact(dict(body, research=dict(model=1, previous=[]))),
                     compact(dict(body, research=dict(model=True, previous=["x", "x"])))]:
            with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS"):
                sources.identify(self.backup, self.save(data), [self.tree])
