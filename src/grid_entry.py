"""Read-only AppContainer entry point for one pinned grid."""

import json
from pathlib import Path
import sys


def main():
    from model_windows import _verify_container
    _verify_container()
    sys.path.insert(0, str(Path.cwd() / "src"))
    from grid_exchange import MAX_REQUEST, Sender
    from search import protocol, search

    protocol()
    data = sys.stdin.buffer.read(MAX_REQUEST + 1)
    if len(data) > MAX_REQUEST:
        return 2
    job = json.loads(data)
    spec, version = job["spec"], job["dataset"]
    if spec["mode"] not in ("explore", "validation"):
        return 2
    sink = Sender(spec, version, job["saved"])
    search(Path("study"), spec, version, sink.progress, resume=True, sink=sink)
    return 0


if __name__ == "__main__":
    sys.exit(main())
