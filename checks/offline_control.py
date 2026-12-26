"""Verify the frozen synthetic control from a clean directory, without a registry."""

import argparse
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import sysconfig
import tempfile
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
# Preserve the original experiment and tables from 9d74310. The only approved
# input change is the addition of the LEAN adapter attribution in 7e30017.
SAMPLE = "d7a759f4f15910e4a04c8af0d4e16b330256f4fe15e8d0acbdac754017106a22"
SOURCES_L33 = "158dff873bf6f9330104a57621ac982e2d4c6fb2149fdf56749d919b375aa42c"
LICENSES = {
    "licenses/LEAN.txt": "f715cd98ee505c21b8dfeea567bb35609b9ffc32b1c40887010a923a88a518d6",
    "licenses/BODILA.txt": "513ed1bf55fefa582e687633589ceea9d5fd15601bd76425f65c39e6e4ee489e",
}

# The child sees only the seven verified inputs and the installed environment.
# The reference tables never enter the calculation directory.
CONTROL = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "src"))
from lab import run
run(Path("result"))
"""


class Rejected(ValueError):
    def __init__(self, code, member=None, **details):
        super().__init__(code)
        self.details = dict(error=code, **details)
        if member:
            self.details["member"] = member


class WheelLayout(NamedTuple):
    lock: str
    digest: str
    interpreter: str
    site: str


WINDOWS = WheelLayout("checks/requirements-control-win311.txt",
                      "ff1d6ee40e6b2a83d0d441ca9b674eec45db5ea48ca7cdc6321a27efa343f757",
                      "Scripts/python.exe", "Lib/site-packages")
LINUX = WheelLayout("checks/requirements-control-linux311.txt",
                    "c8dca969be4c043c08d21303808a5aea660938bd0eb8d899d8edc99468c570cc",
                    "bin/python", "lib/python3.11/site-packages")


def wheel_layout():
    if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 11):
        target = sysconfig.get_platform()
        if target == "win-amd64":
            return WINDOWS
        if target == "linux-x86_64":
            library, version = platform.libc_ver()
            fields = version.split(".")[:2]
            if (library == "glibc" and len(fields) == 2 and all(v.isdecimal() for v in fields)
                    and tuple(map(int, fields)) >= (2, 27)):
                return LINUX
    raise Rejected("CONTROL_PLATFORM", expected="CPython 3.11 Windows x64 or Linux x86-64 glibc >= 2.27")


def read(root, name, expected=None):
    # All member names come from this program or the pinned manifest.
    path = root
    for part in Path(name).parts:
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise Rejected("CONTROL_MISSING", name) from exc
        except NotADirectoryError as exc:
            raise Rejected("CONTROL_PATH", name) from exc
        kind = stat.S_ISREG if path == root / name else stat.S_ISDIR
        if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Rejected("CONTROL_PATH", name)
    data = path.read_bytes()
    if expected is not None and hashlib.sha256(data).hexdigest() != expected:
        raise Rejected("CONTROL_DIGEST", name)
    return data


def environment(venv=None):
    actual = {"Python": platform.python_version()}
    if sys.version_info[:2] != (3, 11):
        raise Rejected("CONTROL_VERSION", "Python", expected="3.11.x", actual=actual["Python"])
    for package, version in (("numpy", "2.4.4"), ("pandas", "2.2.2")):
        if venv is None:
            try:
                found = metadata.version(package)
            except metadata.PackageNotFoundError:
                found = None
        else:
            # Do not let a package on the host mask a missing local wheel.
            site = str(venv / wheel_layout().site)
            installed = list(metadata.Distribution.discover(name=package, path=[site]))
            found = installed[0].version if len(installed) == 1 else None
        if found != version:
            raise Rejected("CONTROL_VERSION", package, expected=version, actual=found)
        actual[package] = found
    return actual


def calculate(stage, venv=None):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR") if k in os.environ}
    env["OPENBLAS_NUM_THREADS"] = "1"
    python = sys.executable
    if venv is not None:
        python = venv / wheel_layout().interpreter
        env.update(TEMP=str(venv.parent), TMP=str(venv.parent), TMPDIR=str(venv.parent))
    try:
        job = subprocess.run([python, "-I", "-B", "-X", "utf8", "-c", CONTROL],
                             cwd=stage, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise Rejected("CONTROL_TIMEOUT") from exc
    if job.returncode:
        raise Rejected("CONTROL_RUN", exit_code=job.returncode)


def compare(stage, reference, tables, inputs, runtime):
    result = stage / "result"
    if {p.name for p in result.iterdir()} != {*tables, "manifest.json", "experiment.json"}:
        raise Rejected("CONTROL_CONTENTS")
    for name, original in tables.items():
        if read(stage, "result/" + name) != original:
            raise Rejected("CONTROL_TABLE", name)
    read(stage, "result/experiment.json", inputs["experiment.json"])
    expected = dict(reference, Python=runtime["Python"], inputs=inputs)
    raw = read(stage, "result/manifest.json")
    if raw != (json.dumps(expected, indent=2) + "\n").encode("utf-8"):
        raise Rejected("CONTROL_MANIFEST", "manifest.json")


def destination_path(destination):
    if destination is not None:
        if os.path.lexists(destination) or not destination.parent.is_dir():
            raise Rejected("CONTROL_DESTINATION")
        destination = destination.parent.resolve(strict=True) / destination.name
    return destination


def verify(root, destination=None, *, venv=None):
    destination = destination_path(destination)
    reference = json.loads(read(root, "sample/manifest.json", SAMPLE))
    tables = {name: read(root, "sample/" + name, digest) for name, digest in reference["files"].items()}
    for name, digest in LICENSES.items():
        read(root, name, digest)
    inputs = dict(reference["inputs"])
    inputs["sources.json"] = SOURCES_L33
    runtime = environment(venv)
    parent = destination.parent if destination is not None else None
    with tempfile.TemporaryDirectory(prefix=".control-", dir=parent) as tmp:
        stage = Path(tmp)
        for name, digest in inputs.items():
            body = read(root, name, digest)
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_bytes(body)
        calculate(stage, venv)
        compare(stage, reference, tables, inputs, runtime)
        if destination is not None:
            # Use the same no-replacement operation as report recovery.
            sys.path.insert(0, str(ROOT / "src"))
            try:
                from atomic_directory import publish_new
                from vision import DataError
                try:
                    publish_new(stage / "result", destination, "CONTROL_DESTINATION")
                except DataError as exc:
                    raise Rejected("CONTROL_DESTINATION") from exc
            finally:
                sys.path.pop(0)
    return dict(status="CONTROL_VERIFIED", mode=reference["status"], runs=reference["runs"],
                bars_verified=reference["bars_verified"], files=reference["files"], runtime=runtime,
                reference_python=reference["Python"], sources_revision="7e30017", saved=destination is not None)


def wheel_control(wheels, destination):
    """Build a throwaway environment from a local directory for this platform."""
    layout = wheel_layout()
    if not wheels.is_dir():
        raise Rejected("CONTROL_WHEELS")
    lock = read(ROOT, layout.lock, layout.digest)
    parent = destination.parent if destination is not None else None
    with tempfile.TemporaryDirectory(prefix=".control-env-", dir=parent) as tmp:
        work = Path(tmp).resolve()
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        # CPython 3.11.0's automatic venv bootstrap uses -I and drops the
        # bytecode preference. Run ensurepip explicitly with a clean environment.
        # Its nested pip process also needs safe paths and no user site.
        env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work), PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1")
        (work / "lock.txt").write_bytes(lock)
        python = work / "venv" / layout.interpreter
        pip = [python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check"]
        for code, command in (
            ("CONTROL_VENV", [sys.executable, "-I", "-B", "-m", "venv", "--without-pip", "venv"]),
            ("CONTROL_VENV", [python, "-B", "-P", "-s", "-m", "ensurepip", "--upgrade", "--default-pip"]),
            ("CONTROL_WHEELS", [*pip, "install", "--no-cache-dir", "--no-index", "--only-binary=:all:",
                                "--require-hashes", "--find-links", wheels.resolve().as_uri(), "-r", "lock.txt"]),
            ("CONTROL_PACKAGES", [*pip, "check"]),
        ):
            try:
                status = subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            except subprocess.TimeoutExpired as exc:
                raise Rejected("CONTROL_TIMEOUT", code) from exc
            if status.returncode:
                raise Rejected(code)
        # Keep the deadline, diagnostics and publication in the parent.
        # Only the numerical calculation needs to run under the new interpreter.
        return verify(ROOT, destination, venv=work / "venv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, help="Publish five verified files to a new directory")
    parser.add_argument("--wheels", type=Path, help="Install local pinned wheels in a fresh x64 Windows or Linux venv")
    args = parser.parse_args()
    try:
        if args.wheels is not None:
            target = destination_path(args.destination)
            result = wheel_control(args.wheels, target)
        else:
            result = verify(ROOT, args.destination)
    except Rejected as exc:
        print(json.dumps(exc.details), file=sys.stderr)
        return 2
    except (OSError, ImportError, ValueError):
        print('{"error":"CONTROL_UNAVAILABLE"}', file=sys.stderr)
        return 3
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
