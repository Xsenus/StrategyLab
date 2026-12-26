"""Run the drill's comparison projection on synthetic archives without a database."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1] / "apps" / "StrategyLab.Web"


class RegistryComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copyfile(WEB / "RegistryComparison.cs", work / "RegistryComparison.cs")
        (work / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
</Project>""", encoding="ascii")
        (work / "Program.cs").write_text("""
using System.Text.Json;
using var doc = JsonDocument.Parse(Console.In.ReadToEnd());
try { Console.Write(RegistryComparison.Ordered(doc.RootElement)); }
catch (JsonException) { return 3; }
return 0;
""", encoding="ascii")
        subprocess.run(["dotnet", "build", "-c", "Release", "-p:NuGetAudit=false"], cwd=work,
                       check=True, stdout=subprocess.PIPE, timeout=90)
        cls.dll = work / "bin" / "Release" / "net10.0" / "Probe.dll"

    def project(self, archive, code=0):
        result = subprocess.run(["dotnet", self.dll], input=json.dumps(archive).encode(),
                                capture_output=True, timeout=15)
        self.assertEqual((result.returncode, result.stderr), (code, b""))
        if code:
            self.assertEqual(result.stdout, b"")
        else:
            return json.loads(result.stdout)

    def test_only_top_level_rows_are_ordered_and_no_fields_are_dropped(self):
        jobs = [dict(id=lead + "0000000-0000-0000-0000-000000000001",
                     spec=dict(results=[3, 1, 2], jobs=[2, 1]), error=None, extra=lead)
                for lead in "78f"]
        results = [dict(fingerprint=lead * 64, variants=1, extra=[2, 1]) for lead in "09a"]
        expected = dict(schema=1, jobs=jobs, results=results, unexpected=dict(value=True))
        for left in (jobs, jobs[::-1]):
            for right in (results, results[::-1]):
                with self.subTest(first=left[0]["id"], key=right[0]["fingerprint"]):
                    self.assertEqual(self.project(dict(expected, jobs=left, results=right)), expected)
        duplicate = dict(expected, jobs=jobs + [jobs[-1]])
        self.assertEqual(self.project(duplicate), duplicate)
        self.assertNotEqual(self.project(dict(expected, results=results[:-1])), expected)

    def test_bad_rows_do_not_get_repaired_for_comparison(self):
        for bad in (dict(jobs={}), dict(jobs=[{}]), dict(results=[None]),
                    dict(jobs=[dict(id=123)]), dict(results=[dict(fingerprint=None)])):
            with self.subTest(bad=bad):
                self.project(dict(dict(schema=1, jobs=[], results=[]), **bad), code=3)


if __name__ == "__main__":
    unittest.main()
