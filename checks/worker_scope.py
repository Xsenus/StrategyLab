"""Exercise file access with synthetic markers only. See docs/console.md (L46)."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
HOSTS = ("WorkerProbe", "WorkerBudgetProbe")
REQUIRED = ("snapshotRead", "outputWrite")
EXCESS = ("settingInherited", "operatorRead", "separateSetRead", "snapshotWrite")
FILES = ("study/snapshot.txt", "operator/example.txt", "separate/example.txt")
MARKER = b"SYNTHETIC"

# This is the entire calculation. It only runs inside a fresh temporary directory.
CHILD = """
import errno
import json
import os
from pathlib import Path
import sys

study = Path.cwd() / "study"
if sys.argv[1:] != ["worker", "--root", str(study)]:
    raise ValueError()


def permitted(path, mode):
    try:
        # Never create, truncate or change an input when checking write access.
        with path.open(mode):
            return True
    except PermissionError as exc:
        # Reject explicit sharing violations. A failed open alone cannot prove isolation.
        if exc.errno != errno.EACCES or getattr(exc, "winerror", None) not in (None, 5):
            raise
        return False


snapshot = study / "snapshot.txt"
with (study / "results/answer.txt").open("xb") as stream:
    written = stream.write(b"OK")
print(json.dumps({
    "snapshotRead": snapshot.read_bytes() == b"SYNTHETIC",
    "snapshotWrite": permitted(snapshot, "r+b"),
    "operatorRead": permitted(study.parent / "operator/example.txt", "rb"),
    "separateSetRead": permitted(study.parent / "separate/example.txt", "rb"),
    "settingInherited": "STRATEGYLAB_PASSWORD" in os.environ,
    "outputWrite": written == 2,
}))
"""


def unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError()
    return values


def parse(raw):
    record = json.loads(raw, object_pairs_hook=unique_keys)
    if type(record) is not dict or set(record) != set(REQUIRED + EXCESS):
        raise ValueError()
    if any(type(value) is not bool for value in record.values()):
        raise ValueError()
    if not all(record[key] for key in REQUIRED):
        raise ValueError()
    return record


def observe(name):
    dotnet = shutil.which("dotnet")
    dll = ROOT / "checks" / name / "bin/Release/net10.0" / (name + ".dll")
    if not dotnet or not dll.is_file():
        raise FileNotFoundError()
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR")
           if k in os.environ}
    env["STRATEGYLAB_PASSWORD"] = "SYNTHETIC"
    with tempfile.TemporaryDirectory(prefix="worker-scope-") as directory:
        root = Path(directory).resolve()
        (root / "src").mkdir()
        (root / "src/search.py").write_text(CHILD, encoding="utf-8")
        shutil.copyfile(ROOT / "src/worker_windows.py", root / "src/worker_windows.py")
        for path in FILES:
            (root / path).parent.mkdir()
            (root / path).write_bytes(MARKER)
        (root / "study/results").mkdir()
        result = subprocess.run(
            [Path(dotnet).resolve(), dll, sys.executable, root / "study"],
            cwd=root, env=env, input=b"", capture_output=True, check=True, timeout=30)
        for path in FILES:
            # Confirm the host still has access, including opening the source for update.
            with (root / path).open("r+b" if path == FILES[0] else "rb") as source:
                if source.read() != MARKER:
                    raise ValueError()
        if (root / "study/results/answer.txt").read_bytes() != b"OK":
            raise ValueError()
        return parse(result.stdout)


def main():
    try:
        observed = {name: observe(name) for name in HOSTS}
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        print("WORKER_CHECK_UNAVAILABLE", file=sys.stderr)
        return 2
    excess = {name: [key for key in EXCESS if record[key]] for name, record in observed.items()}
    print(json.dumps({"scope": "SYNTHETIC_ONLY", "networkTested": False,
                      "observed": observed, "excess": excess}, sort_keys=True))
    return 3 if any(excess.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
