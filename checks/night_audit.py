"""Correlate the latest scheduler execution with the dev console. GET only."""

import json
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from pathlib import Path

NSK = timezone(timedelta(hours=7))


class AuditError(Exception):
    pass


def require(condition, code):
    if not condition:
        raise AuditError(code)


def task_info():
    script = Path(__file__).with_name("night_task.ps1")
    run = subprocess.run(
        [shutil.which("pwsh.exe") or "powershell.exe", "-NoProfile",
         "-NonInteractive", "-File", str(script)],
        capture_output=True, timeout=30, check=True,
    )
    return json.loads(run.stdout)


def get(path):
    conn = HTTPConnection("127.0.0.1", 5188, timeout=5)
    try:
        conn.request("GET", "/api/" + path)
        response = conn.getresponse()
        require(response.status == 200, "HTTP_ERROR")
        return response.read()
    finally:
        conn.close()


def timestamp(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "TIME_ZONE")
    return dt.astimezone(NSK)


def trigger(events, start):
    # Event 100 alone is also produced by a manual launch. Require the same instance.
    ids = {e["instance"] for e in events if e["id"] == 100
           and abs((timestamp(e["time"]) - start).total_seconds()) <= 2}
    if len(ids) != 1 or not all(ids):
        return "unknown", None
    linked = [e for e in events if e["instance"] in ids]
    if any(e["id"] == 110 for e in linked):
        return "manual", None
    timers = [timestamp(e["time"]) for e in linked if e["id"] == 107]
    ends = [timestamp(e["time"]) for e in linked if e["id"] == 102]
    if (len(timers) == len(ends) == 1
            and start - timedelta(seconds=30) <= timers[0] <= start + timedelta(seconds=2)
            and start <= ends[0] <= start + timedelta(minutes=41)):
        return "timer", ends[0]
    return "unknown", None


def checked(path, digest, read):
    raw = read(path)
    require(sha256(raw).hexdigest() == digest, "DIGEST_MISMATCH")
    return json.loads(raw)


def verify_report(job, read):
    path = "jobs/" + job["id"]
    report = checked(path, job["digest"], read)
    require(report["spec"] == job["spec"] and report["dataset"] == job["dataset"],
            "REPORT_MISMATCH")
    rows = report["rows"]
    model = report["research"]["model"]
    count = 6 if model else 3
    require(type(model) is bool and len(rows) == job["variants"] == count
            and len({r["id"] for r in rows}) == count, "VARIANTS")
    arms = [r["proposal"]["arm"] for r in rows]
    require(arms.count("baseline") == 3 and arms.count("researcher") == count - 3,
            "ARMS")
    for row in rows:
        key = row["id"]
        require(re.fullmatch(r"(BTC|ETH)-[a-z]{2,12}-and-[a-z]{2,12}-[0-9]{1,3}", key),
                "VARIANT_ID")
        body = checked(path + "/variants/" + key, row["hash"], read)
        require(body["id"] == key, "VARIANT_MISMATCH")
    return count


def audit(task, read=get):
    facts = {}
    try:
        if "error" in task:
            raise AuditError(task["error"])
        start = timestamp(task["start"])
        day = start.date().isoformat()
        planned = start.replace(hour=2, minute=0, second=0, microsecond=0)
        cause, end = trigger(task["events"], start)
        facts.update(planned=planned.isoformat(), started=start.isoformat(),
                     trigger=cause, lastTaskResult=task["result"])
        require(task["state"] == "Ready", "TASK_NOT_READY")
        require(task["result"] == 0, "TASK_FAILED")
        state = json.loads(read("state"))
        require(state["test"] is False, "TEST_DATABASE")
        # Same byte order as new Guid(ReadOnlySpan<byte>) in Nightly.ForDay.
        seed = sha256(f"StrategyLab/night-v1/{day}".encode()).digest()[:16]
        key = str(uuid.UUID(bytes_le=seed))
        spec = dict(mode="research", symbol="ALL", family="combined",
                    min=5, max=120, step=1, day=day)
        matches = [j for j in state["jobs"] if j["id"] == key or
                   (j["spec"]["mode"] == "research" and j["spec"]["day"] == day)]
        require(len(matches) == 1, "JOB_COUNT")
        job = matches[0]
        require(job["id"] == key and job["spec"] == spec, "JOB_MISMATCH")
        facts.update(job=key, attempts=job["attempts"])
        require(job["state"] == "completed", "JOB_INCOMPLETE")
        facts["variants"] = verify_report(job, read)
        facts["digest"] = job["digest"]
        require(cause == "timer", "TIMER_UNCONFIRMED")
        require(planned <= start <= timestamp(job["created"]) <= timestamp(job["updated"]) <= end,
                "JOB_OUTSIDE_RUN")
        return dict(facts, status="MATCH")
    except AuditError as exc:
        return dict(facts, status=str(exc))
    except (OSError, HTTPException):
        return dict(facts, status="CONSOLE_UNAVAILABLE")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return dict(facts, status="INVALID_DATA")


if __name__ == "__main__":
    try:
        result = audit(task_info())
    except (OSError, subprocess.SubprocessError, ValueError):
        result = {"status": "SCHEDULER_UNAVAILABLE"}
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "MATCH" else 1)
