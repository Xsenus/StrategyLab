"""Exercise the admission probe without a web server or a database."""

from hashlib import sha256
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "checks"))
import registry  # noqa: E402
import study_queue as probe  # noqa: E402


class StudyQueueTests(unittest.TestCase):
    def setUp(self):
        self.key = str(uuid.UUID(int=1))
        self.path = "/runs/" + self.key
        self.job = dict(id=self.key, state="completed", digest="b" * 64, error=None)

    def test_wait_uses_only_the_requested_run(self):
        replies = [dict(self.job, state=s, digest=None) for s in ("queued", "running")] + [self.job]
        with patch.object(registry, "call", side_effect=replies) as get, patch("registry.time.sleep") as wait:
            self.assertEqual(registry.finish(self.key), self.job["digest"])
        self.assertEqual(get.call_args_list, [call(self.path)] * 3)
        self.assertEqual(wait.call_count, 2)

    def test_no_fallback_to_recent_jobs_on_invalid_result(self):
        for change in (dict(id=str(uuid.UUID(int=2))), dict(state="cancelled"), dict(state="failed"),
                       dict(digest=None), dict(digest="g" * 64), dict(digest="a" * 63)):
            with self.subTest(change=change), patch.object(registry, "call", return_value=dict(self.job, **change)) as get:
                with self.assertRaises(AssertionError):
                    registry.finish(self.key)
                get.assert_called_once_with(self.path)

    def test_replayed_job_outside_the_window_is_checked_through_stop_and_resume(self):
        jobs = [dict(self.job, id=str(uuid.UUID(int=i))) for i in range(101, 1, -1)] + [self.job]
        state = dict(test=True, datasets=[dict(id="a" * 64, mode="explore", ready=True)], jobs=jobs[:100])
        self.assertNotIn(self.job, state["jobs"])
        protocol = sha256((ROOT / "protocol/search-v1.json").read_bytes()).hexdigest()
        actions, reads = [], []

        def queue(action):
            actions.append(action)
            stopped = action == "stop" or (action == "status" and "stop" in actions)
            return "strategylab_test " + ("STOPPED" if stopped else "OPEN")

        def api(path="state", data=None, expected=200, *, key=None, error=None):
            if path == "state":
                return state
            if path == "/studies":
                return {"id": "a" * 64}
            if path.endswith("/runs"):
                if key == "old":
                    return self.job
                self.assertEqual((expected, error), (409, "BUSY"))
                return None
            if path == self.path:
                reads.append(actions[-1])
                return self.job
            if path == self.path + "/artifacts":
                return dict(protocol=protocol, digest=self.job["digest"])
            self.assertTrue(path.startswith("/runs/") and expected == 404)
            return None

        with patch.object(probe, "queue", queue), patch.object(probe, "call", api), \
                patch.object(registry, "call", api), patch("builtins.print"):
            probe.probe("old", False)
        self.assertEqual(actions, ["status", "stop", "status", "resume"])
        self.assertEqual(reads, ["status", "status", "resume"])
