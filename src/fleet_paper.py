"""Persistent local forward simulation. No keys, brokerage SDK or order transport."""

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import sys
import time

import fleet
import fleet_basket as basket
import fleet_quotes as quotes
from dataset import _release_parents, bounded_bytes, publish, require_id
from history import default_root
from language_lab import locked
from search_checkpoint import compact
from vision import replace, sha

WARMUP = 240
MAX_STEPS = 4096
POLL_SECONDS = 15
MAX_EVENT = 8 * 1024 * 1024
ARMS = ("portfolio", "observation", "equal")
SCHEMA = "fleet-paper-v1"
# Chronological source versions with identical event calculation. The switch
# at #122 affected only polling after the final committed batch.
REPLAY_COMPATIBLE = (
    "3e6cc9303a946a552ba5439f989cad9ca6887736b0e55fda109e47778b9f0c40",  # 5bf49d3
    "94bd95368ecf20e951c0a54cf09f34ed1e05f5c5cf43f67cb3fb143c84dc3536",  # ec1d3e2
)


class SessionLimit(ValueError):
    """The next closed batch cannot be committed in this session."""


def now_ms():
    return time.time_ns() // 1_000_000


def stamp(ms):
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pointer(directory):
    try:
        return require_id(
            bounded_bytes(directory / "head", 64, "PAPER_HEAD").decode("ascii")
        )
    except FileNotFoundError:
        return None


