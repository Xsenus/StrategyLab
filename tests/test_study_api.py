"""Exercise the ASP.NET handlers with disposable metadata and no database or listener."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
WEB = TESTS.parent / "apps" / "StrategyLab.Web"
PLAN = (TESTS.parent / "protocol/search-v1.json").read_bytes()
PROTOCOL = sha256(PLAN).hexdigest()


def build_probe(root):
    (root / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
  <ItemGroup>
    <EmbeddedResource Include="search-v1.json" LogicalName="search-v1.json" />
  </ItemGroup>
</Project>""", encoding="ascii")
    (root / "search-v1.json").write_bytes(PLAN)
    for src in [WEB / "StudyApi.cs", WEB / "Contracts.cs", WEB / "StudyFreeze.cs",
                WEB / "ReviewEvidence.cs", WEB / "DisclosureDenials.cs", TESTS / "study_probe.cs"]:
        (root / src.name).write_bytes(src.read_bytes())
    build = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=root,
                           text=True, capture_output=True, timeout=90)
    if build.returncode:
        raise AssertionError(build.stdout + build.stderr)
    return root / "bin/Release/net10.0/Probe.dll"


def run_probe(dll, root, *args):
    result = subprocess.run(["dotnet", str(dll), PROTOCOL, *args], cwd=root,
                            text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout.strip()


def encoded(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def fixture(root, change=None, empty=False):
    """Match Python's compact report and pretty packet, with a tie at the p cutoff."""
    plan = json.loads(PLAN)
    dataset, replay = "a" * 64, "b" * 64
    details, cases, rows = {}, [], []
    for symbol in plan["instruments"]:
        for family, periods in plan["families"].items():
            for n in periods:
                for pct in plan["multipliers_pct"]:
                    period, core = (n * pct + 50) // 100, pct == 100
                    rule = dict(family=family, period=period, bps=10)
                    cases.append(dict(symbol=symbol, rule=rule, bars=1095, issues=[]))
                    key = f"{symbol[:3]}-{family}-{period}"
                    details[key] = encoded(dict(id=key))
                    passing = core and not empty and period == 20
                    status = "REVIEW" if passing else "REJECTED" if core else "NEIGHBOR"
                    edge = 1 if key == "BTC-sma-20" else 2
                    rows.append(dict(id=key, hash=sha256(details[key]).hexdigest(), symbol=symbol,
                                     family=family, period=period, core=core, cycles=30, fills=61,
                                     turnover=8 if key == "BTC-momentum-20" else 4,
                                     edge=edge, stress=1 if passing else -1, dd=12, holdDD=12,
                                     windows=[1, 2, 1, 1, -1, -1], wins=4, status=status,
                                     reasons=[] if passing else ["test"], p={"14": .05, "7": .05, "28": .05}))
    order = [] if empty else ["ETH-momentum-20", "ETH-sma-20", "BTC-momentum-20", "BTC-sma-20"]
    packet = dict(schema=1, protocol=PROTOCOL, metric=plan["primary"], criteria=plan["criteria"],
                  order=plan["sort"], dataset=dataset, lean=replay, eligible=order,
                  selected=None if empty else copy.deepcopy(next(r for r in rows if r["id"] == order[0])),
                  independent_review=None, disclosure_authorized=False,
                  status="NO_CANDIDATE" if empty else "PENDING_REVIEW")
    comparison = dict(status="MATCH", mode="validation", dataset=dataset, replay=replay,
                      first_error=None, tolerance_usdt=.01, differences=0, scenarios=36, bars=39420, cases=cases)
    bootstrap = {str(k): [.001] * 99 + [0.] * 1900 for k in (7, 14, 28)}
    spec = dict(mode="validation", symbol="ALL", family="all", min=20, max=120, step=10)
    summary = dict(spec=spec, dataset=dataset, protocol=PROTOCOL, fingerprint="f" * 64, rows=rows,
                   first="2021-01-01", last="2023-12-31", days=1095)
    summary["windows"] = [[f"{year - 2}-{start}", f"{year}-{start}", f"{year}-{stop}"]
                          for year in (2021, 2022, 2023)
                          for start, stop in (("01-01", "06-30"), ("07-01", "12-31"))]
    if change:
        change(packet, summary, comparison, bootstrap)
    details["bootstrap"] = encoded(bootstrap)
    summary["bootstrap"] = sha256(details["bootstrap"]).hexdigest()
    details["summary"] = encoded(summary)
    packet["search"] = sha256(details["summary"]).hexdigest()
    search = root / "search" / packet["search"]
    search.mkdir(parents=True)
    for name, data in details.items():
        (search / (name + ".json")).write_bytes(data)
    packet["comparison"] = sha256(encoded(comparison)).hexdigest()
    folder = root / "reports/comparison" / packet["comparison"]
    folder.mkdir(parents=True)
    (folder / "comparison.json").write_bytes(encoded(comparison))
    review = root / "reports/review" / PROTOCOL
    review.mkdir(parents=True)
    (review / "packet.json").write_text(json.dumps(packet, sort_keys=True, indent=2), encoding="utf-8")


class StudyApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.dll = build_probe(Path(temp.name))

    def test_repeated_disclosure_requests_only_write_sanitized_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "synthetic"
            self.assertIn("DENIALS_PASS", run_probe(self.dll, tmp, "denials"))
            self.assertEqual(list(root.iterdir()), [root / "disclosure-denials"])
            records = list((root / "disclosure-denials").iterdir())
            self.assertEqual(len(records), 10)
            attempts = set()
            for path in records:
                raw = path.read_bytes()
                self.assertEqual(path.name, sha256(raw).hexdigest() + ".json")
                entry = json.loads(raw)
                self.assertEqual(entry["protocol"], PROTOCOL)
                self.assertIs(entry["disclosureAuthorized"], False)
                self.assertIs(entry["holdoutRead"], False)
                self.assertNotIn(b"PRIVATE", raw)
                attempts.add(entry["attempt"])
            self.assertEqual(len(attempts), len(records))
            self.assertIn("DENIAL_READ_PASS", run_probe(self.dll, tmp, "read-denial", records[0].stem))

    def test_redirected_denial_folder_fails_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "synthetic"
            root.mkdir()
            other = Path(tmp) / "other"
            other.mkdir()
            try:
                (root / "disclosure-denials").symlink_to(other, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"Directory links unavailable: {error.errno}")
            self.assertIn("DENIAL_BLOCKED", run_probe(self.dll, tmp, "denial-unavailable"))
            self.assertFalse(list(other.iterdir()))

    def test_routes_and_pinned_snapshot(self):
        generator = (TESTS.parent / "src/search.py").read_text(encoding="utf-8")
        self.assertIn(f'PLAN_SHA = "{PROTOCOL}"', generator.splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("STUDY_ROUTES_PASS", run_probe(self.dll, tmp))

    def test_previous_nights_across_snapshots_reject_missing_duplicate_or_changed_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("STUDY_HISTORY_PASS", run_probe(self.dll, tmp, "history"))

    def test_freeze_race_replay_and_ranking(self):
        for empty in (True, False):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "synthetic"
                fixture(root, empty=empty)
                result = json.loads(run_probe(self.dll, tmp, "accept"))
                proof = (root / "studies/freezes" / (PROTOCOL + ".json")).read_bytes()
                self.assertEqual(result["sha256"], sha256(proof).hexdigest())
                self.assertEqual(result["freeze"], json.loads(proof))
                self.assertEqual(result["freeze"]["candidate"], None if empty else "ETH-momentum-20")
                self.assertEqual(result["freeze"]["status"], "NO_CANDIDATE" if empty else "PENDING_REVIEW")
                self.assertIs(result["freeze"]["disclosureAuthorized"], False)

    def test_refuse_rehashed_evidence(self):
        for label, change in {
            "permission": lambda p, *_: p.update(disclosure_authorized=True),
            "approval": lambda p, *_: p.update(independent_review=True),
            "period type": lambda p, *_: p["selected"].update(period=20.0),
            "other winner": lambda p, s, *_: p.update(selected=next(
                row for row in s["rows"] if row["id"] == p["eligible"][1])),
            "metric": lambda p, *_: p["selected"].update(edge=3),
            "order": lambda p, *_: p["eligible"].reverse(),
            "false refusal": lambda p, *_: p.update(status="NO_CANDIDATE", eligible=[], selected=None),
            "criteria": lambda p, *_: p["criteria"].update(min_cycles=30.0),
            "replay": lambda p, *_: p.update(lean="c" * 64),
            "grid": lambda p, s, *_: s["rows"][0].update(core=True),
            "folds": lambda p, s, *_: s["rows"][0]["windows"].pop(),
            "window date": lambda p, s, *_: s["windows"][-1].__setitem__(2, "2024-01-01"),
            "pass": lambda p, s, *_: s["rows"][1].update(cycles=29, fills=58),
            "mark-only": lambda p, s, *_: s["rows"][0].update(cycles=547, fills=1095),
            "mismatched fills": lambda p, s, *_: s["rows"][0].update(fills=62),
            "fractional fills": lambda p, s, *_: s["rows"][0].update(fills=61.0),
            "bootstrap": lambda p, s, c, b: b["28"].__setitem__(0, 0.),
            "case": lambda p, s, c, b: c["cases"].__setitem__(0, c["cases"][1]),
            "extra parameter": lambda p, s, c, b: c["cases"][4]["rule"].update(lag=2),
            "issue": lambda p, s, c, b: c["cases"][7]["issues"].append({}),
            "bps": lambda p, s, c, b: c["cases"][0]["rule"].update(bps=10.0),
            "bars": lambda p, s, c, b: c["cases"][-1].update(bars=1095.0),
            "differences": lambda p, s, c, b: c.update(differences=False),
        }.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                fixture(Path(tmp) / "synthetic", change)
                self.assertEqual(run_probe(self.dll, tmp, "reject"), "REFUSED")

    def test_refuse_duplicate_packet_property(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "synthetic"
            fixture(root)
            path = root / "reports/review" / PROTOCOL / "packet.json"
            path.write_bytes(b'{"schema":1,' + path.read_bytes()[1:])
            self.assertEqual(run_probe(self.dll, tmp, "reject"), "REFUSED")
