"""Exercise the offline kit with a tiny local Git history and synthetic packages."""

import json
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from stand import build  # noqa: E402


class StandTests(unittest.TestCase):
    def test_pins_follow_both_wheel_locks_nuget_locks_and_lean_downloads(self):
        pins = json.loads((ROOT / "stand/packages.json").read_bytes())
        for host in ("win311", "linux311"):
            lock = ROOT / "checks" / f"requirements-control-{host}.txt"
            requirements = {line for line in lock.read_text().splitlines() if line and not line.startswith("#")}
            actual = set()
            for name, sha in pins.items():
                if name.startswith(host + "/"):
                    project, version = build.WHEEL.fullmatch(name).groups()
                    actual.add(f"{project.replace('_', '-')}=={version} --hash=sha256:{sha}")
            self.assertEqual(actual, requirements)
        nuget = set()
        for lock in (ROOT / "apps").glob("*/packages.lock.json"):
            refs = json.loads(lock.read_bytes())["dependencies"]["net10.0"]
            for package, info in refs.items():
                if info["type"] != "Project":
                    nuget.add(f"nuget/{package.lower()}.{info['resolved']}.nupkg")
        lean = ElementTree.parse(ROOT / "apps/StrategyLab.Lean/StrategyLab.Lean.csproj")
        version = lean.findtext(".//LeanVersion")
        for package in lean.find(".//PackageDownload").attrib["Include"].split(";"):
            nuget.add(f"nuget/{package.lower()}.{version}.nupkg")
        self.assertEqual(nuget, {name for name in pins if name.startswith("nuget/")})
        self.assertEqual(len(pins), 24)
        for name, sha in pins.items():
            self.assertRegex(sha, r"^[a-f0-9]{64}$")
            self.assertTrue(build.NUGET.fullmatch(name) or build.WHEEL.fullmatch(name))

    def test_guide_covers_every_external_task_and_local_references(self):
        guide = (ROOT / "stand/START.html").read_text(encoding="utf-8")
        tasks = json.loads((ROOT / "plan/verification.json").read_bytes())
        expected = {task["id"] for task in tasks if task["requires"]}
        for page in (guide.split('<section id="finish">')[1], (ROOT / "docs/stand.md").read_text(encoding="utf-8")):
            self.assertEqual(set(re.findall(r"\bL\d\d\b", page)), expected)
        for doc in re.findall(r"([\w-]+\.md)\b", guide):
            self.assertTrue((ROOT / "docs" / doc).is_file(), doc)

    def fixture(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        root, cache = base / "source", base / "cache"
        (root / "stand").mkdir(parents=True)
        for name in build.FILES:
            shutil.copyfile(ROOT / "stand" / name, root / "stand" / name)
        pins = json.loads((ROOT / "stand/packages.json").read_bytes())
        for name in pins:
            path = cache / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name, encoding="ascii")
            pins[name] = build.digest(path)
        (root / "stand/packages.json").write_text(json.dumps(pins))
        (root / ".gitignore").write_text("private/\n.venv/\nbin/\n")
        build.git(root, "init", "-q", "--initial-branch=topic")
        build.git(root, "add", ".")
        build.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture")
        (root / "private").mkdir()
        (root / "private/local.txt").write_text("private")
        (cache / "extra").write_text("unlisted")
        return root, cache, base / "result.zip"

    def test_bundle_tracks_only_head_and_pinned_files_offline(self):
        root, cache, output = self.fixture()
        with patch.object(build, "urlopen", side_effect=AssertionError("network")):
            info = build.build(root, output, cache)
        self.assertEqual(info["sha256"], build.digest(output))
        self.assertEqual(info["revision"], build.git(root, "rev-parse", "HEAD").decode().strip())
        kit = output.parent / "kit"
        with ZipFile(output) as archive:
            self.assertEqual(len(archive.namelist()), 30)
            archive.extractall(kit)
        self.assertEqual((kit / "REVISION.txt").read_text().strip(), info["revision"])
        for row in (kit / "SHA256SUMS.txt").read_text().splitlines():
            sha, name = row.split("  ")
            self.assertEqual(build.digest(kit / name), sha)
        self.assertFalse((kit / "Payload/extra").exists())
        self.assertEqual(build.git(kit, "bundle", "list-heads", "Payload/main.bundle").decode().strip(),
                         info["revision"] + " refs/heads/main")
        build.git(kit, "clone", "-q", "-b", "main", "Payload/main.bundle", "Lab")
        self.assertFalse((kit / "Lab/private").exists())
        with self.assertRaises(FileExistsError):
            build.build(root, output, cache)
        self.assertEqual(info["sha256"], build.digest(output))
        if shutil.which("pwsh"):
            command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", "./Stand.ps1", "-Action", "Files"]
            self.assertIn(b"FILES_VERIFIED", subprocess.check_output(command, cwd=kit))
            (kit / "Payload/extra").touch()
            result = subprocess.run(command, cwd=kit, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Expected one bundle", result.stderr)

    def installed_fixture(self):
        """Run the actual PowerShell entry point with a small, offline Lab."""
        if (not shutil.which("pwsh") or sys.platform not in ("win32", "linux")
                or platform.machine().lower() not in ("amd64", "x86_64")):
            self.skipTest("Stand requires PowerShell on Windows or Linux x64")
        root, cache, output = self.fixture()
        checks = root / "checks"
        checks.mkdir()
        (checks / "offline_control.py").write_text(
            'print(\'{"status":"CONTROL_VERIFIED","runs":32,"bars_verified":38400}\')\n')
        (checks / "registry_evidence.py").write_text("""
import json
from pathlib import Path
import sys

if sys.argv[1] == "review":
    if (Path.cwd().parent / "scenario").read_text() == "registry-change":
        Path("stand/START.html").write_text("changed")
    print(json.dumps(dict(status="REGISTRY_EVIDENCE_CHECKED", comparison=True, drill=False, accepted=False)))
else:
    db = sys.argv[sys.argv.index("--windows-dpapi") + 1]
    print(json.dumps(dict(status="REGISTRY_OK", database=db, serverVersionNum=170000, sha256="a" * 64)))
""")
        (checks / "roadmap.py").write_text("""
import hashlib
import json
from pathlib import Path

kit = Path.cwd().parent
scenario = (kit / "scenario").read_text()
if scenario == "source":
    Path("stand/START.html").write_text("changed")
if scenario in ("package", "manifest"):
    wheel = next((kit / "Payload/win311").glob("*.whl"))
    previous = hashlib.sha256(wheel.read_bytes()).hexdigest()
    wheel.write_bytes(b"edited")
    if scenario == "manifest":
        path = kit / "SHA256SUMS.txt"
        path.write_text(path.read_text().replace(previous, hashlib.sha256(b"edited").hexdigest()))
tasks = [dict(id=f"L{i:02}", requires="pilot" if i <= 14 else None,
              result=dict(status="NOT_RUN")) for i in range(1, 49)]
if scenario == "duplicate":
    tasks[-1]["id"] = tasks[0]["id"]
print(json.dumps(dict(schema="roadmap-v1", status="NOT_RUN", counts=dict(NOT_RUN=48),
                      tasks=tasks, external=0 if scenario == "external" else 14, accepted=scenario == "accepted")))
""")
        build.git(root, "add", "checks")
        build.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic control")
        build.build(root, output, cache)
        kit = output.parent / "kit"
        with ZipFile(output) as archive:
            archive.extractall(kit)
        build.git(kit, "clone", "-q", "-b", "main", "Payload/main.bundle", "Lab")
        lab = kit / "Lab"
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", "--without-pip", ".venv"],
                       cwd=lab, check=True, timeout=60)
        for app in ("Data", "Web", "Lean"):
            release = lab / "apps" / f"StrategyLab.{app}" / "bin/Release/net10.0"
            release.mkdir(parents=True)
            (release / f"StrategyLab.{app}.dll").write_bytes(b"fixture")
        return kit

    def test_verify_withholds_success_on_late_changes_or_inconsistent_roadmap(self):
        kit = self.installed_fixture()
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", "./Stand.ps1", "-Action", "Verify"]
        inputs = [kit / "Lab/stand/START.html", kit / "SHA256SUMS.txt", *kit.glob("Payload/win311/*.whl")]
        originals = {path: path.read_bytes() for path in inputs}
        for case, message in (("normal", None), ("source", b"local changes"), ("package", b"Changed file"),
                              ("manifest", b"Manifest changed"), ("accepted", b"Unexpected roadmap"),
                              ("duplicate", b"Unexpected roadmap"), ("external", b"Unexpected roadmap")):
            with self.subTest(case=case):
                for path, saved in originals.items():
                    if path.read_bytes() != saved:
                        path.write_bytes(saved)
                (kit / "scenario").write_text(case)
                result = subprocess.run(command, cwd=kit, capture_output=True, timeout=90)
                if message is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    proof = json.loads(result.stdout)
                    self.assertEqual(proof["status"], "CONTROL_VERIFIED")
                    self.assertEqual(proof["external"], 14)
                    self.assertIs(proof["accepted"], False)
                else:
                    self.assertNotEqual(result.returncode, 0, case)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn(b"CONTROL_VERIFIED", result.stdout)

    @unittest.skipUnless(sys.platform == "win32", "Registry action is Windows-only")
    def test_registry_withholds_both_synthetic_receipts_if_review_changes_source(self):
        kit = self.installed_fixture()
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", "./Stand.ps1", "-Action", "Registry"]
        (kit / "scenario").write_text("normal")
        result = subprocess.run(command, cwd=kit, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        test, dev, review = map(json.loads, result.stdout.splitlines())
        self.assertEqual([test["database"], dev["database"]], ["test", "dev"])
        self.assertEqual(review["status"], "REGISTRY_EVIDENCE_CHECKED")
        (kit / "scenario").write_text("registry-change")
        result = subprocess.run(command, cwd=kit, capture_output=True, timeout=90)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"local changes", result.stderr)
        self.assertNotIn(b"REGISTRY_OK", result.stdout)
        self.assertNotIn(b"REGISTRY_EVIDENCE_CHECKED", result.stdout)

    def test_no_zip_on_dirty_source_changed_package_or_invalid_path(self):
        root, cache, output = self.fixture()
        changed = root / "stand/Stand.ps1"
        original = changed.read_bytes()
        changed.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "clean Git"):
            build.build(root, output, cache)
        changed.write_bytes(original)
        next(cache.rglob("*.whl")).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            build.build(root, output, cache)
        with self.assertRaisesRegex(ValueError, "outside"):
            build.build(root, root / "kit.zip", cache)
        with self.assertRaisesRegex(ValueError, "Invalid package"):
            build.packages(root, {"nuget/../x.nupkg": "a" * 64}, cache)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
