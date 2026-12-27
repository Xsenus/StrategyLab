"""Shorten the console clock only in a disposable copy. No database or scheduled task."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1] / "apps/StrategyLab.Web"
sys.path.insert(0, str(WEB.parents[1] / "checks"))
from night_audit import daily_id  # noqa: E402


class NightDeadline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.root / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
        source = (WEB / "Nightly.cs").read_text(encoding="utf-8")
        clock = "new CancellationTokenSource(TimeSpan.FromMinutes(33))"
        if source.count(clock) != 1:
            raise AssertionError("Unexpected console budget")
        source = source.replace(clock, "Probe.Timer").replace("Stopwatch.StartNew()", "Probe.Clock")
        source = source.replace("await Task.Delay(", "await Probe.Delay(")
        # The marker follows the job's Novosibirsk day, already Feb 29 at 19:00 UTC.
        source = source.replace("DateTimeOffset.UtcNow", "new DateTimeOffset(2020,2,28,19,0,0,TimeSpan.Zero)")
        (cls.root / "Nightly.cs").write_text(source, encoding="utf-8")
        # A separate namespace keeps the real request ID without pulling in
        # the production Storage class in place of the cancellable test double.
        contracts = (WEB / "Contracts.cs").read_text(encoding="utf-8")
        (cls.root / "Contracts.cs").write_text("namespace Contracts;\n" + contracts, encoding="utf-8")
        shutil.copyfile(WEB / "NightOrigin.cs", cls.root / "NightOrigin.cs")
        shutil.copyfile(WEB / "QueueGate.cs", cls.root / "QueueGate.cs")
        shutil.copyfile(WEB.parent / "StrategyLab.Data/SnapshotFiles.cs", cls.root / "SnapshotFiles.cs")
        shutil.copyfile(Path(__file__).with_name("night_deadline.cs"), cls.root / "Program.cs")
        subprocess.run(["dotnet", "build", "-c", "Release"], cwd=cls.root, check=True,
                       stdout=subprocess.PIPE, timeout=90)

    def invoke(self, phase):
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            result = subprocess.run(["dotnet", self.root / "bin/Release/net10.0/Probe.dll", phase],
                                    cwd=work, capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip(), result.stderr.strip()

    def test_deadline_covers_waits_late_answers_and_dispatch(self):
        for phase in ("idle", "gate", "worker", "report", "late-cancelled", "snapshot", "insert", "claim"):
            with self.subTest(phase=phase):
                inserted = int(phase == "insert")
                claimed = int(phase in ("idle", "worker", "claim"))
                runs = int(phase == "worker")
                self.assertEqual(self.invoke(phase),
                                 (f"exit=5 inserts={inserted} claims={claimed} runs={runs}",
                                  "Nightly time limit reached."))

    def test_only_the_console_deadline_maps_to_five(self):
        for phase, code in (("completed", 0), ("cancelled", 0), ("failed", 3), ("missing", 4), ("stopped", 6)):
            with self.subTest(phase=phase):
                output, error = self.invoke(phase)
                self.assertEqual(output.splitlines()[-1], f"exit={code} inserts=0 claims=0 runs=0")
                self.assertNotIn("Nightly time limit", error)
        self.assertEqual(self.invoke("foreign"), ("uncaught cancellation", ""))

    def handoff(self, phase, *, marker="ready", database="strategylab_dev", launcher=True):
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            base = Path(work) / "runs"
            folder = base / "night-handoff"
            folder.mkdir(parents=True)
            name = "2020-02-28.ready" if marker == "stale" else "2020-02-29.ready"
            path = folder / name
            if marker == "folder":
                path.mkdir()
            elif marker == "fifo":
                os.mkfifo(path)
            elif marker == "symlink":
                (base / "other").touch()
                path.symlink_to(base / "other")
            elif marker != "missing":
                path.write_bytes(b"ignore" if marker == "nonempty" else b"")
                if marker == "hardlink":
                    os.link(path, base / "other")
            # Locate the receipt independently with the offline audit's calendar.
            receipt = base / "night-origin" / database / f"{daily_id('2020-02-29')}.json"
            previous = receipt.with_name(f"{daily_id('2020-02-28')}.json")
            if phase in ("occupied", "previous"):
                receipt.parent.mkdir(parents=True)
                (receipt if phase == "occupied" else previous).write_bytes(b"old")
            args = ["--nightly"]
            if launcher:
                args.extend(("--launcher", str(os.getpid())))
            env = dict(os.environ, LAB_HANDOFF_TEST=phase, STRATEGYLAB_DATABASE=database)
            result = subprocess.run(["dotnet", self.root / "bin/Release/net10.0/Probe.dll", *args],
                                    env=env, cwd=work, capture_output=True, text=True, timeout=12)
            self.assertEqual(result.returncode, 0, result.stderr)
            if phase == "occupied":
                self.assertEqual(receipt.read_bytes(), b"old")
            elif phase in ("replay", "existing") or not launcher:
                self.assertFalse(receipt.exists())
            elif database in ("strategylab_dev", "strategylab_test"):
                saved = json.loads(receipt.read_bytes())
                self.assertEqual((saved["id"], saved["pid"]), (receipt.stem, os.getpid()))
            if phase == "previous":
                self.assertEqual(previous.read_bytes(), b"old")
            if marker in ("ready", "nonempty", "hardlink", "stale"):
                self.assertEqual(path.read_bytes(), b"ignore" if marker == "nonempty" else b"")
            return result.stdout.splitlines()[-2:]

    def test_first_claim_and_recovery_wait_from_commit_until_the_same_deadline(self):
        for state in ("queued", "running"):
            with self.subTest(state=state):
                self.assertEqual(self.handoff(state), ["exit=0 inserts=1 claims=1 runs=1",
                                                       "delays=2 firstClaimMs=90000"])

    def test_only_a_receipt_for_the_same_novosibirsk_day_blocks_handoff(self):
        self.assertEqual(self.handoff("previous")[-1], "delays=2 firstClaimMs=90000")
        self.assertEqual(self.handoff("occupied")[-1], "delays=0 firstClaimMs=0")

    def test_handoff_keeps_polling_stop_completion_and_the_original_budget(self):
        for phase, code in (("completed", 0), ("cancelled", 0), ("failed", 3), ("stop", 6), ("deadline", 5)):
            with self.subTest(phase=phase):
                self.assertEqual(self.handoff(phase), [f"exit={code} inserts=1 claims=0 runs=0",
                                                       "delays=1 firstClaimMs=-1"])

    def test_only_a_new_development_job_with_its_own_receipt_gets_priority(self):
        for phase, options in (("replay", {}), ("existing", {}),
                               ("queued", dict(launcher=False)), ("queued", dict(database="strategylab_test")),
                               ("queued", dict(database="unknown"))):
            with self.subTest(phase=phase, options=options):
                self.assertEqual(self.handoff(phase, **options),
                                 [f"exit=0 inserts={int(phase != 'existing')} claims=1 runs=1",
                                  "delays=0 firstClaimMs=0"])

    def test_absent_stale_and_indirect_markers_do_not_defer_work(self):
        markers = ["missing", "stale", "nonempty", "folder", "hardlink"]
        if hasattr(os, "mkfifo"):
            markers.extend(("fifo", "symlink"))
        for marker in markers:
            with self.subTest(marker=marker):
                self.assertEqual(self.handoff("queued", marker=marker),
                                 ["exit=0 inserts=1 claims=1 runs=1", "delays=0 firstClaimMs=0"])
