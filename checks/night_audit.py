"""Correlate the latest scheduler execution with the dev console. GET only."""

import json
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from itertools import chain, combinations
from pathlib import Path

NSK = timezone(timedelta(hours=7))
HISTORY_AFTER_START = timedelta(minutes=41)  # EndTime in night_task.ps1
# Registry.Claim only recovers a lease with updated_at < now() - 30s.
# PostgreSQL timestamps advance in microseconds, including at the boundary.
MIN_REISSUE = timedelta(seconds=30, microseconds=1)
# Keep the offline audit usable without NumPy. Its positive control hashes the
# same protocol/search-v1.json bytes as the search engine's PLAN_SHA check.
PROTOCOL_SHA = "cc9cbb6783ede25ab3c12ed5a5a7ddab02c7d7ecd827031946ddad57ac753a49"
# Independent, standard-library-only reference for the registered nightly pool.
INDICATORS = ("sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout")
RULES = {
    f"{symbol[:3]}-{left}-and-{right}-{period}": (symbol, f"{left}-and-{right}", period)
    for symbol in ("BTC/USDT", "ETH/USDT")
    for left, right in combinations(INDICATORS, 2)
    for period in range(5, 121)
}


class AuditError(Exception):
    pass


def require(condition, code):
    if not condition:
        raise AuditError(code)


def parse(raw):
    def unique(pairs):
        data = dict(pairs)
        if len(pairs) != len(data):
            raise ValueError("Duplicate JSON field")
        return data

    def invalid(_):
        raise ValueError("Non-finite JSON number")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


def daily_id(day):
    # Same byte order as new Guid(ReadOnlySpan<byte>) in Nightly.ForDay.
    seed = sha256(f"StrategyLab/night-v1/{day}".encode()).digest()[:16]
    return str(uuid.UUID(bytes_le=seed))


def same_spec(actual, expected):
    return actual == expected and all(type(actual[k]) is type(v) for k, v in expected.items())


def task_info():
    script = Path(__file__).with_name("night_task.ps1")
    run = subprocess.run(
        [shutil.which("pwsh.exe") or "powershell.exe", "-NoProfile",
         "-NonInteractive", "-File", str(script)],
        capture_output=True, timeout=30, check=True,
    )
    return parse(run.stdout)


def get(path):
    conn = HTTPConnection("127.0.0.1", 5188, timeout=5)
    try:
        conn.request("GET", "/api/" + path)
        response = conn.getresponse()
        require(response.status == 200, "HTTP_ERROR")
        return response.read()
    finally:
        conn.close()


@dataclass(frozen=True, order=True)
class Instant:
    """Novosibirsk time plus the last 100 ns digit of a Windows timestamp."""

    local: datetime
    tick: int = 0

    def date(self):
        return self.local.date()

    def shift(self, delta):
        return Instant(self.local + delta, self.tick)

    def within(self, other, tolerance):
        return other.shift(-tolerance) <= self <= other.shift(tolerance)

    def isoformat(self):
        if not self.tick:
            return self.local.isoformat()
        wall, offset = self.local.isoformat(timespec="microseconds").split("+")
        return f"{wall}{self.tick}+{offset}"


def timestamp(value):
    # Reject offsets that fromisoformat would silently normalize. Extra
    # trailing zeros are harmless, but no nonzero digit may be discarded.
    match = re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:[.,][0-9]{1,6}([0-9])?0*)?(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?", value
    )
    if not match:
        raise ValueError("Invalid timestamp")
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "TIME_ZONE")
    return Instant(dt.astimezone(NSK), int(match[1] or 0))


def job_timestamp(value):
    # Both the queue and the receipt carry the PostgreSQL INSERT time.
    instant = timestamp(value)
    require(instant.tick == 0, "NIGHT_REGISTRY_MISMATCH")
    return instant


def schedule_check(task, planned, start):
    # Older archives only queried the 30 seconds preceding LastRunTime.
    if "startBoundary" not in task and "historyFrom" not in task:
        return "LEGACY_WINDOW"
    require("startBoundary" in task and "historyFrom" in task, "SCHEDULE_WINDOW")
    boundary = timestamp(task["startBoundary"])
    # A schedule valid for the *next* night may not cover this execution.
    midnight = planned.shift(-timedelta(hours=2))
    require(boundary <= planned and boundary.local.time() == planned.local.time() and not boundary.tick
            and timestamp(task["historyFrom"]) == midnight, "SCHEDULE_WINDOW")
    # The collector filters all instances of this task, including event 129.
    until = start.shift(HISTORY_AFTER_START)
    require(all(midnight <= timestamp(row["time"]) <= until
                for row in chain(task["events"], task["processes"])), "SCHEDULE_WINDOW")
    return "BOUNDARY_AND_STARTS"


