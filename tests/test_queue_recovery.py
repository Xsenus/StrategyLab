"""Exercise the queue's SQL transitions with a microsecond clock, offline.

Replay both possible orders of competing writes. PostgreSQL row locking and
the .NET transaction lifecycle themselves are outside this SQLite fixture.
"""

from itertools import permutations
from pathlib import Path
import re
import sqlite3
import unittest

WEB = Path(__file__).resolve().parents[1] / "apps" / "StrategyLab.Web"
SCHEMA = (WEB / "schema.sql").read_text(encoding="utf-8")
SQL = [s.strip() for s in re.findall(r'"""(.*?)"""', (WEB / "Registry.cs").read_text(encoding="utf-8"), re.S)]
LEASE = 30_000_000
DATASET = "d" * 64
SPEC = '{"mode":"explore"}'
RESULT = ("a" * 64, "b" * 64, 11)


def statement(prefix):
    sql, = (s for s in SQL if s.startswith(prefix))
    guard, = (s for s in SQL if s.startswith("where id=$1 and lease=$2"))
    sql = sql.replace("{ActiveLease}", guard).replace("::text", "").replace("::jsonb", "")
    return re.sub(r"interval '(\d+) seconds'", lambda m: str(int(m[1]) * 1_000_000), sql)


class Rejected(Exception):
    """Registry.Complete disposes the transaction if the fenced update misses."""


