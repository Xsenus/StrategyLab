"""Publish a staged directory only if its destination is still free."""

import ctypes
import errno
import os
import sys

from vision import DataError


def _paths(source, target):
    old, new = os.fsencode(source), os.fsencode(target)
    if b"\0" in old or b"\0" in new:
        raise ValueError("embedded null byte")
    return old, new


def _check(result):
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _macos_rename(source, target):
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renamex_np", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "renamex_np unavailable")
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    rename_excl = 0x00000004  # Darwin <stdio.h> RENAME_EXCL
    _check(rename(*_paths(source, target), rename_excl))


def _linux_rename(source, target):
    # POSIX rename can remove a competing empty directory. Ask the kernel to
    # perform the existence test and rename in the same filesystem operation.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "renameat2 unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    old, new = _paths(source, target)
    at_fdcwd, noreplace = -100, 1
    _check(rename(at_fdcwd, old, at_fdcwd, new, noreplace))


def publish_new(source, target, conflict):
    """Keep the caller's destination diagnostic. Never retry with replacement."""
    try:
        if sys.platform == "win32":
            os.rename(source, target)  # Windows refuses an existing destination.
        elif sys.platform == "darwin":
            _macos_rename(source, target)
        elif sys.platform == "linux":
            _linux_rename(source, target)
        else:
            raise OSError(errno.ENOTSUP, "exclusive directory rename unavailable")
    except OSError as error:
        if error.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOSYS, errno.ENOTSUP,
                           errno.EINVAL) or os.path.lexists(target):
            raise DataError(conflict) from error
        raise
