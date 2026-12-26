"""L46. Run both grid modes in a disposable Windows AppContainer."""

from contextlib import ExitStack
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision
from search import FIXED

if sys.platform == "win32":
    import model_windows as sandbox

ROOT = Path(__file__).resolve().parents[1]
MODULES = ("atomic_directory", "contracts", "dataset", "history", "indicators", "lab", "lean_sma",
           "portfolio", "qt_reference", "search", "search_checkpoint", "search_storage", "vision")
EXPLORE = dict(mode="explore", symbol="ALL", family="sma", min=20, max=50, step=10)

# Executed only in the temporary runtime. All relative names are fixed by the test.
ENTRY = """
import _winapi as win
import json
import os
import sys
from pathlib import Path
from model_windows import _verify_container

_verify_container()
sys.path.insert(0, str(Path.cwd() / "src"))
import search


def denied(path, access):
    try:
        # Request only the individual data right. Never create or truncate a file.
        handle = win.CreateFile(str(path), access, 7, 0, win.OPEN_EXISTING, 0, 0)
    except PermissionError as error:
        if error.winerror != 5:
            raise
        return True
    win.CloseHandle(handle)
    return False


request = json.loads(Path("inputs.json").read_bytes())
files = request["files"]
print(json.dumps({
    "write": [denied(item, 2) for item in files],
    "append": [denied(item, 4) for item in files],
    "read": [denied(item, 1) for item in request["neighbors"]],
    "control": [denied("study/search/marker", mode) for mode in (1, 2, 4)],
    "executeDenied": denied("study/search/marker", 32),
    "setting": "STRATEGYLAB_PASSWORD" in os.environ,
}), flush=True)
sys.argv = ["search.py", "worker", "--root", "study"]
sys.exit(search.main())
"""


def create_output(path, sid):
    # Only this new directory is writable. Allow renaming and deleting staged
    # children. Grant traversal (0x20) to directories only, not execute on files.
    with ExitStack() as cleanup:
        name = sandbox.w.LPWSTR()
        sandbox.check(sandbox.sid_text(sid, sandbox.ref(name)))
        cleanup.callback(sandbox.free, name)
        descriptor = sandbox.P()
        sddl = (f"D:P(A;OICI;FA;;;{sandbox.user_sid()})(A;OICI;FRFW;;;{name.value})"
                f"(A;CI;0x20;;;{name.value})(A;OICIIO;SD;;;{name.value})S:(ML;OICI;NW;;;LW)")
        sandbox.check(sandbox.to_descriptor(sddl, 1, sandbox.ref(descriptor), None))
        cleanup.callback(sandbox.free, descriptor)
        security = sandbox.Attributes(sandbox.c.sizeof(sandbox.Attributes), descriptor, False)
        sandbox.check(sandbox.make_dir(str(path), sandbox.ref(security)))


