"""Local search report quota. The owner configures limits outside the request."""

import errno
import os
import shutil
import stat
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
        _write_block(path, body)
    return True


def _write_block(path, body, *, restore=False):
    """Caller holds the publication lock and has checked capacity."""
    name = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".pending-block-", delete=False) as tmp:
            name = tmp.name
            tmp.write(body)
            tmp.flush()
            os.fsync(tmp.fileno())
        if restore:
            # Only the publishing host has this module. The isolated grid
            # calculator imports search_storage but never writes checkpoints.
            from atomic_directory import publish_new

            publish_new(name, path, "CHECKPOINT_INVALID")
        else:
            os.replace(name, path)
    finally:
        if name is not None and os.path.exists(name):
            os.unlink(name)


def _restore_blocks(retired, quota):
    """Try each verified block once, without masking the publication failure."""
    for path, body in retired.items():
        try:
            if not os.path.lexists(path) and len(body) <= capacity(path.parent, *quota):
                _write_block(path, body, restore=True)
        except (OSError, DataError, ImportError):
            # A second failure can leave fewer blocks for the next run.
            continue


def _verified_block(path, digest, *, missing_ok=False):
    """Check under the publication lock, including just before each removal."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if missing_ok:
            return None  # Another publisher may have retired it before we took the lock.
        raise
    if not stat.S_ISREG(mode):
        raise DataError("CHECKPOINT_INVALID")
    body = path.read_bytes()
    if sha(body) != digest:
        raise DataError("CHECKPOINT_INVALID")
    return body


def _publish_new_report(directory, files, blocks, owned, quota):
    """Release the fewest blocks needed, keeping their verified bytes until publication."""
    size = sum(map(len, files.values()))
    available = capacity(directory.parent, *quota)
    if size <= available:
        return publish(directory, files)
    if size > available + sum(owned.values()):
        raise DataError("DISK_LIMIT")
    retired = {}
    try:
        for path in sorted(owned, key=owned.get, reverse=True):
            body = _verified_block(path, blocks[path])
            retired[path] = body
            path.unlink()
            del owned[path]
            available += len(body)
            if available >= size:
                break
        # Quota counts file lengths. The volume may not have reclaimed them.
        if size > capacity(directory.parent, *quota):
            raise DataError("DISK_LIMIT")
        publish(directory, files)
    except (OSError, DataError):
        # A read-back error can occur after the final rename.
        if not os.path.lexists(directory):
            _restore_blocks(retired, quota)
        raise


def publish_report(directory, files, *, blocks=None):
    """Count staged and orphaned reports too. Existing results require no new bytes."""
    root = directory.parent
    with disk_errors():
        # A published directory is immutable. Re-read all bytes even at capacity.
        if directory.is_dir() and not blocks:
            return publish(directory, files)
        quota = None if directory.is_dir() else limits()
        root.mkdir(parents=True, exist_ok=True)
        with publication_lock(root / ".publish.lock"):
            # Only retire blocks whose entire contents still match this search.
            owned = {}
            for path, digest in (blocks or {}).items():
                if path.parent != root or not path.name.startswith(".resume-"):
                    raise DataError("CHECKPOINT_INVALID")
                body = _verified_block(path, digest, missing_ok=True)
                if body is not None:
                    owned[path] = len(body)
            if directory.is_dir():
                publish(directory, files)
            else:
                _publish_new_report(directory, files, blocks, owned, quota or limits())
            for path in owned:
                _verified_block(path, blocks[path])
                path.unlink()
