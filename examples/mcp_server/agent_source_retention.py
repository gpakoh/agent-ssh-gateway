"""Read-only, bounded source retention inventory (not a deletion plan).

Task metadata is a conservative pin hint, not proof of absence of readers.
Even a complete scan cannot authorize deletion: publication and task creation
are not atomic with this inventory, and delivery/candidate/attempt evidence
and trusted remote recoverability must be checked separately.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from examples.mcp_server.agent_paths import (
    managed_source_bundle_path,
    task_archive_dir,
    task_tasks_dir,
)
from examples.mcp_server.agent_tasks import resolve_task_source_contract, validate_task_id

_BUNDLE_NAME = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\.bundle")
_MAX_TASK_BYTES = 1024 * 1024
_MAX_METADATA_BYTES = 32 * 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class BundleObservation:
    ref: str
    device: int
    inode: int
    size: int
    allocated_bytes: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class RetentionInventory:
    scan_complete: bool
    incomplete_reason: str | None
    protected_refs: tuple[str, ...]
    review_candidates: tuple[BundleObservation, ...]
    total_bundles: int
    allocated_bytes: int
    excluded_entries: int
    deletion_authorized: bool = False


class _Incomplete(RuntimeError):
    pass


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    """Open every directory component without following symlinks."""
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise _Incomplete("unmanaged_directory")
    fd = os.open("/", _DIR_FLAGS)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


@dataclass
class _Budget:
    entries_left: int
    metadata_left: int = _MAX_METADATA_BYTES

    def entry(self) -> None:
        self.entries_left -= 1
        if self.entries_left < 0:
            raise _Incomplete("entry_budget_exhausted")


def _task_metadata(directory_fd: int, name: str, budget: _Budget) -> dict:
    validate_task_id(name)
    fd = os.open(name, _DIR_FLAGS, dir_fd=directory_fd)
    try:
        meta_fd = os.open(
            "task.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd
        )
        with os.fdopen(meta_fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise _Incomplete("unsafe_task_metadata")
            limit = min(_MAX_TASK_BYTES, budget.metadata_left)
            if before.st_size > limit:
                raise _Incomplete("metadata_budget_exhausted")
            raw = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
            if len(raw) > limit or len(raw) != before.st_size or (
                before.st_size, before.st_mtime_ns, before.st_ctime_ns
            ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise _Incomplete("unstable_task_metadata")
            budget.metadata_left -= len(raw)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise _Incomplete("invalid_task_metadata")
        return data
    finally:
        os.close(fd)


def inventory_source_retention(
    project: str, *, now: float | None = None, min_age_days: int = 30,
    max_entries: int = 10000, max_candidates: int = 64,
) -> RetentionInventory:
    """Inspect one configured project; return oldest unpinned hints, never GC authority.

    All existing task and archive records protect their base and source refs,
    irrespective of state. Unknown legacy/malformed metadata fails closed.
    No blob contents, task messages, host paths or digest values are returned.
    The scan is not a snapshot; concurrent writers may invalidate observations.
    """
    if type(min_age_days) is not int or not 1 <= min_age_days <= 3650:
        raise ValueError("invalid minimum age")
    if type(max_entries) is not int or not 1 <= max_entries <= 10000:
        raise ValueError("invalid entry budget")
    if type(max_candidates) is not int or not 1 <= max_candidates <= 256:
        raise ValueError("invalid candidate budget")
    cutoff_ns = int(((time.time() if now is None else now) - min_age_days * 86400) * 1e9)
    pins: set[str] = set()
    rows: list[BundleObservation] = []
    total = allocated = excluded = 0
    budget = _Budget(max_entries)
    try:
        raw = managed_source_bundle_path(project, "0" * 40)
        if raw is None:
            raise _Incomplete("source_root_unconfigured")
        for folder in (task_tasks_dir(project), task_archive_dir(project)):
            with _directory(Path(folder)) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    budget.entry()
                    contract = resolve_task_source_contract(_task_metadata(fd, entry.name, budget))
                    for key in ("base_ref", "source_ref"):
                        ref = contract[key]
                        if not ref:
                            raise _Incomplete("unknown_task_source")
                        pins.add(ref.lower())
        with _directory(Path(raw).parent) as fd, os.scandir(fd) as entries:
            for entry in entries:
                budget.entry()
                match = _BUNDLE_NAME.fullmatch(entry.name)
                st = entry.stat(follow_symlinks=False)
                if not match or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    excluded += 1
                    continue
                total += 1
                size_on_disk = st.st_blocks * 512
                allocated += size_on_disk
                ref = match.group(1)
                if ref not in pins and st.st_mtime_ns <= cutoff_ns:
                    rows.append(BundleObservation(
                        ref, st.st_dev, st.st_ino, st.st_size, size_on_disk,
                        st.st_mtime_ns, st.st_ctime_ns,
                    ))
    except _Incomplete as exc:
        return RetentionInventory(False, str(exc), tuple(sorted(pins)), (), total, allocated, excluded)
    except (OSError, ValueError, TypeError, RecursionError):
        return RetentionInventory(False, "unverifiable_inventory", tuple(sorted(pins)), (), total, allocated, excluded)
    rows.sort(key=lambda row: (row.mtime_ns, row.ref))
    return RetentionInventory(True, None, tuple(sorted(pins)), tuple(rows[:max_candidates]), total, allocated, excluded)
