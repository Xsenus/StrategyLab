"""Trusted Windows bridge for a research job and its independent replay."""

import os
from pathlib import Path
import sys

from dataset import ROOT, read_dataset
from grid_windows import stage_runtime
import model_windows as sandbox
from night_verifier import freeze
from research_exchange import Plan, Receiver, require
from search import protocol, read_worker_request
from vision import DataError

CHANNEL = "STRATEGYLAB_RESEARCH_PIPE"


def role(plan, request, verifying):
    with sandbox._workspace(CHANNEL) as (tmp, hosted):
        folder = tmp / "runtime"
        with sandbox.container(folder, hosted) as sid:
            stage_runtime(folder, research=True)
            (folder / "request.json").write_bytes(request)
            if plan.enabled:
                (folder / "enabled").touch()
            if verifying:
                (folder / "verifier").touch()

            # Store a bounded, read-only reply before waking the reader. At
            # most seven single-byte notifications can ever enter this pipe.
            r, w = os.pipe()
            with os.fdopen(r, "rb", buffering=0) as source, os.fdopen(w, "wb", buffering=0) as ready:
                def reply(index, data):
                    with (folder / f"reply-{index}.json").open("xb") as target:
                        target.write(data)
                    require(ready.write(bytes([index])) == 1)

                receiver = Receiver(plan, verifying, sandbox, reply, lambda n: print(n, flush=True))
                sandbox.launch(folder, sid, source, feed=receiver.feed, seconds=180 if verifying else 900)
                receiver.complete()
    return receiver


def run(root, job):
    require(os.getenv("STRATEGYLAB_WINDOWS_QUEUE") == "1" and os.getenv(CHANNEL)
            and os.getenv("STRATEGYLAB_MODEL_PIPE") and os.environ[CHANNEL] != os.environ["STRATEGYLAB_MODEL_PIPE"])
    protocol()
    try:
        require(sandbox._direct(ROOT / "src" / "agents_lab.py").is_file())
        enabled = True
    except FileNotFoundError:
        enabled = False
    plan = Plan(job["spec"], job["dataset"], job["previous"], enabled)
    series = read_dataset(root, plan.version)
    plan.demo = getattr(series, "demo", False)
    request = freeze(series, plan.spec, plan.previous, plan.version)
    primary = role(plan, request, False)
    verifier = role(plan, request, True)
    # Both owners have acknowledged cleanup. No output has reached the store yet.
    return plan.publish(root, primary, verifier)


def main():
    try:
        require(len(sys.argv) == 4 and sys.argv[1:3] == ["worker", "--root"])
        job = read_worker_request(sys.stdin)
        print(run(Path(sys.argv[3]), job))
        return 0
    except DataError as error:
        if str(error) in {"DISK_LIMIT", "DISK_BUSY", "DISK_CONFIG", "POOL_EXHAUSTED", "DIGEST_MISMATCH"}:
            print(str(error), file=sys.stderr)
            return 3
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError):
        pass
    print("AUDIT_RESEARCH_ISOLATION", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
