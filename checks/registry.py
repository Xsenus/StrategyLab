"""Opt-in integration check. Creates test jobs only on the dedicated test web app."""

import json
import os
from pathlib import Path
import subprocess
import time
import uuid
from http.client import HTTPConnection

ORIGIN = "http://127.0.0.1:5189"
JOB = dict(mode="explore", symbol="BTC", family="sma", min=10, max=60, step=5)


def call(path="state", data=None, expected=200, origin=ORIGIN, *, key=None, error=None):
    conn = HTTPConnection("127.0.0.1", 5189, timeout=5)
    try:
        conn.request(
            "GET" if data is None else "POST",
            path if path.startswith("/") else "/api/" + path,
            body=data if isinstance(data, bytes) else json.dumps(data) if data is not None else None,
            headers={
                "Origin": origin,
                "X-StrategyLab": "1",
                "Content-Type": "application/json",
                **({"Idempotency-Key": key} if key is not None else {}),
            },
        )
        response = conn.getresponse()
        payload = response.read()
        if response.status != expected:
            raise AssertionError((path, response.status, expected))
        if error is not None and json.loads(payload).get("error") != error:
            raise AssertionError((path, "unexpected error response"))
        return json.loads(payload) if payload and response.status == 200 else None
    finally:
        conn.close()


def submit(spec):
    request = dict(id=str(uuid.uuid4()), spec=spec)
    assert call("jobs", request)["id"] == request["id"]
    assert call("jobs", request)["id"] == request["id"]
    return request["id"]


def queue(action):
    root = Path(__file__).resolve().parents[1]
    dll = root / "apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll"
    env = dict(os.environ, STRATEGYLAB_DATABASE="strategylab_test")
    env.pop("STRATEGYLAB_PASSWORD", None)
    return subprocess.check_output(
        ["dotnet", str(dll), "--queue", action], cwd=root, env=env, timeout=40, text=True
    ).strip()


def finish(key):
    for _ in range(100):
        rows = [row for row in call()["jobs"] if row["id"] == key]
        assert len(rows) == 1
        if rows[0]["state"] not in ("queued", "running"):
            assert rows[0]["state"] == "completed", rows[0]["error"]
            return rows[0]["digest"]
        time.sleep(0.2)
    raise AssertionError("timeout")


if __name__ == "__main__":
    initial = call()
    if not initial["test"] or any(
        j["state"] in ("queued", "running") for j in initial["jobs"]
    ):
        raise SystemExit("An idle test instance is required.")
    req = dict(id=str(uuid.uuid4()), spec=JOB)
    if initial["queueStopped"] is not False or queue("status") != "strategylab_test OPEN":
        raise SystemExit("Require an open test queue in this installation.")
    call("queue/stop", {}, 403, "https://example.com")
    assert call()["queueStopped"] is False
    try:
        for _ in range(2):
            stopped = call("queue/stop", {})
            assert stopped == {"queueStopped": True, "test": True}
        if queue("status") != "strategylab_test STOPPED" or not call()["queueStopped"]:
            raise AssertionError("stop failed")
        call("queue/resume", {}, 404)
        call("jobs", req, 409)
        call("research", {}, 409)
        assert [j["id"] for j in call()["jobs"]] == [j["id"] for j in initial["jobs"]]
    finally:
        if queue("resume") != "strategylab_test OPEN":
            raise AssertionError("resume failed")
    assert call()["queueStopped"] is False
    call("jobs", req, 403, "https://example.com")
    call("jobs", dict(req, spec=dict(JOB, max=1000)), 400)
    call("jobs", dict(req, spec=dict(JOB, mode="validation")), 400)
    slow = submit(dict(JOB, family="all", symbol="ALL", min=5, max=120, step=3))
    call("jobs", req, 409)
    call(f"jobs/{slow}/cancel", {})
    call(f"jobs/{slow}", expected=404)
    first = submit(JOB)
    call("jobs", dict(id=first, spec=dict(JOB, max=40)), 409)
    digest = finish(first)
    assert finish(submit(JOB)) == digest
    summary = call("jobs/" + first)
    assert len(summary["rows"]) == 11
    assert (
        len(call("jobs/" + first + "/variants/" + summary["rows"][0]["id"])["curve"])
        == 731
    )
    call("jobs/" + first + "/variants/ETH-sma-100", expected=404)
    print(
        "Origin, limits, single active job, idempotency, cancel, digest reuse and variants passed."
    )
