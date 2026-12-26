"""Stop a disposable Windows owner at allocation boundaries, before any offer."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if sys.platform == "win32":
    sys.path.insert(0, str(ROOT / "src"))
    from model_windows import delete_profile


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class ProfileAllocation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (build / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings>
  </PropertyGroup>
</Project>""", encoding="utf-8")
        (build / "Program.cs").write_text("""
return await ModelProfiles.OwnAsync();

static class Probe
{
    internal static readonly string Stage = Environment.GetCommandLineArgs()[1];
    internal static void Stop(string stage)
    {
        if (Stage == stage) Environment.Exit(73);
    }
}
""", encoding="utf-8")
        shutil.copyfile(ROOT / "apps/StrategyLab.Web/WorkerProcess.cs", build / "WorkerProcess.cs")
        source = (ROOT / "apps/StrategyLab.Web/ModelProfiles.cs").read_text(encoding="utf-8")
        # Only this disposable build has fault points or writes the name of
        # a successfully created profile to the test's private stderr pipe.
        for point, after in (
            ('string path = Path.Combine(temp, $"sl-owner-{id}.lease");',
             'if (Probe.Stage == "occupied") File.WriteAllText(path, "preserve");'),
            ("marker.Flush(flushToDisk: true);", 'Probe.Stop("record");'),
            ("FreeSid(sid);", 'Console.Error.WriteLine(profile); Probe.Stop("profile");'),
            (r'if (!CreateDirectoryW(@"\\?\" + folder.FullName, 0)) return false;', 'Probe.Stop("folder");'),
        ):
            if source.count(point) != 1:
                raise AssertionError("Missing or ambiguous allocation point: " + point)
            source = source.replace(point, point + "\n" + after)
        source = source.replace("int hr = CreateAppContainerProfile(",
                                'Probe.Stop("occupied"); int hr = CreateAppContainerProfile(')
        source = source.replace("Path.GetRandomFileName()", '"constant.xyz"')
        (build / "ModelProfiles.cs").write_text(source, encoding="utf-8")
        subprocess.run(["dotnet", "build", "-c", "Release"], cwd=build, timeout=90, check=True,
                       stdout=subprocess.PIPE)
        cls.dll = build / "bin/Release/net10.0/Probe.dll"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / "sl-model-constant.xyz"
        self.packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"

    def probe(self, stage, area):
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(area), TMP=str(area))
        return subprocess.run([shutil.which("dotnet"), self.dll, stage], cwd=area, env=env,
                              capture_output=True, input=b"\x01\x02", timeout=25)

    def test_interruption_before_offer(self):
        for phase, state in (("record", "NO_VISIBLE_PATHS"), ("profile", "PACKAGE_ONLY"), ("folder", "BOTH")):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory(dir=self.home) as area:
                result = self.probe(phase, area)
                name = result.stderr.decode("ascii").strip()
                if name:
                    self.assertRegex(name, r"^StrategyLab\.[0-9a-f]{32}$")
                try:
                    self.assertEqual(result.returncode, 73)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(bool(name), phase != "record")
                    if name:
                        self.assertTrue((self.packages / name).is_dir())
                    self.assertEqual((Path(area) / self.folder.name).is_dir(), phase == "folder")
                    check = subprocess.run(
                        [sys.executable, "-I", "-B", ROOT / "checks/profile_leases.py", "--temp", area],
                        capture_output=True, timeout=10)
                    self.assertEqual(check.stderr, b"")
                    self.assertEqual(check.returncode, 1, check.stdout)
                    self.assertEqual(json.loads(check.stdout), {"status": "REVIEW", "counts": {state: 1}})
                finally:
                    # Only release the name received from our private child
                    # after successful creation, never a name from a file.
                    if name and result.returncode == 73:
                        self.assertEqual(delete_profile(name), 0)
                        self.assertFalse((self.packages / name).exists())

    def test_existing_record_blocks_allocation(self):
        result = self.probe("occupied", self.home)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")  # Native creation was never reached.
        marker, = self.home.iterdir()
        self.assertRegex(marker.name, r"^sl-owner-[0-9a-f]{32}\.lease$")
        self.assertEqual(marker.read_bytes(), b"preserve")

    def test_existing_workspace_is_never_adopted(self):
        self.folder.mkdir()
        sentinel = self.folder / "keep"
        sentinel.write_bytes(b"untouched")
        result = self.probe("collision", self.home)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout, b"")
        name = result.stderr.decode("ascii").strip()
        self.assertRegex(name, r"^StrategyLab\.[0-9a-f]{32}$")
        self.assertFalse((self.packages / name).exists())
        self.assertEqual(sentinel.read_bytes(), b"untouched")
        self.assertEqual(list(self.home.iterdir()), [self.folder])