def valid_event(event):
    # night_events.ps1 emits nonempty GUIDs in D format. Reject aliases
    # before grouping so a manual launch cannot look like another instance.
    if type(event["id"]) is not int or event["id"] not in (100, 102, 107, 110):
        return False
    value = event["instance"]
    if not isinstance(value, str):
        return False
    try:
        instance = uuid.UUID(value)
    except ValueError:
        return False
    return instance.int != 0 and str(instance) == value


def trigger(events, start):
    # Event 100 alone is also produced by a manual launch. Require the same instance.
    unknown = ("unknown", None, None, None)
    if not isinstance(events, list) or not all(map(valid_event, events)):
        return unknown
    starts = [e for e in events if e["id"] == 100
              and timestamp(e["time"]).within(start, timedelta(seconds=2))]
    if len(starts) != 1:
        return unknown
    instance = starts[0]["instance"]
    linked = [e for e in events if e["instance"] == instance]
    if any(e["id"] == 110 for e in linked):
        return "manual", None, None, None
    by_id = {e["id"]: e for e in linked}
    if len(linked) != 3 or set(by_id) != {107, 100, 102}:
        return unknown
    ordered = [by_id[i] for i in (107, 100, 102)]
    if any("record" in e for e in ordered):
        ids = [e.get("record") for e in ordered]
        if not all(type(i) is int for i in ids) or not 0 < ids[0] < ids[1] < ids[2]:
            return unknown
    timer, launched, end = [timestamp(e["time"]) for e in ordered]
    if (start.shift(-timedelta(seconds=30)) <= timer <= launched < end
            and start <= end <= start.shift(HISTORY_AFTER_START)):
        return "timer", launched, end, instance
    return unknown


def checked(path, digest, read):
    raw = read(path)
    require(sha256(raw).hexdigest() == digest, "DIGEST_MISMATCH")
    return parse(raw)


def verify_report(job, read):
    require(isinstance(job["dataset"], str) and re.fullmatch(r"[a-f0-9]{64}", job["dataset"]),
            "INVALID_DATA")
    path = "jobs/" + job["id"]
    report = checked(path, job["digest"], read)
    require(same_spec(report["spec"], job["spec"]) and report["dataset"] == job["dataset"],
            "REPORT_MISMATCH")
    require(report.get("protocol") == PROTOCOL_SHA, "PROTOCOL_MISMATCH")
    research = report["research"]
    require(type(research.get("budget")) is int and research["budget"] == 3
            and type(research.get("paidCalls")) is int and research["paidCalls"] == 0,
            "RESEARCH_BUDGET")
    rows = report["rows"]
    model = research["model"]
    count = 6 if model else 3
    require(type(model) is bool and type(job["variants"]) is int and len(rows) == job["variants"] == count
            and len({r["id"] for r in rows}) == count, "VARIANTS")
    arms = [r["proposal"]["arm"] for r in rows]
    require(arms.count("baseline") == 3 and arms.count("researcher") == count - 3,
            "ARMS")
    for row in rows:
        key = row["id"]
        require(key in RULES, "VARIANT_ID")
        require(row.get("core") is True and type(row.get("period")) is int
                and (row.get("symbol"), row.get("family"), row["period"]) == RULES[key],
                "RULE_MISMATCH")
        require(row["proposal"].get("id") == key and row["proposal"].get("day") == job["spec"]["day"],
                "PROPOSAL_MISMATCH")
        body = checked(path + "/variants/" + key, row["hash"], read)
        require(body["id"] == key, "VARIANT_MISMATCH")
    return count


def receipt(key):
    root = Path(__file__).resolve().parents[1] / "runs" / "night-origin" / "strategylab_dev"
    return parse((root / (key + ".json")).read_bytes())


