"""Local search report quota. The owner configures limits outside the request."""

import errno
import os
import shutil
import time
from contextlib import contextmanager

from dataset import publish
from vision import DataError

MIB = 1024 * 1024
LOCK_TIMEOUT = 30.0


def try_lock(lock):
    if os.name == "nt":
        import msvcrt

        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def limit(name, default):
    value = os.getenv(name, str(default))
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise DataError("DISK_CONFIG")
    return int(value) * MIB


@contextmanager
def publication_lock(path):
    """Serialize quota checks and renames across the CLI and the queue.

    Keep the lock file: unlinking it while another process waits would allow
    a third process to acquire a different lock. The OS releases it on exit.
    """
    with path.open("a+b") as lock:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while time.monotonic() < deadline:
            try:
                try_lock(lock)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                left = deadline - time.monotonic()
                if left <= 0:
                    raise DataError("DISK_BUSY") from error
                time.sleep(min(left, 0.1))
        else:
            raise DataError("DISK_BUSY")
        if time.monotonic() >= deadline:
            raise DataError("DISK_BUSY")
        yield


def used_bytes(root):
    total = 0
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                total += used_bytes(entry.path)
            else:
                total += entry.stat(follow_symlinks=False).st_size
    return total


def publish_report(directory, files):
    """Count staged and orphaned reports too. Existing results require no new bytes."""
    root = directory.parent
    try:
        # A published directory is immutable. Re-read all bytes even at capacity.
        if directory.is_dir():
            return publish(directory, files)
        budget = limit("STRATEGYLAB_SEARCH_MIB", 2048)
        reserve = limit("STRATEGYLAB_RESERVE_MIB", 256)
        size = sum(map(len, files.values()))
        root.mkdir(parents=True, exist_ok=True)
        with publication_lock(root / ".publish.lock"):
            if not directory.is_dir() and (
                size + used_bytes(root) > budget
                or size + reserve > shutil.disk_usage(root).free
            ):
                raise DataError("DISK_LIMIT")
            publish(directory, files)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)) or getattr(
            exc, "winerror", None
        ) in (39, 112):
            raise DataError("DISK_LIMIT") from exc
        raise
