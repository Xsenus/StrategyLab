"""One-use reservation for fictional L37 rehearsals. No market data adapter."""

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass

# One fixed, fictitious calendar. Neither a renamed snapshot nor another family
# is an independent period. This is deliberately not configurable by a caller.
WINDOW = "SIM-2090-H1"


@dataclass(frozen=True)
class Freeze:
    candidate: str
    protocol: str
    snapshot: str


def prepare(path, freeze):
    """Explicit test setup, never called by the disclosure process."""
    if not all((freeze.candidate, freeze.protocol, freeze.snapshot)):
        raise ValueError("INCOMPLETE_FREEZE")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE frozen (
            window TEXT PRIMARY KEY, candidate TEXT, protocol TEXT, snapshot TEXT)""")
        db.execute("INSERT INTO frozen VALUES (?,?,?,?)",
                   (WINDOW, freeze.candidate, freeze.protocol, freeze.snapshot))
        db.execute("""CREATE TABLE receipt (
            seq INTEGER PRIMARY KEY, window TEXT NOT NULL, attempt TEXT NOT NULL,
            event TEXT NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE UNIQUE INDEX one_reservation ON receipt(window)
                      WHERE event='POSSIBLY_DISCLOSED'""")


def synthetic_result():
    # Keep the sample inside this function: no prefetch before the durable receipt.
    prices = (100, 103, 97, 102)
    return {"bars": len(prices), "change": prices[-1] - prices[0]}


@contextmanager
def reservation(path, request, attempt, *, owner_confirmed=False):
    """Consume before reading. The confirmation flag models a decision, not identity."""
    url = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(url, uri=True, timeout=10)) as db:
        db.execute("PRAGMA synchronous=FULL")

        def record(event):
            db.execute("INSERT INTO receipt(window,attempt,event) VALUES (?,?,?)",
                       (WINDOW, attempt, event))

        with db:
            db.execute("BEGIN IMMEDIATE")
            frozen = db.execute(
                "SELECT candidate,protocol,snapshot FROM frozen WHERE window=?",
                (WINDOW,)).fetchone()
            if owner_confirmed is not True:
                reason = "NO_CONFIRMATION"
            elif frozen != (request.candidate, request.protocol, request.snapshot):
                reason = "FREEZE_MISMATCH"
            elif db.execute(
                "SELECT 1 FROM receipt WHERE window=? AND event='POSSIBLY_DISCLOSED'",
                (WINDOW,)).fetchone():
                reason = "ALREADY_CONSUMED"
            else:
                reason = None
            record(reason or "POSSIBLY_DISCLOSED")
        if reason:
            yield reason
            return
        # A crash at any later instruction leaves the reservation in place.
        try:
            yield None
        except Exception:
            with db:
                record("FAILED_AFTER_RESERVATION")
            raise
        with db:
            record("COMPLETED")


def disclose(path, request, attempt, *, owner_confirmed=False):
    with reservation(path, request, attempt, owner_confirmed=owner_confirmed) as denial:
        if denial:
            return {"status": denial}
        result = synthetic_result()
    return {"status": "COMPLETED", "result": result}
