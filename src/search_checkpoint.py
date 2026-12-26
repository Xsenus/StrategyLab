"""Restart only the local grid worker. No checkpoint is a published result."""

import json
from math import isfinite

from search_storage import publication_lock, save_block
from vision import DataError, sha

BLOCK = 8


class Checkpoints:
    def __init__(self, base, fingerprint, choices, days):
        self.base = base
        self.fingerprint = fingerprint
        self.choices = choices
        self.days = days
        self.blocks = {}
        self.pending = []

    def path(self, offset):
        return self.base / f".resume-{self.fingerprint}-{offset:03d}.json"

    def decode(self, raw, start):
        try:
            checksum, data = raw.split(b"\n", 1)
            if checksum != sha(data).encode("ascii"):
                raise ValueError()
            fingerprint, offset, records = json.loads(data)
            grid = self.choices[start:start + BLOCK]
            if (fingerprint, offset, len(records)) != (self.fingerprint, start, len(grid)):
                raise ValueError()
            for (row, body, delta), (symbol, family, period, core) in zip(records, grid):
                key = f"{symbol[:3]}-{family}-{period}"
                if (row["id"], row["symbol"], row["family"], row["period"], row["core"]) != (
                    key, symbol, family, period, core
                ):
                    raise ValueError()
                if (sha(body.encode()) != row["hash"] or json.loads(body)["id"] != key
                        or len(delta) != self.days or not all(isfinite(x) for x in delta)):
                    raise ValueError()
            return records
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            raise DataError("CHECKPOINT_INVALID") from error

    def load(self):
        from search_storage import disk_errors

        found = {}
        with disk_errors():
            if not self.base.is_dir():
                return found
        with publication_lock(self.base / ".publish.lock"):
            for start in range(0, len(self.choices), BLOCK):
                path = self.path(start)
                if path.is_symlink():
                    raise DataError("CHECKPOINT_INVALID")
                if not path.exists():
                    continue
                raw = path.read_bytes()
                records = self.decode(raw, start)
                self.blocks[path] = sha(raw)
                found.update(enumerate(records, start))
        return found

    def add(self, index, row, detail, delta):
        # Serialize before the bootstrap pass mutates the classification of rows.
        self.pending.append((row, detail.decode(), delta.tolist()))
        if len(self.pending) < BLOCK and index + 1 < len(self.choices):
            return
        start = index + 1 - len(self.pending)
        data = json.dumps([self.fingerprint, start, self.pending], ensure_ascii=False,
                          separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
        raw = sha(data).encode("ascii") + b"\n" + data
        self.pending.clear()
        path = self.path(start)
        if save_block(path, raw):
            self.blocks[path] = sha(raw)
