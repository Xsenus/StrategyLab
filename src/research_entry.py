"""Read-only AppContainer entry point for one research role."""

import json
from pathlib import Path
import sys


def main():
    from model_windows import _verify_container
    _verify_container()
    sys.path.insert(0, str(Path.cwd() / "src"))
    from dataset import Series
    from grid_exchange import frame
    from night_verifier import LIMIT, rebuild
    from research_exchange import MAX_CALL, Task, parse, require
    from search import protocol, search

    protocol()
    with Path("request.json").open("rb") as source:
        request = source.read(LIMIT + 1)
    require(len(request) <= LIMIT)
    job = json.loads(request)
    index = 0

    def reply():
        nonlocal index
        index += 1
        require(sys.stdin.buffer.read(1) == bytes([index]))
        with Path(f"reply-{index}.json").open("rb") as source:
            data = source.read(MAX_CALL + 1)
        require(len(data) <= MAX_CALL)
        return parse(data)

    series = Series(job["series"])
    series.demo = job.get("demo", False)
    task = Task(series, Path("enabled").exists(), reply)
    if Path("verifier").exists():
        frame(b"V", rebuild(**job, model_factory=task.model))
    else:
        search(None, job["spec"], job["version"], task.progress, job["previous"], research_task=task)
    return 0


if __name__ == "__main__":
    sys.exit(main())
