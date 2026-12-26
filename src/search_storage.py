"""Local search report quota. The owner configures limits outside the request."""

import errno
import os
import shutil
import time
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

from dataset import publish
from vision import DataError, sha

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
def disk_errors():
    """Report a full volume or exhausted filesystem quota at any storage stage."""
    try:
        yield
    except OSError as exc:
        if (exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
                or getattr(exc, "winerror", None) in (39, 112)):
            raise DataError("DISK_LIMIT") from exc
        raise


@contextmanager
def publication_lock(path):
    """Serialize quota checks and renames across the CLI and the queue.

    Keep the lock file: unlinking it while another process waits would allow
    a third process to acquire a different lock. The OS releases it on exit.
    """
    # Checkpoint loading also needs this file, even before a new write.
    with disk_errors(), path.open("a+b") as lock:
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


def limits():
    return limit("STRATEGYLAB_SEARCH_MIB", 2048), limit("STRATEGYLAB_RESERVE_MIB", 256)


def capacity(root, budget, reserve):
    return min(budget - used_bytes(root), shutil.disk_usage(root).free - reserve)


def save_block(path, body):
    """Best-effort scratch space. No new bytes if quota or reserve would be exceeded."""
    root = path.parent
    try:
        budget, reserve = limits()
    except DataError:
        # A previously published report can still be verified without a write.
        return False
    with disk_errors():
        root.mkdir(parents=True, exist_ok=True)
    with publication_lock(root / ".publish.lock"):
        if path.is_symlink():
            raise DataError("CHECKPOINT_INVALID")
        if path.exists():
            if path.read_bytes() != body:
                raise DataError("CHECKPOINT_INVALID")
            return True
        if len(body) > capacity(root, budget, reserve):
            return False
        name = None
        try:
            with NamedTemporaryFile(dir=root, prefix=".pending-block-", delete=False) as tmp:
                name = tmp.name
                tmp.write(body)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(name, path)
        finally:
            if name is not None and os.path.exists(name):
                os.unlink(name)
    return True


def publish_report(directory, files, *, blocks=None):
    """Count staged and orphaned reports too. Existing results require no new bytes."""
    root = directory.parent
    with disk_errors():
        # A published directory is immutable. Re-read all bytes even at capacity.
        if directory.is_dir() and not blocks:
            return publish(directory, files)
        quota = None if directory.is_dir() else limits()
        size = sum(map(len, files.values()))
        root.mkdir(parents=True, exist_ok=True)
        with publication_lock(root / ".publish.lock"):
            # Only retire blocks whose entire contents still match this search.
            owned = []
            for path, digest in (blocks or {}).items():
                if path.parent != root or not path.name.startswith(".resume-") or path.is_symlink():
                    raise DataError("CHECKPOINT_INVALID")
                if path.exists():
                    if sha(path.read_bytes()) != digest:
                        raise DataError("CHECKPOINT_INVALID")
                    owned.append(path)
            if not directory.is_dir():
                quota = quota or limits()
                available = capacity(root, *quota)
                if size > available:
                    if size > available + sum(path.stat().st_size for path in owned):
                        raise DataError("DISK_LIMIT")
                    # Permit publication when only the final report fits. Check
                    # free space again in case the volume did not reclaim bytes.
                    for path in owned:
                        path.unlink()
                    owned.clear()
                    if size > capacity(root, *quota):
                        raise DataError("DISK_LIMIT")
            publish(directory, files)
            for path in owned:
                path.unlink()
