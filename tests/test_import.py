"""Black-box tests for the Release build of the .NET daily importer."""

import csv
import hashlib
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DLL = ROOT / "apps/StrategyLab.Data/bin/Release/net10.0/StrategyLab.Data.dll"
EXAMPLE = (ROOT / "tests/fixtures/daily.csv").read_bytes()
HEADER, FIRST, SECOND, LAST = EXAMPLE.decode().splitlines()


class CsvTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.infile = Path(work.name) / "prices.csv"
        self.infile.write_bytes(EXAMPLE)
        self.out = Path(work.name) / "snapshots"

    def invoke(self, until="2024-03-02", expected=0):
        cmd = ["dotnet", str(DLL), "import", str(self.infile), until, str(self.out)]
        p = subprocess.run(cmd, capture_output=True, timeout=20)
        self.assertEqual(p.returncode, expected, (p.stdout, p.stderr))
        return json.loads(p.stdout if expected == 0 else p.stderr)

    def test_manifest_and_volume(self):
        m = self.invoke()
        path = self.out / m["id"]
        self.assertEqual(m, json.loads((path / "manifest.json").read_bytes()))
        self.assertEqual(m["rows"], 3)
        self.assertEqual(m["zero_volume_days"], 1)
        self.assertEqual((path / "source.csv").read_bytes(), EXAMPLE)
        for name in ("source", "bars"):
            data = (path / (name + ".csv")).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), m[name + "_sha256"])
        with (path / "bars.csv").open(encoding="utf8") as infile:
            rows = list(csv.DictReader(infile))
        self.assertEqual([r["tradable"] for r in rows], ["true", "true", "false"])
        self.assertEqual(rows[1]["day_utc"], "2024-02-29")

    def test_bad_rows_never_published(self):
        errors = [
            ("GAP", [FIRST, LAST]),
            ("CONFLICT", [FIRST, FIRST.replace("8.1", "12")]),
            ("ORDER", [SECOND, FIRST]),
            ("PRICE", [FIRST.replace("100", "NaN")]),
            ("PRICE", [FIRST.replace("100", "0")]),
            ("OHLC_RANGE", [FIRST.replace("110", "99")]),
            ("VOLUME", [FIRST.replace("8.1", "-1")]),
            ("VOLUME", [FIRST.replace("8.1", "")]),
            ("DATE", [SECOND.replace("2024", "2023")]),
            ("MIXED_SERIES", [FIRST, SECOND.replace("SIM", "ALT")]),
            ("INSTRUMENT", [FIRST.replace("DEMO", "=X")]),
            ("COLUMNS", [FIRST + ",1"]),
            ("EMPTY", []),
        ]
        for code, rows in errors:
            with self.subTest(code=code, rows=rows):
                self.infile.write_bytes(("\n".join([HEADER] + rows) + "\n").encode())
                response = self.invoke(expected=3)
                self.assertEqual(response["error"], code)
                self.assertGreaterEqual(response["line"], 1)
                self.assertFalse(self.out.exists())

    def test_closed_day_only(self):
        self.assertEqual(self.invoke("2024-03-01", 3)["error"], "NOT_CLOSED")
        self.assertFalse(self.out.exists())

    def test_duplicates(self):
        self.infile.write_bytes(
            EXAMPLE.rstrip() + b"\n" + SECOND.encode() + b"\n" + LAST.encode()
        )
        m = self.invoke()
        self.assertEqual((m["duplicates"], m["rows"]), (2, 3))

    def test_repeated_parallel_import(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ms = list(pool.map(lambda _: self.invoke(), range(4)))
        self.assertTrue(all(m == ms[0] for m in ms))
        self.assertEqual(self.invoke(), ms[0])
        self.assertEqual(len(list(self.out.iterdir())), 1)

    def test_revision_preserves_previous(self):
        a = self.invoke()
        self.infile.write_bytes(EXAMPLE.replace(b"8.1", b"8.2"))
        b = self.invoke()
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual((self.out / a["id"] / "source.csv").read_bytes(), EXAMPLE)

    def test_reject_corrupt_snapshot(self):
        m = self.invoke()
        bars = self.out / m["id"] / "bars.csv"
        bars.write_bytes(b"corrupt")
        self.assertEqual(self.invoke(expected=3)["error"], "SNAPSHOT_CONFLICT")
        self.assertEqual(bars.read_bytes(), b"corrupt")


if __name__ == "__main__":
    unittest.main()