def origin(task, instance, job, launched, created, load):
    """Tie the winning INSERT to the PowerShell process of this task execution."""
    failure = "ORIGIN_UNCONFIRMED"
    try:
        # 129 carries ProcessID and Path, unlike the instance events. Require
        # an unambiguous record interval even if activity metadata is absent.
        events = task["events"]
        require(isinstance(task["processes"], list), failure)
        # Both collections come from one Windows event log query.
        records = [row["record"] for row in chain(events, task["processes"])]
        require(all(type(n) is int and 0 < n < 2**63 for n in records)
                and len(set(records)) == len(records), failure)
        timer, end = [next(e for e in events if e["instance"] == instance and e["id"] == i)
                      for i in (107, 102)]
        low, high = timer["record"], end["record"]
        require(all(e["instance"] == instance or not low <= e["record"] <= high
                    for e in events), failure)
        processes = [p for p in task["processes"] if low < p["record"] < high]
        require(len(processes) == 1, failure)
        p = processes[0]
        require(p["launcher"] is True and p.get("activity") in (None, instance), failure)
        pid = p["pid"]
        # Event 129 uses UInt32, but NightOrigin.Record parses a positive Int32.
        require(type(pid) is int and 0 < pid < 2**31, failure)
        recorded = timestamp(p["time"])
        proof = load(job["id"])
        require(proof["id"] == job["id"] and proof["dataset"] == job["dataset"]
                and job_timestamp(proof["created"]) == created
                and type(proof["pid"]) is int and proof["pid"] == pid, failure)
        started = timestamp(proof["started"])
        require(timestamp(timer["time"]) <= recorded <= created and started <= created
                and recorded.within(started, timedelta(seconds=2))
                and recorded.within(launched, timedelta(seconds=2)), failure)
        return pid
    except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError, StopIteration):
        raise AuditError(failure) from None


def audit(task, read=get, load=receipt):
    facts = {}
    try:
        if "error" in task:
            require(task["error"] in ("TASK_MISSING", "TASK_MISMATCH", "TIME_ZONE"), "INVALID_DATA")
            raise AuditError(task["error"])
        start = timestamp(task["start"])
        day = start.date().isoformat()
        planned = Instant(start.local.replace(hour=2, minute=0, second=0, microsecond=0))
        cause, launched, end, instance = trigger(task["events"], start)
        facts.update(planned=planned.isoformat() if start >= planned else None,
                     started=start.isoformat(),
                     trigger=cause, lastTaskResult=task["result"])
        require(task["state"] == "Ready", "TASK_NOT_READY")
        require(type(task["result"]) is int and task["result"] == 0, "TASK_FAILED")
        schedule = schedule_check(task, planned, start)
        state = parse(read("state"))
        require(state["test"] is False, "TEST_DATABASE")
        key = daily_id(day)
        spec = dict(mode="research", symbol="ALL", family="combined",
                    min=5, max=120, step=1, day=day)
        matches = [j for j in state["jobs"] if j["id"] == key or
                   (j["spec"]["mode"] == "research" and j["spec"]["day"] == day)]
        require(len(matches) == 1, "JOB_COUNT")
        job = matches[0]
        require(job["id"] == key and same_spec(job["spec"], spec), "JOB_MISMATCH")
        facts["job"] = key
        # Older night.json records omitted progress and error.
        progress = job.get("progress", 100)
        require(job["state"] == "completed" and type(progress) is int and progress == 100
                and job.get("error") is None, "JOB_INCOMPLETE")
        require(type(job["attempts"]) is int and 1 <= job["attempts"] <= 3, "INVALID_DATA")
        facts["attempts"] = job["attempts"]
        facts["variants"] = verify_report(job, read)
        facts["digest"] = job["digest"]
        require(cause == "timer", "TIMER_UNCONFIRMED")
        require(start >= planned, "DELAYED_OR_UNKNOWN")
        created, updated = job_timestamp(job["created"]), job_timestamp(job["updated"])
        facts.update(instance=instance, launched=launched.isoformat(), finished=end.isoformat(),
                     jobCreated=created.isoformat(), jobUpdated=updated.isoformat())
        require(max(start, launched) <= created <= updated <= end, "JOB_OUTSIDE_RUN")
        # Each new attempt needs a distinct expiry. Measure across the job,
        # not across the operator's incident or the scheduler's entire run.
        require(created.shift(MIN_REISSUE * (job["attempts"] - 1)) <= updated, "RETRY_WINDOW")
        facts["launcherPid"] = origin(task, instance, job, launched, created, load)
        # A second invocation may have exited before INSERT, or found the
        # very same daily job. The registry alone cannot expose that replay.
        require(sum(e["id"] == 100 and timestamp(e["time"]).date() == start.date()
                    for e in task["events"]) == 1
                and sum(timestamp(p["time"]).date() == start.date()
                        for p in task["processes"]) == 1, "MULTIPLE_STARTS")
        return dict(facts, scheduleCheck=schedule, status="MATCH")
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
