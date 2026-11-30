"""Non-authorizing observation of an existing private Gitea operation lock."""
from __future__ import annotations

import fcntl
import os
import re
import stat
from pathlib import Path
from typing import Literal

LockObservation = Literal["held", "not_held", "unavailable"]


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _private_lock(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and not info.st_mode & 0o077
    )


def observe_operation_lock(root: Path, lock_digest: str) -> LockObservation:
    """Sample the local exclusive writer lock; never authorize a replay.

    Even a free lock is not evidence of remote non-dispatch or worker exit.
    The sample is not atomic with the independently read receipt.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", lock_digest):
        return "unavailable"
    directory_fd: int | None = None
    lock_fd: int | None = None
    try:
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        directory = os.fstat(directory_fd)
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            return "unavailable"
        name = lock_digest + ".lock"
        before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not _private_lock(before):
            return "unavailable"
        lock_fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=directory_fd,
        )
        opened = os.fstat(lock_fd)
        if not _private_lock(opened) or _identity(opened) != _identity(before):
            return "unavailable"
        result: LockObservation
        try:
            # Shared probes do not mistake another observer for a writer.
            fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            result = "not_held"
        except BlockingIOError:
            result = "held"
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        current_root = root.lstat()
        if (
            not _private_lock(current)
            or _identity(current) != _identity(opened)
            or not stat.S_ISDIR(current_root.st_mode)
            or current_root.st_uid != os.getuid()
            or current_root.st_mode & 0o077
            or _identity(current_root) != _identity(directory)
        ):
            return "unavailable"
        return result
    except OSError:
        return "unavailable"
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
