"""Trusted Windows grid bridge. Only the host opens the result store."""

import json
import os
from pathlib import Path
import shutil
import sys

from dataset import ROOT, read_dataset, require_id
from grid_exchange import Receiver
import model_windows as sandbox
from search import read_worker_request
from vision import DataError, SYMBOLS, sha

MODULES = ("contracts", "dataset", "grid_exchange", "history", "indicators", "lab",
           "lean_sma", "portfolio", "qt_reference", "search", "search_checkpoint",
           "search_storage", "vision")


RESEARCH_MODULES = ("research", "night_verifier", "verify_research", "idea_catalog", "research_exchange")


def stage_runtime(folder, *, research=False):
    import pandas
    sandbox.runtime(folder, include_model=False)
    packages = Path(pandas.__file__).resolve().parents[1]
    for name in ("pandas", "pandas.libs", "dateutil", "pytz"):
        for path in sandbox._modules(packages / name, {".py", ".pyd", ".dll"}):
            dest = folder / path.relative_to(packages)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    if (packages / "six.py").is_file():  # Earlier python-dateutil releases.
        shutil.copyfile(sandbox._direct(packages / "six.py"), folder / "six.py")
    src = sandbox._direct(ROOT / "src")
    (folder / "src").mkdir()
    for module in MODULES + (RESEARCH_MODULES if research else ()):
        path = sandbox._direct(src / (module + ".py"))
        shutil.copyfile(path, folder / "src" / path.name)
    shutil.copyfile(sandbox._direct(src / "model_windows.py"), folder / "model_windows.py")
    entry = "research_entry.py" if research else "grid_entry.py"
    shutil.copyfile(sandbox._direct(src / entry), folder / "entry.py")
    (folder / "protocol").mkdir()
    plan = sandbox._direct(ROOT / "protocol") / "search-v1.json"
    shutil.copyfile(sandbox._direct(plan), folder / "protocol" / plan.name)


def stage_dataset(root, folder, version, validation):
    source, target = root, folder / "study"
    if validation:
        source, target = sandbox._direct(source / "validation"), target / "validation"

    def copy(tree, identifier, name, digest):
        relative = Path(tree) / require_id(identifier) / name
        parent = sandbox._direct(sandbox._direct(source / tree) / identifier)
        body = sandbox._direct(parent / name).read_bytes()
        if sha(body) != require_id(digest):
            raise DataError("DIGEST_MISMATCH")
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        return body

    # Never enumerate the data root, follow latest or accept paths from a manifest.
    release = json.loads(copy("versions", version, "manifest.json", version))
    copy("versions", version, "quality.json", release["quality_sha256"])
    for symbol in SYMBOLS:
        entry = release["series"][symbol]
        key = require_id(entry["id"])
        meta = json.loads(copy("snapshots", key, "manifest.json", entry["manifest_sha256"]))
        for part in ("source", "bars"):
            copy("snapshots", key, part + ".csv", meta[part + "_sha256"])


def run(root, job):
    if (os.getenv("STRATEGYLAB_WINDOWS_QUEUE") != "1" or os.getenv("STRATEGYLAB_WINDOWS_GRID") != "1"
            or not os.getenv("STRATEGYLAB_MODEL_PIPE") or job.get("previous")
            or job["spec"]["mode"] not in ("explore", "validation")):
        raise DataError("AUDIT_GRID_REQUEST")
    validation = job["spec"]["mode"] == "validation"
    version = require_id(job["dataset"])
    with sandbox._workspace() as (tmp, hosted):
        folder = tmp / "runtime"
        with sandbox.container(folder, hosted) as sid:
            stage_runtime(folder)
            stage_dataset(root, folder, version, validation)
            # Use only the exact, checked copies prepared by the host. A
            # checkpoint must pass the same checks as a newly received block.
            data = folder / "study/validation" if validation else folder / "study"
            series = read_dataset(data, version, validation=validation)
            receiver = Receiver(root, job["spec"], version, lambda n: print(n, flush=True), series=series)
            request = tmp / "request.json"
            request.write_bytes(receiver.request())
            with request.open("rb") as source:
                sandbox.launch(folder, sid, source, feed=receiver.feed)
    # A missing cleanup acknowledgement raises before the first report write.
    return receiver.publish()


def main():
    try:
        if len(sys.argv) != 4 or sys.argv[1:3] != ["worker", "--root"]:
            raise DataError("AUDIT_GRID_REQUEST")
        job = read_worker_request(sys.stdin)
        print(run(Path(sys.argv[3]), job))
        return 0
    except DataError as error:
        if str(error) in {"DISK_LIMIT", "DISK_BUSY", "DISK_CONFIG", "CHECKPOINT_INVALID", "DIGEST_MISMATCH"}:
            print(str(error), file=sys.stderr)
            return 3
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError):
        pass
    print("AUDIT_GRID_ISOLATION", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
