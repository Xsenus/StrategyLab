"""Package one clean Git revision and pinned dependencies for offline installation."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import urlopen
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
FILES = ("Stand.ps1", "START.html", "New-Databases.sql")
WHEEL = re.compile(r"(?:win311|linux311)/([a-z0-9_]+)-([0-9.]+)-[\w.-]+\.whl", re.ASCII)
NUGET = re.compile(r"nuget/([a-z0-9.-]+?)\.(\d+\.\d+\.\d+)\.nupkg")


def git(root, *args):
    return subprocess.check_output(
        ["git", *args], cwd=root,
        env=dict(os.environ, GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1"),
    )


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def package_url(name, indices):
    filename = name.split("/")[1]
    if match := NUGET.fullmatch(name):
        project, version = match.groups()
        return f"https://api.nuget.org/v3-flatcontainer/{project}/{version}/{filename}"
    project, version = WHEEL.fullmatch(name).groups()
    project = project.replace("_", "-")
    key = (project, version)
    if key not in indices:
        with urlopen(f"https://pypi.org/pypi/{project}/{version}/json", timeout=60) as response:
            indices[key] = {row["filename"]: row["url"] for row in json.load(response)["urls"]}
    url = indices[key].get(filename, "")
    parts = urlsplit(url)
    if (parts.scheme, parts.netloc) != ("https", "files.pythonhosted.org"):
        raise ValueError(f"Missing or invalid PyPI URL for {filename}")
    return url


def packages(payload, pins, cache):
    indices = {}
    for name, expected in pins.items():
        if (".." in name or not (NUGET.fullmatch(name) or WHEEL.fullmatch(name))
                or not re.fullmatch("[a-f0-9]{64}", expected)):
            raise ValueError("Invalid package pin")
        target = payload / name
        target.parent.mkdir(exist_ok=True)
        if cache is None:
            with urlopen(package_url(name, indices), timeout=90) as response, target.open("xb") as output:
                shutil.copyfileobj(response, output)
        else:
            source = cache / name
            if source.is_symlink() or source.parent.is_symlink() or not source.is_file():
                raise ValueError(f"Expected regular cached package {name}")
            shutil.copyfile(source, target)
        if digest(target) != expected:
            raise ValueError(f"SHA-256 mismatch for {name}")


def build(root, output, cache):
    if output.suffix.lower() != ".zip" or output.resolve().is_relative_to(root):
        raise ValueError("Choose a .zip outside the checkout")
    if output.exists() or output.is_symlink():
        raise FileExistsError("Output already exists")
    if git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("A full Git clone is required")
    revision = git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if not re.fullmatch("[a-f0-9]{40}", revision) or git(root, "status", "--porcelain"):
        raise ValueError("Use a clean Git checkout")
    with TemporaryDirectory(dir=output.parent) as temp:
        workspace = Path(temp)
        kit = workspace / "kit"
        payload = kit / "Payload"
        payload.mkdir(parents=True)
        for name in FILES:
            (kit / name).write_bytes(git(root, "show", f"{revision}:stand/{name}"))
        (kit / "REVISION.txt").write_bytes((revision + "\n").encode("ascii"))
        pins = json.loads(git(root, "show", f"{revision}:stand/packages.json"))
        packages(payload, pins, cache)

        # Give the pinned commit a portable main ref without touching the user's branches.
        repo = workspace / "source.git"
        git(workspace, "init", "-q", "--bare", "--initial-branch=main", str(repo))
        git(repo, "fetch", "-q", "--no-tags", str(root), f"{revision}:refs/heads/main")
        git(repo, "bundle", "create", str(payload / "main.bundle"), "refs/heads/main")

        archive = workspace / "stand.zip"
        manifest = []
        with ZipFile(archive, "x") as bundle:
            for path in sorted(kit.rglob("*")):
                if path.is_file():
                    relative = path.relative_to(kit).as_posix()
                    manifest.append(f"{digest(path)}  {relative}\n")
                    bundle.write(path, relative)
            bundle.writestr("SHA256SUMS.txt", "".join(manifest))
        result = dict(revision=revision, sha256=digest(archive), packages=len(pins))
        os.link(archive, output)  # Publish only the completed ZIP, without replacing an existing file.
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--download", action="store_true", help="Fetch pinned packages from PyPI and NuGet")
    source.add_argument("--cache", type=Path, help="Read packages from a previous Payload directory offline")
    args = parser.parse_args()
    try:
        result = build(ROOT, args.output.absolute(), args.cache)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Stand build failed: {exc}")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
