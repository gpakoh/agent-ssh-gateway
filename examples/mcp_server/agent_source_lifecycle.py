"""Cooperative admission for the managed source volume, including RO readers.

The project directory inode is the lock object. Participating publishers and
readers take shared admission; maintenance takes exclusive admission. The
reader/maintenance lock needs no file, so read-only mount aliases participate.
Publishers additionally hold a persistent, writer-only mutex in that directory.
This is NOT protection against nonparticipating processes or directory removal.
"""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from examples.mcp_server.agent_paths import managed_source_bundle_path

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class SourceLifecycleError(RuntimeError):
    """Managed source admission was not obtained; no action is authorized."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@contextmanager
def open_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    """Open an absolute directory chain without following symlinks."""
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise ValueError("unmanaged_directory")
    fd = os.open("/", _DIR_FLAGS)
    try:
        for component in path.parts[1:]:
            try:
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, dir_fd=fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


@contextmanager
def source_directory_admission(
    project: str, *, exclusive: bool = False, create: bool = False,
) -> Iterator[int | None]:
    """Acquire one project's inode lock without waiting or creating lock files.

    Legacy unconfigured source storage is a no-op for normal operations, but
    cannot be admitted for maintenance. Only publishers may create directories.
    The held descriptor is valid for the duration of the context.
    """
    raw = managed_source_bundle_path(project, "0" * 40)
    if raw is None:
        if exclusive:
            raise SourceLifecycleError("source_root_unconfigured")
        yield None
        return
    path = Path(raw).parent
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(open_directory(path, create=create))
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            held = os.fstat(fd)
            with open_directory(path) as current_fd:
                current = os.fstat(current_fd)
                if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                    raise SourceLifecycleError("source_lifecycle_directory_changed")
        except BlockingIOError as exc:
            raise SourceLifecycleError("source_lifecycle_contended") from exc
        except (OSError, ValueError) as exc:
            raise SourceLifecycleError("source_lifecycle_unavailable") from exc
        yield fd


_PUBLICATION_LOCK = ".publication.lock"


@contextmanager
def source_publication_admission(project: str) -> Iterator[None]:
    """Single-flight publishing within the existing project source admission.

    Acquire the directory's shared lifecycle lock *before* the writer mutex.
    An outer shared admission may still cover publication through task-pin
    persistence. Readers do not need the writer-only file on RO mounts.
    Contention fails before any bundle generation, with no blocking wait or
    automatic retry. Never unlink the mutex, including during maintenance.
    """
    with source_directory_admission(project, create=True) as directory_fd:
        if directory_fd is None:
            yield
            return
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        try:
            fd = os.open(_PUBLICATION_LOCK, flags, 0o600, dir_fd=directory_fd)
        except OSError as exc:
            raise SourceLifecycleError("source_publication_lock_unavailable") from exc
        try:
            try:
                held = os.fstat(fd)
                if (
                    not stat.S_ISREG(held.st_mode)
                    or held.st_uid != os.geteuid()
                    or held.st_nlink != 1
                    or held.st_mode & 0o077
                    or held.st_dev != os.fstat(directory_fd).st_dev
                ):
                    raise SourceLifecycleError("source_publication_lock_unsafe")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                named = os.stat(_PUBLICATION_LOCK, dir_fd=directory_fd, follow_symlinks=False)
                held = os.fstat(fd)
                if (
                    (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
                    or held.st_mode != named.st_mode
                    or held.st_uid != os.geteuid()
                    or held.st_nlink != 1
                    or not stat.S_ISREG(held.st_mode)
                    or held.st_mode & 0o077
                ):
                    raise SourceLifecycleError("source_publication_lock_changed")
            except BlockingIOError as exc:
                raise SourceLifecycleError("source_publication_contended") from exc
            except OSError as exc:
                raise SourceLifecycleError("source_publication_lock_unavailable") from exc
            yield
        finally:
            os.close(fd)
