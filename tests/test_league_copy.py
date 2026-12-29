from contextlib import ExitStack, nullcontext, redirect_stdout
from datetime import date, datetime, UTC
import calendar
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import league
import league_copy as copy
import league_benchmark as bench
import league_feed as feed
from test_forward_feed import daily
from vision import sha

FIRST = "2026-12-28"
ALIAS = "2026-12-29"
NEXT = "2027-01-04"
DAY = "2027-01-05"


def stage_page(root, period, kind, rows, *, shared=False, asset="BTC"):
    name = feed._url(asset, period, kind).rsplit("/", 1)[1]
    folder = root / "league" / "market" / "cache" / asset / period / kind
    if shared:
        folder = root / "forward" / "market" / "cache" / asset / period
    folder.mkdir(parents=True)
    stream = io.BytesIO()
    header = feed.price.HEADER if kind == "klines" else feed.HEADER
    with ZipFile(stream, "w") as archive:
        archive.writestr(
            ZipInfo(name[:-4] + ".csv"),
            "\n".join([header, *rows]),
            compress_type=ZIP_DEFLATED,
        )
    data = stream.getvalue()
    (folder / name).write_bytes(data)
    (folder / (name + ".CHECKSUM")).write_bytes(f"{sha(data)}  {name}\n".encode())


def synthetic(root, asset="BTC"):
    for month in range(5, 13):
        period = f"2026-{month:02}"
        first = period + "-01"
        hours = calendar.monthrange(2026, month)[1] * 24
        rows = daily(first, hours)
        if month == 5:
            stage_page(root, first, "klines", rows[:24], shared=True, asset=asset)
            del rows[4]
        stage_page(root, period, "klines", rows, shared=(month == 6), asset=asset)
        start = feed.price._hour(date.fromisoformat(first))
        rates = [f"{(start + i) * feed.HOUR},8,0.0001" for i in range(0, hours, 8)]
        stage_page(root, period, "fundingRate", rates, asset=asset)


def configure(stack, names=("BTC",)):
    stack.enter_context(patch.object(feed, "ASSETS", names))
    stack.enter_context(patch.object(feed, "STARTS", dict.fromkeys(names, "2026-05")))
    stack.enter_context(patch.object(feed, "datetime")).now.return_value = datetime(
        2027, 2, 1, tzinfo=UTC
    )
    stack.enter_context(
        patch.object(feed.price, "_get", side_effect=AssertionError("network"))
    )
    stack.enter_context(patch.object(league.play, "POPULATION", 8))
    stack.enter_context(patch.object(league.play, "GENERATIONS", 2))


def make(root):
    for asset in feed.ASSETS:
        synthetic(root, asset)

    def sync(_, until):
        pins = {}
        for asset in feed.ASSETS:
            data, _ = feed._collect(root, asset, until, None)
            pin = sha(data)
            feed.publish(
                root / "league" / "market" / "snapshots" / pin, {"manifest.json": data}
            )
            pins[asset] = pin
        return pins

    reports = {}
    with (
        patch.object(feed, "sync_all", side_effect=sync),
        patch.object(league, "advisor", side_effect=lambda *_: nullcontext(None)),
        patch.object(league, "stamp") as clock,
    ):
        for day in (FIRST, ALIAS, NEXT, DAY):
            clock.return_value = day
            reports[day] = league.run(root, False)
            bench.publish(root, day, expected=reports[day])
    return reports


def modify(folder, edit):
    report, _ = league.read(folder)
    edit(report)
    raw = copy.compact(report)
    (folder / "report.json").write_bytes(raw)
    (folder / "sha256").write_text(sha(raw), encoding="ascii")
    return sha(raw)


class Transfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = cls.enterClassContext(ExitStack())
        configure(stack)
        cls.sample = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cls.pins = make(cls.sample)
        for obj, name in ((feed, "sync_all"), (league, "advisor")):
            stack.enter_context(
                patch.object(obj, name, side_effect=AssertionError(name))
            )

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "source"
        self.dest = base / "independent"
        shutil.copytree(self.sample, self.root)
        self.folder = self.root / "league"

    def create(self, day=DAY):
        return copy.create(self.root, day, self.pins[day], self.dest)

    def rejected(self, code, day=DAY):
        with self.assertRaisesRegex(ValueError, code):
            self.create(day)
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.dest.parent.glob(".pending-league-*")), [])

    def restore(self, day=DAY, **kwargs):
        return copy.create(
            self.root,
            day,
            kwargs.get("pin", self.pins[day]),
            self.dest,
            recover_comparisons=True,
        )

    def assert_clean_failure(self, error, **kwargs):
        with self.assertRaisesRegex(ValueError, error):
            self.restore(**kwargs)
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.dest.parent.glob(".pending-league-*")), [])

    def test_restore_report_from_old_season_without_writing_source(self):
        old = self.folder / "comparisons" / FIRST
        saved, original = league.read(old)
        (old / "report.json").unlink()

        def fingerprint():
            return {
                p.relative_to(self.root): sha(p.read_bytes())
                for p in self.root.rglob("*")
                if p.is_file()
            }

        before = fingerprint()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = copy.main(
                [
                    "create",
                    DAY,
                    "--root",
                    str(self.root),
                    "--destination",
                    str(self.dest),
                    "--sha256",
                    self.pins[DAY],
                    "--recover-comparisons",
                ]
            )
        self.assertEqual(rc, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(fingerprint(), before)
        self.assertFalse(result["accepted"])
        self.assertEqual(list(result["recovered"]), [FIRST])
        info = result["recovered"][FIRST]
        actual, digest = league.read(self.dest / "league" / "comparisons" / FIRST)
        self.assertEqual(bench.stable(saved), bench.stable(actual))
        self.assertEqual(info["comparison"], digest)
        self.assertEqual(info["originalReceipt"], original)
        self.assertEqual(info["report"], self.pins[FIRST])
        self.assertEqual(info["missing"], "report.json")
        shutil.rmtree(self.root)
        self.assertEqual(copy.verify(self.dest, result["manifestSha256"]), result)

    def test_recover_two_missing_seasons_once_each_and_retain_provenance(self):
        shutil.rmtree(self.folder / "comparisons")
        (self.root / copy.DEMO).write_bytes(copy.LABEL)
        result = self.restore()
        self.assertEqual(list(result["recovered"]), [FIRST, NEXT])
        self.assertTrue(result["demoMarker"])
        self.assertEqual(result["reports"], 4)
        self.assertFalse((self.folder / "comparisons").exists())
        for info in result["recovered"].values():
            self.assertEqual(info["missing"], "both")
            self.assertIsNone(info["originalReceipt"])
        again = self.dest.with_name("second")
        self.assertEqual(copy.create(self.dest, DAY, self.pins[DAY], again), result)

    def test_only_missing_receipt_preserves_observed_bytes_and_alias_cutoff(self):
        folder = self.folder / "comparisons" / FIRST
        raw = (folder / "report.json").read_bytes()
        (folder / "sha256").unlink()
        result = self.restore(ALIAS)
        target = self.dest / "league" / "comparisons"
        self.assertEqual(result["seasons"], [FIRST])
        self.assertFalse((target / NEXT).exists())
        self.assertFalse((target / ALIAS).exists())
        self.assertEqual(raw, (target / FIRST / "report.json").read_bytes())
        self.assertEqual((target / FIRST / "sha256").read_text(), sha(raw))
        self.assertEqual(result["recovered"][FIRST]["missing"], "sha256")
        self.assertFalse((folder / "sha256").exists())

    def test_healthy_bundle_identical_with_and_without_opt_in(self):
        strict = self.create()
        original = (self.dest / copy.INDEX).read_bytes()
        self.dest = self.dest.with_name("opt-in")
        self.assertEqual(strict, self.restore())
        self.assertNotIn("recovered", strict)
        self.assertEqual(json.loads(original)["schema"], "league-copy-v1")
        self.assertEqual((self.dest / copy.INDEX).read_bytes(), original)

    def test_no_rebuild_before_validation_of_tip(self):
        shutil.rmtree(self.folder / "comparisons")
        with patch.object(bench, "compute", side_effect=AssertionError("premature")):
            self.assert_clean_failure("LEAGUE_COPY_PIN", pin="0" * 64)

    def test_missing_slate_is_not_rebuilt(self):
        shutil.rmtree(self.folder / "comparisons")
        (self.folder / "slates" / "2027-01-01" / "sha256").unlink()
        with self.assertRaises(copy.MissingRecord) as missing:
            self.restore()
        self.assertEqual(missing.exception.section, "slates")
        self.assertFalse(self.dest.exists())

    def test_existing_receipt_mismatch_cannot_be_repaired(self):
        (self.folder / "comparisons" / FIRST / "sha256").write_bytes(b"0" * 64)
        self.assert_clean_failure("LEAGUE_COPY_HASH")

    def test_invalid_orphan_receipt_cannot_be_discarded(self):
        folder = self.folder / "comparisons" / FIRST
        (folder / "report.json").unlink()
        (folder / "sha256").write_bytes(b"malformed")
        self.assert_clean_failure("INVALID_ID")

    def test_lost_receipt_does_not_allow_modified_scores(self):
        folder = self.folder / "comparisons" / FIRST
        modify(folder, lambda data: data["arms"]["ai"].update(trades=999999))
        (folder / "sha256").unlink()
        self.assert_clean_failure("LEAGUE_COPY_BENCHMARK")

    def test_timing_excluded_from_scores_still_must_be_consistent(self):
        folder = self.folder / "comparisons" / FIRST
        modify(folder, lambda data: data["arms"]["ai"].update(cpuMs=1, cpuMsPerCheck=8))
        (folder / "sha256").unlink()
        self.assert_clean_failure("LEAGUE_COPY_CLOCK")

    def test_no_publication_when_comparison_returns_during_replay(self):
        path = self.folder / "comparisons" / FIRST / "report.json"
        raw = path.read_bytes()
        path.unlink()
        replay = copy.replay

        def changed(stage, history):
            replay(stage, history)
            path.write_bytes(raw)

        with patch.object(copy, "replay", side_effect=changed):
            self.assert_clean_failure("LEAGUE_COPY_CHANGED")

    def test_mismatch_with_independent_second_pass_discards_stage(self):
        shutil.rmtree(self.folder / "comparisons" / FIRST)
        compute = bench.compute
        calls = []

        def changed(*args):
            result = compute(*args)
            calls.append(result["day"])
            if len(calls) == 1:
                result["arms"]["grid"]["trades"] += 1
            return result

        with patch.object(bench, "compute", side_effect=changed):
            self.assert_clean_failure("LEAGUE_COPY_BENCHMARK")
        self.assertEqual(calls, [FIRST, FIRST])

    def test_cannot_relabel_recovered_day(self):
        shutil.rmtree(self.folder / "comparisons" / FIRST)
        result = self.restore()
        note = self.dest / "league" / "comparisons" / FIRST / "recovery.json"
        data = json.loads(note.read_bytes())
        data["day"] = ALIAS
        note.write_bytes(copy.encode(data))
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_RECOVERY"):
            copy.verify(self.dest, result["manifestSha256"])

    def test_verify_does_not_restore_deleted_recovery_note(self):
        shutil.rmtree(self.folder / "comparisons" / FIRST)
        result = self.restore()
        note = self.dest / "league" / "comparisons" / FIRST / "recovery.json"
        note.unlink()
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_CONTENT"):
            copy.verify(self.dest, result["manifestSha256"])
        self.assertFalse(note.exists())

    def test_replay_two_seasons_and_shared_forward_prices_after_move(self):
        (self.root / copy.DEMO).write_bytes(b"private note")
        (self.folder / "other.txt").write_text("private")
        result = self.create()
        self.assertEqual(result["reports"], 4)
        self.assertEqual(result["seasons"], [FIRST, NEXT])
        self.assertEqual(result["archives"], 17)
        self.assertTrue(result["demoMarker"])
        self.assertFalse(result["accepted"])
        self.assertEqual((self.dest / copy.DEMO).read_bytes(), copy.LABEL)
        self.assertFalse((self.dest / "forward").exists())
        self.assertFalse((self.dest / "league" / "other.txt").exists())
        self.assertFalse((self.dest / "league" / "writer.lock").exists())
        shutil.rmtree(self.root)
        moved = self.dest.rename(self.dest.with_name("Проверка двух сезонов"))
        self.assertEqual(copy.verify(moved, result["manifestSha256"]), result)
        self.assertEqual(league.verify(moved, DAY), self.pins[DAY])
        (moved / "surprise").mkdir()
        with self.assertRaisesRegex(ValueError, "BUNDLE_CONTENTS"):
            copy.verify(moved, result["manifestSha256"])

    def test_old_alias_without_next_season(self):
        (self.folder / "comparisons" / NEXT / "sha256").unlink()
        result = self.create(ALIAS)
        self.assertEqual(result["seasons"], [FIRST])
        self.assertEqual(result["reports"], 2)
        self.assertEqual(result["archives"], 15)
        self.assertFalse((self.dest / "league" / "reports" / NEXT).exists())
        self.assertFalse(
            (self.dest / "league" / "market" / "cache" / "BTC" / "2026-12").exists()
        )
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_INDEX"):
            copy.verify(self.dest, self.pins[ALIAS])

    def test_missing_old_comparison_fails_even_when_current_one_is_complete(self):
        (self.folder / "comparisons" / FIRST / "report.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.create()
        self.assertFalse(self.dest.exists())

    def test_rehashed_old_comparison_must_match_recomputed_scores(self):
        modify(
            self.folder / "comparisons" / FIRST,
            lambda item: item["arms"]["grid"].update(checks=999),
        )
        self.rejected("LEAGUE_COPY_BENCHMARK")

    def test_comparison_bound_to_its_original_report(self):
        modify(
            self.folder / "comparisons" / FIRST,
            lambda item: item.update(report=self.pins[ALIAS]),
        )
        self.rejected("LEAGUE_COPY_COMPARISON")

    def test_alias_cannot_change_a_champion_with_a_new_receipt(self):
        digest = modify(
            self.folder / "reports" / DAY,
            lambda item: item["rows"]["BTC"].update(rank=99),
        )
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_ALIAS"):
            copy.create(self.root, DAY, digest, self.dest)

    def test_removed_intermediate_alias_breaks_next_link(self):
        shutil.rmtree(self.folder / "reports" / ALIAS)
        self.rejected("LEAGUE_COPY_CHAIN")

    def test_replaced_slate_must_match_report(self):
        modify(self.folder / "slates" / "2026-12-01", lambda item: item.update(seed=0))
        self.rejected("LEAGUE_COPY_SLATE")

    def test_broken_forward_daily_repair_rejected(self):
        raw = next(
            (self.root / "forward" / "market" / "cache" / "BTC" / "2026-05-01").glob(
                "*.zip"
            )
        )
        raw.write_bytes(b"bad")
        self.rejected("LEAGUE_COPY_ARCHIVE")

    def test_funding_proof_required(self):
        folder = self.folder / "market" / "cache" / "BTC" / "2026-07" / "fundingRate"
        next(folder.glob("*.CHECKSUM")).unlink()
        with self.assertRaises(FileNotFoundError):
            self.create()
        self.assertFalse(self.dest.exists())

    def test_earlier_change_during_replay_blocks_publication(self):
        def changed(stage, history):
            (stage / "league" / "comparisons" / FIRST / "report.json").write_bytes(
                b"{}"
            )

        with patch.object(copy, "replay", side_effect=changed):
            self.rejected("LEAGUE_COPY_CHANGED")

    def test_extra_file_during_final_read_blocks_league_copy(self):
        import bundle_files

        read = bundle_files.bounded_bytes
        touched = []

        def changed(path, *args):
            data = read(path, *args)
            if path.name == "report.json" and not touched:
                extra = path.with_name("unexpected.txt")
                extra.touch()
                touched.append(extra)
            return data

        with patch.object(bundle_files, "bounded_bytes", side_effect=changed):
            self.rejected("BUNDLE_CONTENTS")
        self.assertEqual(len(touched), 1)

    def test_existing_or_nested_destination(self):
        self.dest.mkdir()
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_DESTINATION"):
            self.create()
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_DESTINATION"):
            copy.create(self.root, DAY, self.pins[DAY], self.root / "nested")

    def test_cli_wrong_external_pin_no_copy(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = copy.main(
                [
                    "create",
                    DAY,
                    "--root",
                    str(self.root),
                    "--destination",
                    str(self.dest),
                    "--sha256",
                    "1" * 64,
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(
            json.loads(out.getvalue()), dict(status="LEAGUE_COPY_PIN", accepted=False)
        )
        self.assertFalse(self.dest.exists())

    def test_missing_first_comparison_localized_before_reading_prices(self):
        (self.folder / "comparisons" / FIRST / "sha256").unlink()
        out = io.StringIO()
        with (
            patch.object(
                copy, "_archive", side_effect=AssertionError("premature ZIP read")
            ),
            redirect_stdout(out),
        ):
            rc = copy.main(
                [
                    "create",
                    DAY,
                    "--root",
                    str(self.root),
                    "--destination",
                    str(self.dest),
                    "--sha256",
                    self.pins[DAY],
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(
            json.loads(out.getvalue()),
            dict(
                status="LEAGUE_COPY_MISSING",
                day=FIRST,
                section="comparisons",
                accepted=False,
            ),
        )
        self.assertFalse(self.dest.exists())

    def test_conflicting_shared_archive_never_replaces_selected_bytes(self):
        market = copy.Members(self.root, None, {}) / "league" / "market"
        folder = self.folder / "market" / "cache" / "BTC" / "2026-07" / "klines"
        digest = sha(next(folder.glob("*.zip")).read_bytes())
        copy._archive(market, "BTC", "2026-07", "klines", digest)
        with self.assertRaisesRegex(ValueError, "LEAGUE_COPY_CONFLICT"):
            copy._archive(market, "BTC", "2026-07", "klines", "0" * 64)

    def test_cli_noncanonical_marker_never_verified(self):
        (self.root / copy.DEMO).write_bytes(copy.LABEL)
        result = self.create()
        (self.dest / copy.DEMO).write_bytes(b"x")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = copy.main(
                [
                    "verify",
                    "--root",
                    str(self.dest),
                    "--sha256",
                    result["manifestSha256"],
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out.getvalue())["status"], "LEAGUE_COPY_LABEL")


if __name__ == "__main__":
    unittest.main()
