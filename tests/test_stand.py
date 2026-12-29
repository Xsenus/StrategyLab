"""Exercise the offline kit with a tiny local Git history and synthetic packages."""

import json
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
        (root / ".gitignore").write_text("private/\n")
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
