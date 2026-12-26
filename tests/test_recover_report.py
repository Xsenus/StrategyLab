"""Restore reports from simulated inputs with the original detail files missing."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
from recover_report import diagnostic_detail, restore, verify_restored  # noqa: E402
from replay_sources import identify  # noqa: E402
from replay_difference import locate  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from research import NIGHT  # noqa: E402
from search import FIXED, compact, search  # noqa: E402

SMALL = dict(mode="explore", symbol="BTC", family="sma", min=20, max=20, step=1)


class ReplayDiagnostics(unittest.TestCase):
    def setUp(self):
        self.key = "BTC-sma-20"
        header = dict(first="2020-02-28", last="2020-03-01", days=3)
        self.old = dict(header, rows=[dict(id=self.key, hash="a" * 64)])
        self.new = dict(header, rows=[dict(id=self.key, hash="b" * 64)])
        trade = dict(day="2020-02-29", signal="2020-02-28", action="BUY",
                     close=100, fee=1.0, cash=0, quantity=2, equity=200)
        self.data = dict(id=self.key, trades=[trade], prices=[99, 100, 103],
                         hold=[198, 200, 206], curve=[201, 200, 206], metrics={}, stress={}, late={})

    def locate(self, change):
        return locate(self.old, self.new, lambda *_: (self.data, change))

    def test_leap_day_fields_are_typed_and_values_are_never_returned(self):
        expected = dict(scope="day", variant=self.key, day="2020-02-29")
        for field in ("prices", "curve", "hold"):
            change = deepcopy(self.data)
            change[field][1] += 1
            self.assertEqual(self.locate(change), dict(expected, field=field))
        for field in ("signal", "action", "close", "fee", "cash", "quantity", "equity"):
            change = deepcopy(self.data)
            change["trades"][0][field] = False if field == "cash" else "PRIVATE"
            self.assertEqual(self.locate(change), dict(expected, field="trade." + field))
        self.assertEqual(self.locate(dict(self.data, trades=[])), dict(expected, field="trade"))

    def test_incomplete_or_inconsistent_details_cannot_claim_a_date(self):
        for update in (dict(hold=[]), dict(trades=self.data["trades"] * 2), dict(id="PRIVATE"),
                       dict(trades=[dict(self.data["trades"][0], day="2020-02-30")])):
            self.assertEqual(self.locate(dict(self.data, **update)),
                             dict(scope="detail", field="unavailable", variant=self.key))
        for field in ("metrics", "stress", "late"):
            self.assertEqual(self.locate(dict(self.data, **{field: {"PRIVATE": 1}})),
                             dict(scope="detail", field=field, variant=self.key))

    def test_bad_ids_and_calendars_never_select_a_file(self):
        def never(*args):
            self.fail("unexpected detail access")

        for update in (dict(rows=[dict(id="../PRIVATE")]), dict(rows=self.old["rows"] * 2),
                       dict(days=99999999), dict(first="2020-02-30"), dict(rows=[dict(id="ETH-sma-20")])):
            result = locate(dict(self.old, **update), self.new, never)
            self.assertEqual(result["scope"], "summary")
            self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(locate(dict(self.new, bootstrap="a" * 64), self.new, never),
                         dict(scope="summary", field="bootstrap"))

    def test_optional_details_are_bounded_and_require_canonical_verified_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for raw in (b'{"id":1,"id":2}', b'{"a":"' + b'a' * (4 * 1024 * 1024) + b'"}'):
                (root / "detail.json").write_bytes(raw)
                with self.assertRaises(vision.DataError):
                    diagnostic_detail(root, Path("detail.json"), vision.sha(raw))


class RestoreReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.backup = cls.root / "backup"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.dev = dataset.sync(cls.backup)
            cls.validation = dataset.sync(cls.backup / "validation", validation=True)
        for directory in (cls.backup, cls.backup / "validation"):
            (directory / "latest").write_text("wrong", encoding="ascii")

    def test_rebuild_detail_files_including_night_exclusions_and_bootstrap(self):
        # This test removes detail files. Keep the shared source intact.
        backup = self.root / "no-details"
        shutil.copytree(self.backup, backup, ignore=shutil.ignore_patterns("search"))
        for spec in (SMALL, dict(NIGHT, day="2026-02-01"), FIXED):
            with self.subTest(mode=spec["mode"]), patch.object(
                    vision.Client, "get", side_effect=AssertionError("network")):
                out = self.root / spec["mode"]
                version = self.validation if spec == FIXED else self.dev
                previous = ["BTC-sma-and-momentum-25"] if spec["mode"] == "research" else []
                key = search(backup, spec, version, previous=previous)
                report = Path("search") / key
                original = {x.name: x.read_bytes() for x in (backup / report).iterdir()}
                for name in set(original) - {"summary.json"}:
                    (backup / report / name).unlink()
                match = identify(backup, key, [Path(__file__).resolve().parents[1]])
                self.assertEqual(match["status"], "FINGERPRINT_MATCH")
                profile = "direct" if spec["mode"] == "research" else "grid"
                self.assertEqual(match["candidates"][0]["profile"], profile)
                result = restore(backup, key, out)
                self.assertEqual((result["status"], result["digest"]), ("RESTORED", key))
                self.assertEqual(verify_restored(out, key), dict(result, status="VERIFIED"))
                self.assertEqual(dataset.read_dataset(out / "validation" if spec == FIXED else out,
                                                      version, validation=spec == FIXED).keys(),
                                 set(vision.SYMBOLS))
                self.assertEqual({x.name: x.read_bytes() for x in (out / report).iterdir()}, original)
                self.assertEqual(list((backup / report).iterdir()),
                                 [backup / report / "summary.json"])
                self.assertFalse((out / "latest").exists())
                self.assertFalse((out / "validation/latest").exists())
                if spec == FIXED:
                    bootstrap = out / report / "bootstrap.json"
                    bootstrap.write_bytes(bootstrap.read_bytes() + b"bad")
                    with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                        verify_restored(out, key)
                with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
                    restore(backup, key, out)

    def test_damage_during_export_never_reports_restored(self):
        key = search(self.backup, SMALL, self.dev)
        copy = shutil.copytree
        for index, pattern in enumerate(("versions/*/quality.json", "versions/*/manifest.json",
                                         "snapshots/*/manifest.json", "snapshots/*/source.csv",
                                         "snapshots/*/bars.csv", "search/*/summary.json",
                                         "search/*/BTC-sma-20.json")):
            out = self.root / f"corrupted-{index}"

            def damage(src, dest, *args, **kwargs):
                result = copy(src, dest, *args, **kwargs)
                if Path(dest).parts[-2:] == ("search", key):
                    self.assertFalse(out.exists())
                    file = next(Path(dest).parents[1].glob(pattern))
                    file.write_bytes(file.read_bytes() + b"bad")
                return result

            with self.subTest(pattern=pattern), patch("recover_report.shutil.copytree", damage):
                with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                    restore(self.backup, key, out)
            self.assertFalse(out.exists())
            self.assertFalse(list(self.root.glob(".restore-*")))

    def test_interrupted_copy_leaves_same_path_ready_for_retry(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "retry"
        copy = shutil.copytree

        def interrupt(src, dest, *args, **kwargs):
            if Path(dest).name == "snapshots":
                Path(dest).mkdir()
                (Path(dest) / "partial").write_bytes(b"unfinished")
                raise OSError("copy interrupted")
            return copy(src, dest, *args, **kwargs)

        with patch("recover_report.shutil.copytree", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            restore(self.backup, key, out)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob(".restore-*")))
        self.assertEqual(restore(self.backup, key, out)["status"], "RESTORED")
        self.assertEqual(verify_restored(out, key)["status"], "VERIFIED")

    def test_publication_race_preserves_first_complete_copy(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "shared"
        barrier = Barrier(2, timeout=30)

        def ready(stage, digest):
            result = verify_restored(stage, digest)
            barrier.wait()
            return result

        def publish():
            try:
                return restore(self.backup, key, out)["status"]
            except vision.DataError as error:
                return str(error)

        with patch("recover_report.verify_restored", ready), ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(publish) for _ in range(2)]
            self.assertCountEqual([task.result() for task in tasks], ["RESTORED", "DESTINATION"])
        self.assertEqual(verify_restored(out, key)["variants"], 1)
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_reservation_at_the_last_publication_step_is_preserved(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "reserved-at-publication"
        reserved = []

        def reserve(stage, path, conflict):
            path.mkdir()
            reserved.append(path.stat())
            publish_new(stage, path, conflict)

        with patch("recover_report.publish_new", reserve), self.assertRaisesRegex(
                vision.DataError, "DESTINATION"):
            restore(self.backup, key, out)
        self.assertEqual(reserved[0].st_ino, out.stat().st_ino)
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_existing_destination_created_during_replay_is_never_replaced(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "reserved"

        def reserve(stage, digest):
            result = verify_restored(stage, digest)
            out.mkdir()
            return result

        with patch("recover_report.verify_restored", reserve), self.assertRaisesRegex(
                vision.DataError, "DESTINATION"):
            restore(self.backup, key, out)
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_verify_moved_export_read_only_and_cli_failures(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "original"
        result = restore(self.backup, key, out)
        moved = out.rename(self.root / "moved")

        def inventory():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in moved.rglob("*") if p.is_file()}

        def run(*extra):
            return subprocess.run([sys.executable, "-B", str(Path(__file__).resolve().parents[1] /
                                   "checks/recover_report.py"), "--digest", key, "--verify-restored",
                                   str(moved), *extra], capture_output=True, timeout=30)

        before = inventory()
        with patch("recover_report.search", side_effect=AssertionError("unexpected replay")):
            self.assertEqual(verify_restored(moved, key), dict(result, status="VERIFIED"))
        checked = run()
        self.assertEqual((checked.returncode, checked.stderr), (0, b""))
        self.assertEqual(json.loads(checked.stdout), dict(result, status="VERIFIED"))
        self.assertEqual(inventory(), before)
        self.assertEqual(run("--destination", str(out)).returncode, 2)
        self.assertFalse(out.exists())
        extra = moved / "latest"
        extra.write_bytes(b"unexpected")
        denied = run()
        self.assertEqual((denied.returncode, denied.stdout), (3, b""))
        self.assertEqual(json.loads(denied.stderr)["error"], "RESTORE_CONTENTS")
        extra.unlink()
        (moved / "search" / key / "BTC-sma-20.json").unlink()
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS"):
            verify_restored(moved, key)
        missing = self.root / "missing"
        with self.assertRaises(FileNotFoundError):
            verify_restored(missing, key)
        self.assertFalse(missing.exists())

    def test_digest_errors_identify_the_exact_snapshot_in_both_cli_modes(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "private-directory"
        restore(self.backup, key, out)
        destination = self.root / "no-publication"
        tool = Path(__file__).resolve().parents[1] / "checks/recover_report.py"
        bars = sorted(out.glob("snapshots/*/bars.csv"))
        self.assertEqual(len(bars), 2)
        for file in bars:
            original = file.read_bytes()
            try:
                file.write_bytes(original + b"PRIVATE")
                for args in (["--verify-restored", out], ["--backup", out, "--destination", destination]):
                    run = subprocess.run([sys.executable, "-B", tool, "--digest", key, *args],
                                         capture_output=True, timeout=30)
                    self.assertEqual((run.returncode, run.stdout), (3, b""))
                    self.assertEqual(json.loads(run.stderr), {
                        "error": "DIGEST_MISMATCH bars.csv", "member": file.relative_to(out).as_posix()})
                    self.assertEqual(file.read_bytes(), original + b"PRIVATE")
                    self.assertFalse(destination.exists())
                    self.assertFalse(list(self.root.glob(".restore-*")))
            finally:
                file.write_bytes(original)
        self.assertEqual(verify_restored(out, key)["status"], "VERIFIED")

    def test_missing_extra_and_wrong_kind_never_echo_unknown_names(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "layout"
        restore(self.backup, key, out)
        folder = Path("search") / key
        extra = out / folder / "private-name"
        extra.write_bytes(b"private contents")
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, folder.as_posix())
        missing = folder / "BTC-sma-20.json"
        (out / missing).unlink()
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, missing.as_posix())
        extra.unlink()
        (out / missing).mkdir()
        with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
            verify_restored(out, key)
        self.assertEqual(error.exception.member, missing.as_posix())

    def test_reparse_point_is_rejected_before_descending_into_the_backup(self):
        key = search(self.backup, SMALL, self.dev)
        suspect = self.backup / "search" / key
        lstat = Path.lstat

        def inspect(path):
            if path == suspect:
                return SimpleNamespace(st_mode=lstat(path).st_mode, st_file_attributes=0x400)
            if suspect in path.parents:
                self.fail("descended into a reparse point")
            return lstat(path)

        with patch.object(Path, "lstat", inspect), patch("recover_report.verified", side_effect=AssertionError):
            with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                verify_restored(self.backup, key)
        self.assertEqual(error.exception.member, "search/" + key)

    def test_external_hard_link_blocks_recovery_and_readback_with_matching_digest(self):
        key = search(self.backup, SMALL, self.dev)
        source = self.root / "hard-links"
        restore(self.backup, key, source)
        target = self.root / "blocked"
        alias = self.root / "private-name"
        report = source / "search" / key
        for member in (report / "summary.json", next(source.glob("snapshots/*/source.csv")),
                       report / "BTC-sma-20.json"):
            original = member.read_bytes()
            alias.hardlink_to(member)
            try:
                with self.subTest(member=member.name):
                    relative = member.relative_to(source).as_posix()
                    with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                        verify_restored(source, key)
                    self.assertEqual(error.exception.member, relative)
                    # Optional details are recreated on restore. Check only required inputs here.
                    if member.name != "BTC-sma-20.json":
                        with patch("recover_report.search", side_effect=AssertionError("replayed")), \
                                self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                            restore(source, key, target)
                        self.assertEqual(error.exception.member, relative)
                        self.assertFalse(target.exists())
                        self.assertFalse(list(self.root.glob(".restore-*")))
                    self.assertEqual(alias.read_bytes(), original)
            finally:
                alias.unlink()
        self.assertEqual(verify_restored(source, key)["status"], "VERIFIED")

    @unittest.skipIf(sys.platform == "win32", "Unix symlink and FIFO")
    def test_link_inside_backup_and_fifo_are_rejected_before_reading(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "special"
        restore(self.backup, key, out)
        real = out / "search"
        saved = real.rename(out / "still-inside")
        real.symlink_to(saved, target_is_directory=True)
        destination = self.root / "linked"
        with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
            restore(out, key, destination)
        self.assertEqual(error.exception.member, "search")
        self.assertFalse(destination.exists())
        real.unlink()
        saved.rename(real)
        summary = real / key / "summary.json"
        summary.unlink()
        os.mkfifo(summary)
        with patch("recover_report.verified", side_effect=AssertionError):
            with self.assertRaisesRegex(vision.DataError, "BACKUP_PATH") as error:
                verify_restored(out, key)
        self.assertEqual(error.exception.member, summary.relative_to(out).as_posix())

    def test_cli_shows_first_change_before_discarding_replay(self):
        # The trusted inventory points at a different result with the same
        # inputs. Change row order and give the first row a *later* change.
        key = search(self.backup, dict(SMALL, symbol="ALL"), self.dev)
        source = self.backup / "search" / key
        original = {p.name: p.read_bytes() for p in source.iterdir()}
        summary = json.loads(original["summary.json"])
        summary["rows"].sort(key=lambda row: row["id"], reverse=True)
        changed = {}
        for row in summary["rows"]:
            name = row["id"] + ".json"
            detail = json.loads(original[name])
            if row["id"].startswith("BTC"):
                trade = detail["trades"][0]
                day = trade["day"]
                trade["fee"] += 1234567.89
            else:
                detail["prices"][-1] += 1
            changed[name] = compact(detail)
            row["hash"] = vision.sha(changed[name])
        changed["summary.json"] = compact(summary)
        digest = vision.sha(changed["summary.json"])
        folder = source.parent / digest
        dataset.publish(folder, changed)
        destination = self.root / "no-difference-export"
        tool = Path(__file__).resolve().parents[1] / "checks/recover_report.py"

        def diagnose(expected):
            before = {p.name: p.read_bytes() for p in folder.iterdir()}
            run = subprocess.run([sys.executable, "-I", "-B", tool, "--backup", self.backup,
                                  "--digest", digest, "--destination", destination],
                                 capture_output=True, timeout=60)
            self.assertEqual((run.returncode, run.stdout), (3, b""))
            self.assertEqual(json.loads(run.stderr), {
                "error": "REPLAY_RESULT_CHANGED", "difference": expected})
            self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
            self.assertFalse(destination.exists())
            self.assertFalse(list(self.root.glob(".restore-*")))

        diagnose(dict(scope="day", variant="BTC-sma-20", day=day, field="trade.fee"))
        # Without the original ledger a later ETH discrepancy is not proof
        # that ETH was the first difference. Do not invent a date.
        (folder / "BTC-sma-20.json").unlink()
        diagnose(dict(scope="detail", variant="BTC-sma-20", field="unavailable"))
        (folder / "BTC-sma-20.json").write_bytes(b"PRIVATE")
        diagnose(dict(scope="detail", variant="BTC-sma-20", field="unavailable"))
        self.assertEqual({p.name: p.read_bytes() for p in source.iterdir()}, original)
        self.assertEqual(restore(self.backup, key, destination)["digest"], key)

    def test_bad_id_or_path_cannot_publish(self):
        with self.assertRaisesRegex(vision.DataError, "INVALID_ID"):
            restore(self.backup, "../latest", self.root / "bad")
        with self.assertRaisesRegex(vision.DataError, "DESTINATION"):
            restore(self.backup, "b" * 64, self.backup / "overwrite")

    def test_input_damage_or_changed_environment_does_not_publish(self):
        key = search(self.backup, SMALL, self.dev)
        out = self.root / "absent"
        with patch("search.np.__version__", "different"):
            with self.assertRaisesRegex(vision.DataError, "REPLAY_ENVIRONMENT_CHANGED"):
                restore(self.backup, key, out)
        self.assertFalse(out.exists())
        for path in (self.backup / "search" / key / "summary.json",
                     next((self.backup / "snapshots").glob("*/bars.csv"))):
            original = path.read_bytes()
            try:
                path.write_bytes(original + b"bad")
                with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                    restore(self.backup, key, out)
            finally:
                path.write_bytes(original)
            self.assertFalse(out.exists())
