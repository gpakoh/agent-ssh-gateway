"""Bounded, atomic publication of a new subtree in a managed candidate.

This is a create-only bootstrap primitive, not an arbitrary multi-file edit.
All files are prepared in a private sibling directory and published by one
Linux renameat2(RENAME_NOREPLACE). No fallback to sequential target writes.
The cooperative candidate lock is not a fence against external processes.
Process death before publication may leave a private staging directory;
power-loss durability and orphan recovery are separate contracts.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any

from app.workspace.edit import WriteError, _symlink_safe_preflight
from app.workspace.maintenance import candidate_directory_admission, managed_candidate_root
from app.workspace.registry import WorkspaceRegistry, get_registry

_MAX_FILES = 64
_MAX_FILE_BYTES = 1_000_000
_MAX_TOTAL_BYTES = 4_000_000
_MAX_DEPTH = 16
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _parts(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or len(path) > 1024:
        raise WriteError("Invalid tree path")
    parts = tuple(path.split("/"))
    if len(parts) > _MAX_DEPTH or any(
        not _SEGMENT.fullmatch(part)
        or part in {".", ".."}
        or part.startswith(".mcp-")
        for part in parts
    ):
        raise WriteError("Invalid tree path")
    return parts


def _identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _absent(root_fd: int, name: str) -> None:
    try:
        os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise WriteError("Tree destination already exists")


def _write_entry(stage_fd: int, parts: tuple[str, ...], data: bytes) -> None:
    parent_fd = os.dup(stage_fd)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, mode=0o755, dir_fd=parent_fd)
            except FileExistsError:
                pass
            child_fd = os.open(part, _DIR_FLAGS, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
        fd = os.open(
            parts[-1], os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644, dir_fd=parent_fd,
        )
        with os.fdopen(fd, "w+b") as stream:
            stream.write(data)
            stream.flush()
            stream.seek(0)
            if stream.read(len(data) + 1) != data:
                raise WriteError("Staged tree content verification failed")
            os.fsync(stream.fileno())
    finally:
        os.close(parent_fd)


def _publish(root_fd: int, stage_name: str, destination: str) -> None:
    # POSIX rename can replace an existing empty directory. Require the
    # kernel's no-replace operation instead, including on destination races.
    libc = ctypes.CDLL(None, use_errno=True)
    args = (root_fd, os.fsencode(stage_name), root_fd, os.fsencode(destination), 1)
    types = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename = getattr(libc, "renameat2", None)
    if rename is not None:
        rename.argtypes = types
        rename.restype = ctypes.c_int
        result = rename(*args)
    else:
        # musl does not export the wrapper on the native x86_64 verifier.
        # Invoke the same Linux syscall only on the known 64-bit ABI;
        # unknown architectures fail closed, never use ordinary rename.
        if (platform.system(), platform.machine(), ctypes.sizeof(ctypes.c_void_p)) != (
            "Linux", "x86_64", 8,
        ):
            raise WriteError("Atomic no-replace tree publication unavailable")
        syscall = getattr(libc, "syscall", None)
        if syscall is None:
            raise WriteError("Atomic no-replace tree publication unavailable")
        syscall.argtypes = [ctypes.c_long, *types]
        syscall.restype = ctypes.c_long
        result = syscall(316, *args)  # Linux x86_64 __NR_renameat2
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _materialize(
    root: Path, root_fd: int, destination: str, entries: list[tuple[tuple[str, ...], bytes]],
) -> None:
    stage_name = ".mcp-tree-" + uuid.uuid4().hex
    os.mkdir(stage_name, mode=0o700, dir_fd=root_fd)
    stage_identity = _identity(os.stat(stage_name, dir_fd=root_fd, follow_symlinks=False))
    published = False
    try:
        stage_fd = os.open(stage_name, _DIR_FLAGS, dir_fd=root_fd)
        try:
            if _identity(os.fstat(stage_fd)) != stage_identity:
                raise WriteError("Tree staging directory changed")
            for parts, data in entries:
                _write_entry(stage_fd, parts, data)
            os.fchmod(stage_fd, 0o755)
            os.fsync(stage_fd)
            if _identity(root.lstat()) != _identity(os.fstat(root_fd)):
                raise WriteError("Candidate root changed before publication")
            if _identity(os.stat(stage_name, dir_fd=root_fd, follow_symlinks=False)) != stage_identity:
                raise WriteError("Tree staging directory changed before publication")
            _publish(root_fd, stage_name, destination)
            published = True
        finally:
            os.close(stage_fd)
    finally:
        if not published:
            # Never recursively remove a substituted directory.
            current = os.stat(stage_name, dir_fd=root_fd, follow_symlinks=False)
            if not stat.S_ISDIR(current.st_mode) or _identity(current) != stage_identity:
                raise WriteError("Tree staging identity changed; cleanup refused")
            if not shutil.rmtree.avoids_symlink_attacks:
                raise WriteError("Safe tree staging cleanup unavailable")
            shutil.rmtree(stage_name, dir_fd=root_fd)


class TreeInputError(WriteError):
    """Pure input failure, with a stable field for API diagnostics."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def prepare_tree_input(
    destination: str, files: dict[str, str],
) -> tuple[list[tuple[tuple[str, ...], bytes]], list[dict[str, Any]], int]:
    """Validate bounded tree input without registry, locks or filesystem I/O."""
    try:
        if len(_parts(destination)) != 1:
            raise WriteError("Tree destination must be one new top-level directory")
    except WriteError as exc:
        raise TreeInputError("destination", str(exc)) from exc
    if not isinstance(files, dict) or not 1 <= len(files) <= _MAX_FILES:
        raise TreeInputError("files", "Tree file count exceeds bounds or is empty")

    entries: list[tuple[tuple[str, ...], bytes]] = []
    manifest: list[dict[str, Any]] = []
    paths: set[tuple[str, ...]] = set()
    total = 0
    try:
        for path, content in files.items():
            parts = _parts(path)
            if not isinstance(content, str) or len(content) > _MAX_FILE_BYTES:
                raise WriteError("Tree file exceeds byte limit or is not text")
            try:
                data = content.encode("utf-8")
            except UnicodeError as exc:
                raise WriteError("Tree content is not valid UTF-8") from exc
            total += len(data)
            if len(data) > _MAX_FILE_BYTES or total > _MAX_TOTAL_BYTES or b"\x00" in data:
                raise WriteError("Tree byte limit exceeded or binary content")
            paths.add(parts)
            entries.append((parts, data))
            manifest.append({
                "path": "/".join((destination, *parts)),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        if any(parts[:i] in paths for parts in paths for i in range(1, len(parts))):
            raise WriteError("Tree file and directory paths conflict")
    except WriteError as exc:
        raise TreeInputError("files", str(exc)) from exc
    manifest.sort(key=lambda entry: entry["path"])
    entries.sort(key=lambda entry: entry[0])
    return entries, manifest, total


def project_apply_tree(
    project_id: str,
    destination: str,
    files: dict[str, str],
    *,
    dry_run: bool = False,
    expected_manifest_sha256: str | None = None,
    registry: WorkspaceRegistry | None = None,
) -> dict[str, Any]:
    """Plan or publish a new top-level subtree; existing targets are refused.

    Apply requires the exact preview manifest hash. The digest binds the
    project, root inode, destination, sorted paths, byte counts and hashes.
    Only registered physical candidate roots are admitted; all destination
    paths (including parent directories) pass existing write policy.
    """
    r = registry or get_registry()
    policy = r._policy
    root = policy._resolve_project_root(project_id)
    if managed_candidate_root(root) != root:
        raise WriteError("Tree bootstrap requires a managed candidate root")
    entries, manifest, total = prepare_tree_input(destination, files)

    with candidate_directory_admission(root, exclusive=True):
        policy.validate_write(project_id, destination)
        policy._check_allowed_roots(root)
        policy._check_system_forbidden(root)
        _symlink_safe_preflight(root / destination, root)
        try:
            root_fd = os.open(root, _DIR_FLAGS)
            try:
                _absent(root_fd, destination)
                for parts, _data in entries:
                    for depth in range(1, len(parts) + 1):
                        relative = "/".join((destination, *parts[:depth]))
                        full = policy.validate_write(project_id, relative)
                        _symlink_safe_preflight(full, root)
                identity = _identity(os.fstat(root_fd))
                if identity != _identity(root.lstat()):
                    raise WriteError("Candidate root changed")
                payload = {
                    "version": 1, "project_id": project_id, "root_identity": identity,
                    "destination": destination, "files": manifest,
                }
                digest = hashlib.sha256(
                    json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                result = {
                    "project_id": project_id, "destination": destination,
                    "file_count": len(entries), "total_bytes": total,
                    "files": manifest, "manifest_sha256": digest, "applied": not dry_run,
                }
                if not dry_run:
                    if expected_manifest_sha256 != digest:
                        raise WriteError("Exact preview manifest hash required")
                    _materialize(root, root_fd, destination, entries)
                return result
            finally:
                os.close(root_fd)
        except WriteError:
            raise
        except OSError as exc:
            raise WriteError("Tree bootstrap filesystem operation failed") from exc
