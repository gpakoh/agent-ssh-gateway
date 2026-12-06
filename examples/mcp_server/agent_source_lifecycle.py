"""Cooperative admission for the managed source volume, including RO readers.

The project directory inode is the lock object. Participating publishers and
readers take shared admission; maintenance takes exclusive admission. There
is no lock file to create or remove, so read-only mount aliases can participate.
This is NOT protection against nonparticipating processes or directory removal.
"""

from __future__ import annotations

import fcntl
import os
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