class QueueRecovery(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.clock = self.started = 0
        db.create_function("clock_timestamp", 0, lambda: self.clock)
        db.create_function("now", 0, lambda: self.started)
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA.replace("public.", "").replace("DEFAULT now()", "DEFAULT (now())"))
        self.assertTrue(self.enqueue("first"))
        self.assertEqual(self.claim("one"), [("first", SPEC, DATASET)])

    def execute(self, prefix, *args):
        if not self.db.in_transaction:
            self.started = self.clock
        # Npgsql positional placeholders can appear out of numerical order.
        return self.db.execute(statement(prefix), {str(n): v for n, v in enumerate(args, 1)})

    def enqueue(self, job):
        with self.db:
            return bool(self.execute("insert into search_job", job, SPEC, DATASET).fetchall())

    def claim(self, lease, delay=0, interrupt=False):
        with self.db:
            self.execute("update search_job set state=case")
            self.clock += delay
            rows = self.execute("update search_job set state='running'", lease).fetchall()
            if interrupt:
                raise InterruptedError
            return rows

    def change(self, prefix, *args):
        with self.db:
            return self.execute("update search_job set " + prefix, *args).rowcount

    def complete(self, job, lease, result=RESULT, delay=0):
        with self.db:
            self.execute("insert into search_result", *result)
            self.clock += delay
            if self.execute("update search_job set state='completed'", job, lease, *result).rowcount != 1:
                raise Rejected

    def state(self, job="first"):
        return self.db.execute("""
            SELECT state, attempts, lease, progress, error, fingerprint
            FROM search_job WHERE id=?
        """, (job,)).fetchone()

    def results(self):
        return self.db.execute("SELECT fingerprint, digest, variants FROM search_result").fetchall()

    def stale(self, job, lease):
        before = self.state(job), self.results()
        self.assertEqual(self.change("progress=", job, lease, 72), 0)
        self.assertEqual(self.change("state='failed'", job, lease, "ARTIFACT"), 0)
        with self.assertRaises(Rejected):
            self.complete(job, lease)
        self.assertEqual((self.state(job), self.results()), before)

    def test_exact_boundary_still_allows_renewal_and_completion(self):
        self.clock += LEASE
        self.assertEqual(self.claim("other"), [])
        self.assertEqual(self.change("progress=", "first", "one", 42), 1)
        self.clock += LEASE
        self.assertEqual(self.claim("other"), [])
        self.complete("first", "one")
        self.assertEqual(self.state(), ("completed", 1, None, 100, None, RESULT[0]))
        self.assertEqual(self.results(), [RESULT])

    def test_exact_boundary_still_allows_failure(self):
        self.clock += LEASE
        self.assertEqual(self.change("state='failed'", "first", "one", "TIME_LIMIT"), 1)
        self.clock += 1
        self.assertEqual(self.claim("other"), [])
        self.assertEqual(self.state(), ("failed", 1, None, 1, "TIME_LIMIT", None))

    def test_stalled_attempt_cannot_revive_before_or_after_recovery(self):
        self.assertEqual(self.change("progress=", "first", "one", 51), 1)
        self.clock += LEASE + 1
        self.stale("first", "one")
        self.assertFalse(self.enqueue("other"))
        with self.assertRaises(InterruptedError):
            self.claim("aborted", interrupt=True)
        self.assertEqual(self.state(), ("running", 1, "one", 51, None, None))
        self.assertEqual(self.claim("two"), [("first", SPEC, DATASET)])
        self.assertEqual(self.claim("rival"), [])
        self.stale("first", "one")
        self.assertEqual(self.state(), ("running", 2, "two", 1, None, None))
        self.complete("first", "two")
        self.stale("first", "one")
        self.stale("first", "two")
        self.assertEqual(self.results(), [RESULT])

    def test_result_insert_wait_can_expire_lease_mid_transaction(self):
        # now() stays at the start of the INSERT. The final UPDATE needs the
        # actual time, even if the lease has not been reassigned yet.
        with self.assertRaises(Rejected):
            self.complete("first", "one", delay=LEASE + 1)
        self.assertEqual(self.results(), [])
        self.assertEqual(self.state(), ("running", 1, "one", 1, None, None))
        self.assertEqual(self.claim("two", delay=LEASE + 1), [("first", SPEC, DATASET)])
        self.assertEqual(self.claim("other"), [])
        self.complete("first", "two")
        self.assertEqual(self.results(), [RESULT])

    def test_third_expiry_releases_slot_without_a_fourth_attempt(self):
        for n, lease in enumerate(("two", "three"), 2):
            self.clock += LEASE + 1
            self.assertEqual(self.claim(lease), [("first", SPEC, DATASET)])
            self.assertEqual(self.state()[1], n)
        self.clock += LEASE
        self.assertEqual(self.claim("four"), [])
        self.clock += 1
        self.assertEqual(self.claim("four"), [])
        self.assertEqual(self.state(), ("failed", 3, None, 1, "INTERRUPTED", None))
        self.assertTrue(self.enqueue("new"))
        self.assertEqual(self.claim("next"), [("new", SPEC, DATASET)])
        self.stale("first", "three")
        self.assertEqual(self.change("state='cancelled'", "first"), 0)
        self.complete("new", "next")
        self.assertEqual(self.results(), [RESULT])

    def test_cancellation_wins_before_reclaim_or_publication(self):
        self.assertEqual(self.change("state='cancelled'", "first"), 1)
        self.clock += LEASE + 1
        self.assertEqual(self.claim("retry"), [])
        self.assertTrue(self.enqueue("new"))
        self.assertFalse(self.enqueue("rival"))
        self.assertEqual(self.claim("new-lease"), [("new", SPEC, DATASET)])
        self.stale("first", "one")
        self.stale("first", "new-lease")
        self.assertEqual(self.state(), ("cancelled", 1, None, 1, None, None))
        self.complete("new", "new-lease")
        self.assertEqual(self.results(), [RESULT])

    def test_reclaim_then_cancellation_blocks_both_workers(self):
        self.clock += LEASE + 1
        self.assertEqual(self.claim("two"), [("first", SPEC, DATASET)])
        self.assertEqual(self.change("state='cancelled'", "first"), 1)
        for lease in ("one", "two"):
            self.stale("first", lease)
        self.assertEqual(self.state(), ("cancelled", 2, None, 1, None, None))
        self.assertEqual(self.results(), [])

    def test_completion_wins_and_identical_retries_share_one_result(self):
        self.complete("first", "one")
        self.assertEqual(self.change("state='cancelled'", "first"), 0)
        self.assertFalse(self.enqueue("first"))
        self.assertTrue(self.enqueue("new"))
        self.assertEqual(self.claim("two"), [("new", SPEC, DATASET)])
        self.complete("new", "two")
        self.assertEqual(self.state(), self.state("new"))
        self.assertEqual(self.results(), [RESULT])

    def test_competing_writes_in_all_48_orders_at_and_after_expiry(self):
        # Treat each transaction as a single writer. Check which operations
        # report success as well as what a reader sees after they settle.
        for age in (LEASE, LEASE + 1):
            for order in permutations(("finish", "cancel", "claim", "enqueue")):
                with self.subTest(age=age, order=order):
                    self.db.executescript("DELETE FROM search_job; DELETE FROM search_result;")
                    self.enqueue("first")
                    self.claim("one")
                    self.clock += age
                    completed = age == LEASE and order.index("finish") < order.index("cancel")
                    released = order.index("finish" if completed else "cancel")
                    admitted = order.index("enqueue") > released
                    claimed_new = admitted and order.index("claim") > order.index("enqueue")
                    reclaimed = age > LEASE and order.index("claim") < released
                    for action in order:
                        if action == "finish":
                            if completed:
                                self.complete("first", "one")
                            else:
                                with self.assertRaises(Rejected):
                                    self.complete("first", "one")
                        elif action == "cancel":
                            self.assertEqual(self.change("state='cancelled'", "first"), int(not completed))
                        elif action == "claim":
                            rows = [("new" if claimed_new else "first", SPEC, DATASET)]
                            self.assertEqual(self.claim("two"), rows if claimed_new or reclaimed else [])
                        else:
                            self.assertEqual(self.enqueue("new"), admitted)
                    self.assertEqual(self.results(), [RESULT] if completed else [])
                    self.assertEqual(self.state(), ("completed", 1, None, 100, None, RESULT[0]) if completed
                                     else ("cancelled", 1 + reclaimed, None, 1, None, None))
                    if not admitted:
                        self.assertIsNone(self.state("new"))
                        self.assertTrue(self.enqueue("new"))
                    self.assertEqual(self.state("new"), ("running", 1, "two", 1, None, None) if claimed_new
                                     else ("queued", 0, None, 0, None, None))

    def test_conflicting_fingerprint_digest_or_count_never_replaces_published_evidence(self):
        self.complete("first", "one")
        self.assertTrue(self.enqueue("new"))
        self.claim("two")
        fingerprint, digest, count = RESULT
        for conflict in (("c" * 64, digest, count), (fingerprint, "e" * 64, count),
                         (fingerprint, digest, count + 1)):
            with self.subTest(conflict=conflict), self.assertRaises(Rejected):
                self.complete("new", "two", result=conflict)
            self.assertEqual(self.results(), [RESULT])
            self.assertEqual(self.state("new"), ("running", 1, "two", 1, None, None))
        self.assertEqual(self.change("state='failed'", "new", "two", "ARTIFACT"), 1)
        self.assertEqual(self.state(), ("completed", 1, None, 100, None, fingerprint))
