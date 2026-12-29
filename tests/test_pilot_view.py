"""Verified L27/L48 inputs, temporary journals and a local-only HTML document."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import morning  # noqa: E402
import observation as obs  # noqa: E402
import observation_shadow  # noqa: E402
import pilot_review  # noqa: E402
import html_output  # noqa: E402
from test_morning_calendar import CalendarFixture, TICK  # noqa: E402
from vision import DAY, DataError, sha  # noqa: E402

FIRST = datetime(2026, 12, 20, 3, tzinfo=UTC)


class Document(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.markup = path.read_text(encoding="utf-8")
        self.nodes = {}
        self.feed(self.markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.nodes.setdefault(tag, []).append(dict(attrs))

    def day(self, number):
        return self.markup.split(f'<article id="day-{number}"', 1)[1].split("</article>", 1)[0]


class PilotView(CalendarFixture, unittest.TestCase):
    def setUp(self):
        self.init_calendar(FIRST.date())
        self.pilot = self.root / "controls"
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "сверка.html"
        self.clock = self.enterContext(patch.object(obs, "clock", return_value=FIRST - DAY))

    def record(self, i, delta=0 * DAY):
        self.clock.return_value = FIRST + i * DAY + delta
        obs.observe(self.pilot)

    def arguments(self, now=FIRST + 30 * DAY):
        self.clock.return_value = now
        self.path.write_bytes(morning.compact(self.book))
        return ["--pilot", str(self.pilot), "--head", obs.report(self.pilot)["head"],
                "--root", str(self.root), "--index", str(self.path), "--sha256", sha(self.path.read_bytes())]

    def cli(self, flags, expected=1, error=""):
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            code = pilot_review.main(flags)
        self.assertEqual((code, stderr.getvalue().strip()), (expected, error))
        if expected == 2:
            self.assertEqual(stdout.getvalue(), "")
            return
        return json.loads(stdout.getvalue())

    def test_one_snapshot_positions_costs_and_daily_evidence(self):
        obs.start(self.pilot, "synthetic")
        self.add(0, TICK)
        self.add(0, TICK * 2)
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            self.record(0, -TICK)
        self.record(0)
        self.record(1, TICK)
        self.record(30)  # The later candle must not enter this table.
        args = self.arguments()
        plain = self.cli(args)
        self.assertFalse(self.out.exists())
        controls = obs.report(self.pilot, daily_shadow=True)
        with patch.object(obs, "report", wraps=obs.report) as journal, \
                patch.object(pilot_review.morning_calendar, "review",
                             wraps=pilot_review.morning_calendar.review) as review:
            self.assertEqual(self.cli(args + ["--html", str(self.out)]), plain)
        self.assertEqual((journal.call_count, review.call_count), (1, 1))
        self.assertTrue(journal.call_args.kwargs["daily_shadow"])
        page = Document(self.out)
        self.assertEqual([n["value"] for n in page.nodes["meter"]], ["0", "0", "1"])
        self.assertEqual(len(page.nodes["tr"]), 7)
        self.assertIn("20.12.2026", page.markup)
        self.assertIn("OBS_MISSING", page.markup)
        self.assertIn("03:00:00.000001", page.markup)
        self.assertIn("В срок после повтора", page.markup)
        self.assertIn("Опоздание", page.markup)
        self.assertIn("TIMING_FAILED", page.markup)
        self.assertIn(self.entries[0]["observation"], page.markup)
        self.assertNotIn(self.entries[1]["observation"], page.markup)
        self.assertIn(plain["controls"]["head"], page.markup)
        self.assertIn(plain["controls"]["windowSha256"], page.markup)
        self.assertIn(plain["morning"]["indexSha256"], page.markup)
        self.assertNotIn(str(self.root), page.markup)
        fields = ("equity", "shadow_equity", "delta_equity", "cost", "delta_cost",
                  "drawdown_pct", "delta_drawdown_pct")
        accounts = [(name, row) for day in controls["daily_shadow"].values()
                    for name, row in sorted(day["accounts"].items())]
        self.assertEqual(len(accounts), 12)
        self.assertEqual([n["data-account"] for n in page.nodes["section"] if "data-account" in n],
                         [name for name, _ in accounts])
        self.assertEqual([(n["data-field"], n["value"], n["title"]) for n in page.nodes["data"] if "data-field" in n],
                         [(k, row[k], row[k]) for _, row in accounts for k in fields])
        self.assertIn("Сверка по свече 19.12.2026", page.day(1))
        self.assertEqual(page.day(1).count("Нет сигнала"), 6)
        self.assertIn("<strong>0 с</strong>", page.day(1))
        self.assertIn("<strong>0,000001 с</strong>", page.day(2))
        self.assertIn("Покупка", page.day(2))
        self.assertIn("+3,99000999001 × 10<sup>−30</sup>", page.day(2))
        self.assertIn("−9,99000999001 × 10<sup>−36</sup>", page.day(2))
        self.assertIn("−3,99000999001 × 10<sup>−32</sup></data> п.п.", page.day(2))
        figures = [n["value"] for n in page.nodes["data"] if "data-field" not in n]
        for _, item in sorted(controls["controls_first_30"].items()):
            self.assertEqual(figures[:7], [item["last"][k] for k in ("quantity", "cash", "equity")] +
                             [item[k] for k in ("costs_days_1_15", "costs_days_16_30", "costs", "max_drawdown_pct")])
            figures = figures[7:]
        self.assertEqual(figures, [])

    def test_blocked_order_missing_days_and_recovery(self):
        obs.start(self.pilot, "synthetic")
        self.record(0)
        batch = obs.inputs(self.pilot, "synthetic", FIRST.date(), FIRST + DAY)
        batch["SIM-B"]["tradable"] = False
        with patch.object(obs, "inputs", return_value=batch):
            self.record(1, timedelta(seconds=3600, microseconds=123456))
        with patch.object(obs, "inputs", side_effect=DataError("OBS_MISSING")):
            self.record(3)
        self.record(4)
        self.cli(self.arguments() + ["--html", str(self.out)])
        page = Document(self.out)
        self.assertIn("<strong>3 600,123456 с</strong>", page.day(2))
        hold = page.day(2).split('data-account="SIM-B:hold"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Блокировка", hold)
        self.assertIn("Цель на свечу<strong>Актив", hold)
        self.assertIn("Следующая цель<strong>Актив", hold)
        self.assertIn('data-field="cost" value="0"', hold)
        for number in (3, 4):
            self.assertNotIn("data-account", page.day(number))
            self.assertNotIn('class="delay"', page.day(number))
            self.assertIn("Сверки за эту дату нет", page.day(number))
        self.assertIn("OBS_MISSING", page.day(4))
        self.assertEqual(page.day(5).count("Нет сигнала"), 6)

    def test_no_publication_with_mismatched_or_partial_shadow(self):
        obs.start(self.pilot, "synthetic")
        self.record(0)
        args = self.arguments() + ["--html", str(self.out)]
        compare = observation_shadow.compare

        def broken(events, first):
            if problem == "balance":
                events[0]["rows"]["SIM-A:hold"]["equity"] = "10001"
            result = compare(events, first)
            if problem == "candle":
                result[str(first)]["candle"] = str(first)
            if problem == "account":
                del result[str(first)]["accounts"]["SIM-A:hold"]
            if problem == "date":
                result.clear()
            return result

        for problem in ("balance", "candle", "account", "date"):
            with self.subTest(problem=problem), patch.object(observation_shadow, "compare", side_effect=broken):
                self.cli(args, 2, "OBS_SHADOW")
                self.assertFalse(self.out.exists())

    def test_empty_month_accessible_controls_and_offline_document(self):
        obs.start(self.pilot, "synthetic")
        result = self.cli(self.arguments(FIRST - DAY) + ["--html", str(self.out)])
        self.assertFalse(result["accepted"])
        page = Document(self.out)
        self.assertIn("IN_PROGRESS", page.markup)
        self.assertIn("DEMO", page.markup)
        self.assertIn("Синтетические данные", page.markup)
        self.assertIn("Пока нет успешных расчётов", page.markup)
        self.assertNotIn("table", page.nodes)
        self.assertNotIn("data", page.nodes)
        self.assertNotIn('class="delay"', page.markup)
        self.assertEqual(page.markup.count("Сверки за эту дату нет"), 30)
        self.assertNotIn("script", page.nodes)
        self.assertIn("default-src 'none'", page.markup)
        for nodes in page.nodes.values():
            for attrs in nodes:
                self.assertNotIn("src", attrs)
                self.assertTrue(attrs.get("href", "#").startswith("#"))
        radios = page.nodes["input"]
        self.assertEqual(len(radios), 30)
        self.assertEqual([r["aria-controls"] for r in radios], [n["id"] for n in page.nodes["article"]])
        self.assertTrue(all(n["type"] == "radio" and n["name"] == "day" and n["aria-label"] for n in radios))
        self.assertEqual([r for r in radios if "checked" in r], [radios[0]])
        self.assertEqual([n["datetime"] for n in page.nodes["time"]], [d["day"] for d in result["calendar"]])

    def test_local_accounts_still_demo_when_ready_for_manual_review(self):
        obs.start(self.pilot, "local")
        self.book["scope"] = "observation"
        for i in range(29):
            self.add(i, test=False)
            batch = {s + "/USDT": dict(closes=["10"] * 20, tradable=True,
                                      available_utc=(FIRST + i * DAY).isoformat(), snapshot=sha(f"{s}{i}".encode()))
                     for s in obs.PAIRS}
            with patch.object(obs, "inputs", return_value=batch):
                self.record(i)
        result = self.cli(self.arguments() + ["--html", str(self.out)], 0)
        self.assertFalse(result["accepted"])
        page = Document(self.out)
        self.assertIn("Нужна ручная проверка", page.markup)
        self.assertIn("Локальные снимки", page.markup)
        self.assertIn("DEMO · Виртуальные счета", page.markup)
        self.assertIn(batch["BTC/USDT"]["snapshot"], page.markup)
        self.assertEqual(page.markup.count("data-account="), 29 * 6)
        self.assertIn('data-account="BTC/USDT:hold"', page.day(29))
        self.assertNotIn("data-account", page.day(30))
        self.assertNotIn("Учебные сводки", page.markup)
        self.assertEqual([n["value"] for n in page.nodes["meter"]], ["29"] * 3)

    def test_registry_and_events_are_checked_before_writing(self):
        # Reuse the full synthetic L21 export and L27 v2 replay fixture.
        import test_pilot_registry as registry

        sample = registry.PilotRegistryTests()
        self.addCleanup(sample.doClassCleanups)
        sample.setUpClass()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        sample.add(delay=1)
        pin = {str(registry.FIRST.date()): sample.version}
        entries = [dict(kind="pause", at=registry.FIRST.isoformat(), reason="PRIVATE", event="secret")]
        flags = ["--checklist", "--html", str(self.out), *sample.event_flags(entries)]
        sample.review("DIGEST_MISMATCH", [*flags[:-1], "0" * 64], snapshots=pin)
        self.assertFalse(self.out.exists())
        result = sample.review(flags=flags, snapshots=pin)
        page = Document(self.out)
        self.assertIn(result["registry"]["sha256"], page.markup)
        self.assertIn(result["registry"]["events"]["sha256"], page.markup)
        self.assertIn(sample.version, page.markup)
        self.assertIn("TERMINAL_MATCH", page.markup)
        self.assertIn("пауз 1", page.markup)
        review = result["checklist"]
        self.assertEqual(review["queueRetries"], [str(registry.FIRST.date())])
        self.assertEqual(review["queueRetries"], review["unknownOrigins"])
        self.assertEqual(review["missingEvidence"], ["CONTROL_SNAPSHOTS"])
        self.assertNotIn(str(registry.FIRST.date()), review["missingTerminal"])
        self.assertIn("Что проверить оператору", page.markup)
        self.assertIn("Не проверены снимки L48", page.markup)
        self.assertIn("Пересчёт L27", page.markup)
        self.assertNotIn("PRIVATE", page.markup)
        self.assertNotIn("secret", page.markup)

    def test_failure_no_partial_page_overwrite_or_journal_writes(self):
        obs.start(self.pilot, "synthetic")
        flags = self.arguments() + ["--html"]
        self.record(0)
        self.cli(flags + [str(self.out)], 2, "PILOT_HEAD")
        self.assertFalse(self.out.exists())
        flags = self.arguments() + ["--html"]
        for path in [self.pilot / "report.html", self.root / "test.html", self.out.with_suffix(".json")]:
            self.cli(flags + [str(path)], 2, "PILOT_HTML_PATH")
            self.assertFalse(path.exists())
        with patch.object(html_output.os, "link", side_effect=OSError):
            self.cli(flags + [str(self.out)], 2, "PILOT_HTML_WRITE")
        self.assertEqual(list(self.out.parent.iterdir()), [])
        self.out.write_bytes(b"keep")
        self.cli(flags + [str(self.out)], 2, "PILOT_HTML_EXISTS")
        self.assertEqual(self.out.read_bytes(), b"keep")

    def test_no_redirected_output(self):
        obs.start(self.pilot, "synthetic")
        flags = self.arguments() + ["--html"]
        shortcut = self.out.parent / "alias"
        try:
            shortcut.symlink_to(self.root, target_is_directory=True)
            self.out.symlink_to(self.root / "missing")
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.cli(flags + [str(shortcut / "test.html")], 2, "PILOT_HTML_PATH")
        self.cli(flags + [str(self.out)], 2, "PILOT_HTML_EXISTS")
        self.assertTrue(self.out.is_symlink())
        self.assertFalse((self.root / "test.html").exists())
        self.assertFalse((self.root / "missing").exists())


if __name__ == "__main__":
    unittest.main()