class Paper:
    def __init__(self, directory, study, report):
        self.folder = directory
        self.study = require_id(study)
        self.model = report["model"]
        self.assets = report["plan"]["assets"]
        self.frame = report["plan"]["frame"]
        self.minutes = fleet.FRAMES[self.frame]
        self.step_ms = self.minutes * 60000
        self.code = {m: fleet.code_hash(m) for m in ("fleet_paper", "fleet_quotes")}
        self.history = {a: [] for a in self.assets}
        self.accounts = {name: basket.initial(self.assets) for name in ARMS}
        self.head = self.last = self.started = None
        self.pending = {}
        self.states = {}
        self.count = 0
        self.recent = []
        self.path = []

    def _validate(self, batch, after):
        closed, server, rows = batch["closedMs"], batch["serverMs"], batch["bars"]
        if (
            type(closed) is not int
            or type(server) is not int
            or closed != (server // self.step_ms - 1) * self.step_ms
            or set(rows) != set(self.assets)
        ):
            raise ValueError("PAPER_CUTOFF")
        count = WARMUP if after is None else (closed - after) // self.step_ms
        if (
            count < 0
            or count > quotes.MAX_BATCH
            or any(len(v) != count for v in rows.values())
        ):
            raise ValueError("PAPER_GAP")
        for i in range(count):
            expected = stamp(closed - (count - 1 - i) * self.step_ms)
            if any(rows[a][i]["time_utc"] != expected for a in self.assets):
                raise ValueError("PAPER_GRID")
        return count

    def _join(self, batch):
        for a in self.assets:
            self.history[a].extend(batch["bars"][a])

    def _apply(self, batch, paths):
        # paths are causal and computed once for the entire prefix on restore.
        portfolio, watch, regimes = paths
        events = []
        if self.last is None:
            self.started = batch["closedMs"]
            self.last = self.started
        else:
            while self.last < batch["closedMs"]:
                self.last += self.step_ms
                self.count += 1
                index = WARMUP - 1 + self.count
                prices, live = fleet.closes(self.history, index)
                for name in ARMS:
                    fills = basket.step(
                        self.accounts[name],
                        prices,
                        live,
                        self.pending[name],
                        minutes=self.minutes,
                        fee=fleet.FEE,
                        slip=fleet.SLIP,
                    )
                    for trade in fills:
                        events.append(
                            dict(
                                **trade,
                                arm=name,
                                closeMs=self.last + self.step_ms,
                                catchup=self.last < batch["closedMs"],
                            )
                        )
                self.path.append(
                    dict(
                        closeMs=self.last + self.step_ms,
                        **{name: acc["equity"] for name, acc in self.accounts.items()},
                    )
                )
                self.path = self.path[-180:]
                self._decide(portfolio, watch, regimes, index)
        if not self.count:
            self._decide(portfolio, watch, regimes, WARMUP - 1)
        self.recent = (self.recent + events)[-60:]
        return dict(
            schema=SCHEMA,
            study=self.study,
            code=self.code,
            previous=self.head,
            batch=batch,
            fills=events,
            accounts=self.accounts,
            pending=self.pending,
            states=self.states,
        )

    def _decide(self, portfolio, watch, regimes, index):
        self.pending = dict(
            portfolio=fleet.pick(portfolio, index),
            observation=fleet.pick(watch, index),
            equal=fleet.equal_weights(self.assets),
        )
        self.states = fleet.pick(regimes, index)

    def commit(self, batch):
        count = self._validate(batch, self.last)
        if not count:
            return False
        if self.last is not None and self.count + count > MAX_STEPS:
            raise SessionLimit("PAPER_LIMIT")
        self._join(batch)
        paths = fleet.signals(self.history, self.model, WARMUP - 1)
        raw = compact(self._apply(batch, paths))
        if len(raw) > MAX_EVENT:
            raise ValueError("PAPER_SIZE")
        digest = sha(raw)
        publish(self.folder / "events" / digest, {"event.json": raw})
        replace(self.folder / "head", digest.encode("ascii"))
        self.head = digest
        return True

    def restore(self, head):
        """Check every link and recompute each fill, not just the final balance."""
        links = []
        versions = [dict(self.code, fleet_paper=pin) for pin in REPLAY_COMPATIBLE] + [self.code]
        # Walking backwards can cross an upgrade, never a downgrade. The
        # quote reader and all other version fields must match exactly.
        latest = len(versions) - 1
        cursor = require_id(head)
        while cursor is not None:
            raw = bounded_bytes(
                self.folder / "events" / require_id(cursor) / "event.json",
                MAX_EVENT,
                "PAPER_SIZE",
            )
            if sha(raw) != cursor:
                raise ValueError("PAPER_DIGEST")
            record = json.loads(raw)
            if record["study"] != self.study or len(links) > MAX_STEPS:
                raise ValueError("PAPER_VERSION")
            try:
                latest = versions.index(record.get("code"), 0, latest + 1)
            except ValueError as error:
                raise ValueError("PAPER_VERSION") from error
            links.append((cursor, record["batch"], versions[latest]))
            cursor = record["previous"]
        previous = None
        for _, batch, _ in reversed(links):
            if not self._validate(batch, previous):
                raise ValueError("PAPER_REPEAT")
            self._join(batch)
            if len(self.history[self.assets[0]]) > MAX_STEPS + WARMUP:
                raise ValueError("PAPER_LIMIT")
            previous = batch["closedMs"]
        paths = fleet.signals(self.history, self.model, WARMUP - 1)
        for digest, batch, code in reversed(links):
            # Hash the original envelope around the newly calculated event.
            # Subsequent commits still record the current engine version.
            event = self._apply(batch, paths)
            event["code"] = code
            if sha(compact(event)) != digest:
                raise ValueError("PAPER_REPLAY")
            self.head = digest

    def view(self):
        if self.head is None:
            return None
        return dict(
            study=self.study,
            head=self.head,
            frame=self.frame,
            assets=self.assets,
            startedMs=self.started + self.step_ms,
            closeMs=self.last + self.step_ms,
            steps=self.count,
            states=self.states,
            accounts=self.accounts,
            pending=self.pending,
            events=self.recent,
            curve=self.path,
            prices=fleet.closes(self.history, -1)[0],
        )


def status(folder, engine, *, prices=None, error=None, retry=0):
    marks = {}
    if prices:
        for name, a in engine.accounts.items():
            marks[name] = (
                0
                if a["insolvent"]
                else a["cash"] + sum(q * prices[k] for k, q in a["positions"].items())
            )
    info = dict(
        study=engine.study,
        checkedMs=now_ms(),
        session=engine.view(),
        error=error,
        retryAt=retry,
        ticker=prices,
        marks=marks,
    )
    replace(folder / "status.json", compact(info))
    return info


def pause(folder):
    try:
        return int(bounded_bytes(folder / "rate-limit", 32, "PAPER_RATE"))
    except FileNotFoundError:
        return 0


def run(root, study, *, watch=False, fresh=False):
    folder = root / "fleet" / "paper"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        directory = folder / require_id(study)
        engine = Paper(directory, study, fleet.read(root, study))
        head = pointer(directory)
        if head and not fresh:
            engine.restore(head)
        while True:
            if engine.count >= MAX_STEPS:
                return status(directory, engine, error="PAPER_LIMIT")
            until = pause(folder)
            delay = POLL_SECONDS
            if until > now_ms():
                info = status(directory, engine, error="FLEET_RATE_LIMIT", retry=until)
                delay = max(delay, (until - now_ms()) / 1000)
            else:
                try:
                    batch = quotes.poll(
                        engine.assets, engine.frame, engine.last, warmup=WARMUP
                    )
                    engine.commit(batch)
                    # The final batch is durable. A ticker failure must not mask
                    # the terminal state or impose a rate-limit pause on a fresh run.
                    if engine.count >= MAX_STEPS:
                        return status(directory, engine, error="PAPER_LIMIT")
                    prices = quotes.ticker(engine.assets)
                    info = status(directory, engine, prices=prices)
                except SessionLimit:
                    return status(directory, engine, error="PAPER_LIMIT")
                except quotes.QuoteError as exc:
                    if exc.retry_after:
                        delay = max(delay, exc.retry_after)
                        replace(
                            folder / "rate-limit",
                            str(now_ms() + delay * 1000).encode("ascii"),
                        )
                    info = status(
                        directory, engine, error=exc.code, retry=now_ms() + delay * 1000
                    )
                    if exc.code in ("FLEET_LAG", "FLEET_FUTURE"):
                        return info
            if not watch:
                return info
            time.sleep(delay)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="mode", required=True)
    for name in ("tick", "watch", "verify"):
        parser = modes.add_parser(name, allow_abbrev=False)
        parser.add_argument("study")
        if name == "verify":
            parser.add_argument("head")
        else:
            parser.add_argument("--fresh", action="store_true")
    args = cli.parse_args(argv)
    try:
        root = args.root or default_root()
        if args.mode == "verify":
            folder = root / "fleet" / "paper" / require_id(args.study)
            engine = Paper(folder, args.study, fleet.read(root, args.study))
            engine.restore(args.head)
            print("PAPER_VERIFIED", engine.head, engine.count)
            return 0
        info = run(root, args.study, watch=args.mode == "watch", fresh=args.fresh)
        if info["error"]:
            print(info["error"], file=sys.stderr)
            return 3
        print(json.dumps(info, ensure_ascii=False))
        return 0
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        ArithmeticError,
        RecursionError,
    ) as exc:
        print("PAPER_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
