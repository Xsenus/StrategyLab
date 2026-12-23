"""Opt-in study admission test on an idle, synthetic PostgreSQL test installation."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import uuid

from registry import JOB, call, finish, queue


def check(ok, why):
    if not ok:
        raise AssertionError(why)


def idle():
    state = call()
    check(state["test"] is True and not any(
        job["state"] in ("running", "queued") for job in state["jobs"]
    ), "Require an idle test instance on 5189")
    return state


def probe(key, http_stop):
    state = idle()
    check(queue("status") == "strategylab_test OPEN" and not state.get("queueStopped", False),
          "Test queue must be open before the check")
    if http_stop:
        check(state.get("queueStopped") is False, "HTTP queue control is unavailable")
    dataset = next(d["id"] for d in state["datasets"] if d["mode"] == "explore" and d["ready"])
    plan = call("/studies", dict(passport=JOB, dataset=dataset, budget=11))
    route = f"/studies/{plan['id']}/runs"
    run = call(route, b"", key=key)["id"]
    digest = finish(run)
    before = idle()["jobs"]
    artifacts = f"/runs/{run}/artifacts"
    pinned = sha256((Path(__file__).resolve().parents[1] / "protocol/search-v1.json").read_bytes()).hexdigest()

    def blocked(_):
        different = str(uuid.uuid4())
        call(route, b"", 409, key=different, error="BUSY")
        seed = sha256(f"StrategyLab/study-run-v1/{plan['id']}/{different}".encode()).digest()
        call(f"/runs/{uuid.UUID(bytes_le=seed[:16])}", expected=404)

    try:
        if http_stop:
            check(call("queue/stop", {}) == dict(test=True, queueStopped=True), "HTTP stop failed")
        else:
            check(queue("stop") == "strategylab_test STOPPED", "CLI stop failed")
        check(queue("status") == "strategylab_test STOPPED", "Test queue was not stopped")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(blocked, range(8)))
        replay = call(route, b"", key=key)
        check(replay["id"] == run and replay["state"] == "completed", "Lost the previous run")
        check(finish(run) == digest, "Run digest changed during STOP")
        result = call(artifacts)
        check(result["digest"] == digest and result["protocol"] == pinned, "Unexpected report")
        check(idle()["jobs"] == before, "Jobs changed during STOP")
    finally:
        check(queue("resume") == "strategylab_test OPEN", "Test queue did not reopen")
    after = idle()
    check(not after.get("queueStopped", False) and after["jobs"] == before, "Unexpected final state")
    check(finish(run) == digest, "Run digest changed after resume")
    print("PASS: 8 BUSY, 8 missing IDs, stable replay, pinned protocol, test queue reopened")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--key", default="study-queue-probe-v1")
    cli.add_argument("--http-stop", action="store_true")
    args = cli.parse_args()
    probe(args.key, args.http_stop)