def stage_worker(folder):
    import pandas
    sandbox.runtime(folder)
    (folder / "entry.py").rename(folder / "model_windows.py")
    (folder / "agents_lab.py").unlink()
    (folder / "entry.py").write_text(ENTRY, encoding="utf-8")
    packages = Path(pandas.__file__).resolve().parents[1]
    for name in ("pandas", "pandas.libs", "dateutil", "pytz"):
        for path in sandbox._modules(packages / name, {".py", ".pyd", ".dll"}):
            dest = folder / path.relative_to(packages)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    if (packages / "six.py").is_file():  # Earlier python-dateutil releases.
        shutil.copyfile(sandbox._direct(packages / "six.py"), folder / "six.py")
    (folder / "src").mkdir()
    for module in MODULES:
        path = sandbox._direct(ROOT / "src" / (module + ".py"))
        shutil.copyfile(path, folder / "src" / path.name)
    (folder / "protocol").mkdir()
    plan = Path("protocol/search-v1.json")
    shutil.copyfile(sandbox._direct(ROOT / plan), folder / plan)


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class GridContainer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        subprocess.run(["dotnet", "build", ROOT / "apps/StrategyLab.Data", "-c", "Release"],
                       check=True, stdout=subprocess.PIPE, timeout=90)

    def test_isolated_grids_match_controls_and_deny_extra_access(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        neighbors = [home / "operator.txt", home / "separate.txt"]
        for path in neighbors:
            path.write_bytes(b"SYNTHETIC")
        first, second = home / "first", home / "second"
        with sandbox.container(first) as sid:
            report = self.run_grid(first, sid, EXPLORE, neighbors)
            # Keep the first profile and its actual report alive while testing
            # the second one. A missing file is not an access denial.
            with sandbox.container(second) as other:
                self.run_grid(second, other, FIXED, neighbors + [report / "summary.json"])

    def run_grid(self, folder, sid, spec, neighbors):
        validation = spec["mode"] == "validation"
        reference = folder.parent / spec["mode"]
        data = reference / "validation" if validation else reference
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(data, validation=validation)
        request = reference / "request.json"
        request.write_bytes(json.dumps(dict(spec=spec, dataset=version)).encode())
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP")
               if k in os.environ}
        env["OPENBLAS_NUM_THREADS"] = "1"
        result = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", ROOT / "src/search.py",
             "worker", "--root", reference],
            input=request.read_bytes(), env=env, capture_output=True, check=True, timeout=90)
        digest = dataset.require_id(result.stdout.decode().splitlines()[-1])
        baseline = reference / "search" / digest
        expected = {path.name: path.read_bytes() for path in baseline.iterdir()}
        self.assertEqual(len(expected), 38 if validation else 9)
        self.assertEqual(vision.sha(expected["summary.json"]), digest)
        summary = json.loads(expected["summary.json"])
        self.assertEqual(summary["spec"], spec)
        self.assertEqual(summary["dataset"], version)
        self.assertEqual(len(summary["rows"]), 36 if validation else 8)
        for row in summary["rows"]:
            self.assertEqual(vision.sha(expected[row["id"] + ".json"]), row["hash"])
        if validation:
            self.assertEqual(vision.sha(expected["bootstrap.json"]), summary["bootstrap"])

        stage_worker(folder)
        study = folder / "study"
        snapshot = study / "validation" if validation else study
        for name in ("versions", "snapshots"):
            shutil.copytree(data / name, snapshot / name)
        inputs = sorted(path for path in study.rglob("*") if path.is_file())
        self.assertEqual(len(inputs), 8)
        inputs.append(folder / "src/search.py")
        saved = {path: path.read_bytes() for path in inputs + neighbors}
        (folder / "inputs.json").write_text(json.dumps({
            "files": [p.relative_to(folder).as_posix() for p in inputs],
            "neighbors": [os.path.relpath(p, folder) for p in neighbors],
        }), encoding="ascii")
        create_output(study / "search", sid)
        control = study / "search/marker"
        control.write_bytes(b"TEST")
        # A full validation grid has a larger test budget than one model call.
        with (request.open("rb") as source,
              patch.dict(os.environ, {"STRATEGYLAB_PASSWORD": "TEST"}),
              patch.object(sandbox, "WALL_SECONDS", 90)):
            lines = sandbox.launch(folder, sid, source).splitlines()
        self.assertEqual(json.loads(lines[0]), {
            "write": [True] * 9, "append": [True] * 9,
            "read": [True] * len(neighbors), "control": [False] * 3,
            "executeDenied": True, "setting": False,
        })
        self.assertEqual(control.read_bytes(), b"TEST")
        self.assertEqual(lines[-1].decode(), digest)
        report = study / "search" / digest
        self.assertEqual({p.name for p in report.iterdir()}, set(expected))
        for name, body in expected.items():
            self.assertEqual((report / name).read_bytes(), body, name)
        for path, body in saved.items():
            with path.open("r+b") as owner:
                self.assertEqual(owner.read(), body)
        return report
