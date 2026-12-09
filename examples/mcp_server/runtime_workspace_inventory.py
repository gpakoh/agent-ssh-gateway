"""Bounded forensic inventory of managed task workspaces.

Worker metadata and Git HEAD are observations, never deletion authority.
This module does not execute Git in a worker-controlled repository, follow
symlinks, create lock files, or delete workspace/evidence data.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from examples.mcp_server.agent_paths import (
    managed_workspace_path,
    project_state_key,
    task_archive_dir,
    task_tasks_dir,
)
from examples.mcp_server.agent_source_lifecycle import open_directory
from examples.mcp_server.agent_tasks import resolve_task_source_contract, validate_task_id
from examples.mcp_server.task_candidate import (
    ATTEMPT_BINDING_FILENAME,
    CONTRACT_FILENAME,
    RECEIPT_FILENAME,
    _delivery_contract_sha256,
    verifier_receipt_is_trusted,
)
from examples.mcp_server.verifier_storage import verifier_project_root, verifier_root_config

_MAX_ENTRIES = 1000
_MAX_FILE = 256 * 1024
_MAX_METADATA = 32 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{40}")
_ATTEMPT = re.compile(r"[0-9a-f]{32}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class _Unsafe(ValueError):
    pass


class _BudgetExhausted(RuntimeError):
    """The aggregate observation budget is exhausted; the scan is incomplete."""


@dataclass
class _Budget:
    remaining: int = _MAX_METADATA


@dataclass(frozen=True)
class WorkspaceObservation:
    task_id: str
    device: int | None = None
    inode: int | None = None
    head: str | None = None
    branch: str | None = None
    state_location: str = "unknown"
    base_ref: str | None = None
    source_ref: str | None = None
    attempt_id: str | None = None
    job_id: str | None = None
    delivery_head: str | None = None
    delivery_receipt_sha256: str | None = None
    verifier_key: str | None = None
    verifier_lock: str = "unknown"
    reason: str = "unverifiable_workspace"
    delivery_reason: str | None = None
    deletion_authorized: bool = False


@dataclass(frozen=True)
class WorkspaceInventory:
    project: str
    scan_complete: bool
    incomplete_reason: str | None
    workspaces: tuple[WorkspaceObservation, ...]
    deletion_authorized: bool = False


@contextmanager
def _child(parent: int, name: str) -> Iterator[int]:
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _optional_directory(path: Path) -> Iterator[int | None]:
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(open_directory(path))
        except FileNotFoundError:
            fd = None
        yield fd


def _read(fd: int, name: str, budget: _Budget, *, max_file: int | None = None) -> bytes:
    if max_file is None:
        max_file = _MAX_FILE
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        before = os.fstat(stream.fileno())
        limit = min(max_file, budget.remaining)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _Unsafe("unsafe_metadata")
        if before.st_size > max_file:
            raise _Unsafe("metadata_file_limit_exceeded")
        if before.st_size > budget.remaining:
            raise _BudgetExhausted
        raw = stream.read(limit + 1)
        budget.remaining -= len(raw)
        if budget.remaining < 0:
            raise _BudgetExhausted
        after = os.fstat(stream.fileno())
        if len(raw) > limit or len(raw) != before.st_size or (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise _Unsafe("unstable_metadata")
        return raw


def _json(fd: int, name: str, budget: _Budget) -> dict:
    data = json.loads(_read(fd, name, budget))
    if not isinstance(data, dict):
        raise _Unsafe("invalid_metadata")
    return data


def _task_metadata(parent: int | None, task_id: str, budget: _Budget) -> dict | None:
    if parent is None:
        return None
    try:
        with _child(parent, task_id) as fd:
            return _json(fd, "task.json", budget)
    except FileNotFoundError:
        # Distinguish a missing directory from an incomplete task record.
        try:
            os.stat(task_id, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        raise _Unsafe("incomplete_task_metadata") from None


def _task_metadata_observation(
    parent: int | None, task_id: str, budget: _Budget,
) -> tuple[dict | None, bool]:
    """Distinguish unavailable metadata from an absent task directory.

    The aggregate budget exception must propagate, not qualify a partial
    inventory as complete.
    """
    try:
        return _task_metadata(parent, task_id, budget), False
    except (OSError, ValueError, TypeError, RecursionError):
        return None, True


def _valid_branch(branch: str) -> bool:
    return bool(
        len(branch) <= 1024
        and len(branch.split("/")) <= 64
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch)
        and ".." not in branch
        and not branch.endswith(".")
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in branch.split("/")
        )
    )


def _branch_head(git_fd: int, branch: str, budget: _Budget) -> str | None:
    """Read only the exact validated local ref, without invoking Git."""
    parts = ["refs", "heads", *branch.split("/")]
    try:
        with ExitStack() as stack:
            parent = git_fd
            for part in parts[:-1]:
                parent = stack.enter_context(_child(parent, part))
            raw = _read(parent, parts[-1], budget).decode("ascii").strip()
    except FileNotFoundError:
        # A packed ref may be used only when there is no loose ref.
        try:
            packed = _read(git_fd, "packed-refs", budget).decode("ascii")
        except FileNotFoundError:
            return None
        name = "refs/heads/" + branch
        matches: list[str] = []
        for line in packed.splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            fields = line.split(" ")
            if len(fields) == 2 and fields[1] == name:
                matches.append(fields[0])
        if not matches:
            return None
        if len(matches) != 1 or not _SHA.fullmatch(matches[0]):
            raise _Unsafe("invalid_packed_ref") from None
        return matches[0]
    if not _SHA.fullmatch(raw):
        raise _Unsafe("invalid_loose_ref")
    return raw


def _head(fd: int, budget: _Budget) -> tuple[str | None, str | None]:
    with _child(fd, ".git") as git_fd:
        raw = _read(git_fd, "HEAD", budget).decode("ascii").strip()
        if _SHA.fullmatch(raw):
            return raw, None
        if raw.startswith("ref: refs/heads/"):
            branch = raw.removeprefix("ref: refs/heads/")
            if _valid_branch(branch):
                return _branch_head(git_fd, branch, budget), branch
    raise _Unsafe("unknown_git_head")


def _verifier_lock_state(key: str) -> str:
    """Observe the existing sync inode, never create or unlink a lock.

    A momentary exclusive probe does not fence future verification. This
    observation is useful for retaining busy trees, not permitting deletion.
    """
    try:
        base = Path(verifier_root_config())
        with open_directory(base) as bfd, _child(bfd, key) as fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            try:
                lock = os.open(".sync.lock", flags, dir_fd=fd)
            except FileNotFoundError:
                return "missing_lock"
            try:
                held = os.fstat(lock)
                if (
                    not stat.S_ISREG(held.st_mode)
                    or held.st_nlink != 1
                    or held.st_dev != os.fstat(fd).st_dev
                ):
                    return "unsafe"
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return "busy"
                visible = os.stat(".sync.lock", dir_fd=fd, follow_symlinks=False)
                if (held.st_dev, held.st_ino) != (visible.st_dev, visible.st_ino):
                    return "unsafe"
                return "idle_observed"
            finally:
                os.close(lock)
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unsafe"


def _delivery(
    root: int, project: str, task_id: str, base: str | None, budget: _Budget,
) -> tuple[str | None, str | None, str | None, str | None, str]:
    project_dir = "project-" + hashlib.sha256(project.encode()).hexdigest()[:24]
    task_dir = "task-" + hashlib.sha256(task_id.encode()).hexdigest()[:24]
    try:
        with _child(root, project_dir) as pfd, _child(pfd, task_dir) as tfd:
            # The trusted attempt reservation exists independently of
            # worker metadata and delivery contract publication.
            try:
                binding = _json(tfd, ATTEMPT_BINDING_FILENAME, budget)
            except FileNotFoundError:
                # An existing trusted task directory is not evidence that
                # no attempt was reserved: distinguish it from an absent root.
                return None, None, None, None, "missing_attempt_binding"
            except (OSError, ValueError, TypeError, RecursionError):
                return None, None, None, None, "invalid_attempt_binding"
            if (
                type(binding.get("version")) is not int
                or binding["version"] != 1
                or binding.get("project") != project
                or binding.get("task_id") != task_id
            ):
                return None, None, None, None, "delivery_identity_mismatch"
            attempt = binding.get("attempt_id")
            fingerprint = binding.get("fingerprint")
            job = binding.get("job_id")
            if (
                not isinstance(attempt, str) or not _ATTEMPT.fullmatch(attempt)
                or not isinstance(fingerprint, str) or not fingerprint
                or fingerprint != fingerprint.strip()
            ):
                return None, None, None, None, "invalid_attempt_binding"
            if job is None:
                return attempt, None, None, None, "unbound_attempt"
            if not isinstance(job, str) or not job or job != job.strip():
                return attempt, None, None, None, "invalid_attempt_binding"
            try:
                contract = _json(tfd, CONTRACT_FILENAME, budget)
            except FileNotFoundError:
                return attempt, job, None, None, "missing_delivery_contract"
            except (OSError, ValueError, TypeError, RecursionError):
                return attempt, job, None, None, "invalid_delivery_contract"
            if (
                type(contract.get("version")) is not int
                or contract["version"] != 1
                or contract.get("project") != project
                or contract.get("task_id") != task_id
                or not base or contract.get("base_ref") != base
            ):
                return attempt, job, None, None, "delivery_identity_mismatch"
            attempt_dir = "attempt-" + hashlib.sha256(attempt.encode()).hexdigest()[:24]
            try:
                with _child(tfd, attempt_dir) as afd:
                    receipt = _json(afd, RECEIPT_FILENAME, budget)
            except FileNotFoundError:
                return attempt, job, None, None, "missing_delivery_receipt"
            except (OSError, ValueError, TypeError, RecursionError):
                return attempt, job, None, None, "unverified_delivery_receipt"
            try:
                head = receipt.get("candidate_head_sha")
                if (
                    type(receipt.get("version")) is not int
                    or receipt["version"] != 1
                    or receipt.get("project") != project
                    or receipt.get("task_id") != task_id
                    or receipt.get("attempt_id") != attempt
                    or receipt.get("fingerprint") != fingerprint
                    or receipt.get("job_id") != job
                    or receipt.get("base_head") != base
                    or receipt.get("delivery_contract_sha256") != _delivery_contract_sha256(contract)
                    or not isinstance(head, str) or not _SHA.fullmatch(head)
                    or not verifier_receipt_is_trusted(receipt)
                ):
                    return attempt, job, None, None, "unverified_delivery_receipt"
                digest = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            except (ValueError, TypeError, RecursionError):
                # Digest/provenance validation is part of receipt qualification.
                return attempt, job, None, None, "unverified_delivery_receipt"
            return attempt, job, head, digest, "delivery_observed_requires_remote_and_lease_proof"
    except FileNotFoundError:
        return None, None, None, None, "missing_trusted_task_state"
    except (OSError, ValueError, TypeError, RecursionError):
        # An inaccessible or unsafe trusted directory is not absence.
        return None, None, None, None, "invalid_trusted_task_state"


def _observe(
    root: int, task_id: str, project: str, workspace: Path,
    active: int | None, archive: int | None, delivery: int, budget: _Budget,
) -> WorkspaceObservation:
    try:
        validate_task_id(task_id)
        with _child(root, task_id) as fd:
            identity = os.fstat(fd)
            head, branch = _head(fd, budget)
            verifier_key = Path(verifier_project_root(str(workspace))).name
            observation = WorkspaceObservation(
                task_id=task_id, device=identity.st_dev, inode=identity.st_ino,
                head=head, branch=branch,
                verifier_key=verifier_key, verifier_lock=_verifier_lock_state(verifier_key),
            )
            current, current_invalid = _task_metadata_observation(active, task_id, budget)
            archived, archive_invalid = _task_metadata_observation(archive, task_id, budget)
            if current_invalid or archive_invalid:
                # A failed read is not proof of absence. Prefer the current
                # task guard whenever current state exists or is uncertain.
                location = "tasks" if current_invalid or current is not None else "archive"
                attempt, job, _, _, delivery_reason = _delivery(delivery, project, task_id, None, budget)
                return replace(
                    observation, state_location=location, attempt_id=attempt,
                    job_id=job, reason="invalid_task_metadata", delivery_reason=delivery_reason,
                )
            if (current is not None and archived is not None) or (current is None and archived is None):
                attempt, job, _, _, delivery_reason = _delivery(delivery, project, task_id, None, budget)
                return replace(
                    observation, attempt_id=attempt, job_id=job, delivery_reason=delivery_reason,
                    reason="ambiguous_task_state" if current is not None else "missing_task_state",
                )
            meta = current if current is not None else archived
            assert meta is not None
            location = "tasks" if current is not None else "archive"
            if meta.get("task_id") != task_id:
                # Preserve independent trusted attempt evidence even when the
                # worker record belongs to a different task. Its base and
                # source identities must not be used to qualify delivery.
                attempt, job, _, _, delivery_reason = _delivery(delivery, project, task_id, None, budget)
                return replace(
                    observation, state_location=location, attempt_id=attempt,
                    job_id=job, reason="task_identity_mismatch", delivery_reason=delivery_reason,
                )
            try:
                contract = resolve_task_source_contract(meta)
            except (ValueError, TypeError):
                # Invalid worker provenance must not erase the independent
                # trusted preclaim or make a current task look absent.
                attempt, job, _, _, delivery_reason = _delivery(delivery, project, task_id, None, budget)
                return replace(
                    observation, state_location=location, attempt_id=attempt,
                    job_id=job, reason="invalid_task_source_contract", delivery_reason=delivery_reason,
                )
            base = contract["base_ref"]
            source = contract["source_ref"]
            attempt, job, delivered, receipt_digest, reason = _delivery(
                delivery, project, task_id, base, budget,
            )
            delivery_reason = reason
            if current is not None:
                reason = "current_task_state"
            elif branch is not None or head is None:
                reason = "symbolic_head_requires_review"
            elif head != source:
                reason = "workspace_head_differs_from_source"
            return replace(
                observation, state_location=location, base_ref=base, source_ref=source,
                attempt_id=attempt, job_id=job, delivery_head=delivered,
                delivery_receipt_sha256=receipt_digest, reason=reason, delivery_reason=delivery_reason,
            )
    except _Unsafe as exc:
        return WorkspaceObservation(task_id, reason=str(exc))
    except (OSError, ValueError, TypeError, RecursionError):
        return WorkspaceObservation(task_id)


def observe_runtime_workspace(project: str, task_id: str) -> WorkspaceObservation:
    """Observe one exact task without scanning other project workspaces."""
    validate_task_id(task_id)
    raw = managed_workspace_path(project, task_id)
    tasks = Path(task_tasks_dir(project))
    archive = Path(task_archive_dir(project))
    delivery = os.environ.get("MCP_TASK_CANDIDATE_ROOT", "").strip()
    if raw is None or not tasks.is_absolute() or not archive.is_absolute() or not delivery:
        return WorkspaceObservation(task_id, reason="runtime_roots_unconfigured")
    workspace = Path(raw)
    if workspace.name != task_id or workspace.parent.name != project_state_key(project):
        return WorkspaceObservation(task_id, reason="workspace_identity_mismatch")
    try:
        with (
            open_directory(workspace.parent) as wfd,
            _optional_directory(tasks) as active_fd,
            _optional_directory(archive) as archive_fd,
            open_directory(Path(delivery)) as delivery_fd,
        ):
            return _observe(
                wfd, task_id, project, workspace, active_fd, archive_fd, delivery_fd, _Budget(remaining=_MAX_METADATA),
            )
    except _BudgetExhausted:
        return WorkspaceObservation(task_id, reason="metadata_budget_exhausted")
    except (OSError, ValueError, TypeError, RecursionError):
        return WorkspaceObservation(task_id, reason="runtime_inventory_unavailable")


def observation_sha256(observation: WorkspaceObservation) -> str:
    """Bind the preview to identity evidence, not the transient lock probe."""
    data = asdict(observation)
    data.pop("verifier_lock")
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class WorkspaceTreeEvidence:
    """Content comparison only; never proof of Git metadata or deletion safety."""

    task_id: str
    head: str
    matches_reference: bool
    reason: str
    entries_observed: int = 0
    bytes_read: int = 0
    deletion_authorized: bool = False


_MAX_TREE_ENTRIES = 20_000
_MAX_TREE_BYTES = 512 * 1024 * 1024
_MAX_TREE_DEPTH = 64


def _stat_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
        value.st_size, value.st_mtime_ns, value.st_ctime_ns,
    )


def compare_runtime_workspace_tree(
    project: str, task_id: str, *, expected_head: str,
    reference_manifest: dict[str, tuple[str, str, str]],
) -> WorkspaceTreeEvidence:
    """Compare exact filesystem bytes to an independently trusted Git tree.

    The manifest uses candidate_orphan_finalize._tree_manifest's format and
    MUST be derived from a trusted reference for expected_head, not the worker.
    This is an internal read-only primitive, not a caller-supplied cleanup
    contract. No Git commands run in the worker. Extra entries, including
    ignored files and empty directories, are retained. The root .git directory
    is excluded from content comparison; index, refs, objects, leases and
    remote reachability require independent proof. Not an atomic snapshot.
    """
    validate_task_id(task_id)
    if not _SHA.fullmatch(expected_head):
        raise ValueError("invalid expected workspace head")
    count = 0
    total = 0
    seen: set[str] = set()

    def result(matches: bool, reason: str) -> WorkspaceTreeEvidence:
        return WorkspaceTreeEvidence(task_id, expected_head, matches, reason, count, total)

    def verify(fd: int, prefix: str, root_dev: int, depth: int) -> None:
        nonlocal count, total
        if depth > _MAX_TREE_DEPTH:
            raise _Unsafe("tree_depth_exhausted")
        before_dir = os.fstat(fd)
        with os.scandir(fd) as entries:
            for entry in entries:
                rel = prefix + entry.name
                meta = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if meta.st_dev != root_dev:
                    raise _Unsafe("tree_cross_device")
                if rel == ".git":
                    if not stat.S_ISDIR(meta.st_mode):
                        raise _Unsafe("unsafe_git_directory")
                    continue
                count += 1
                if count > _MAX_TREE_ENTRIES:
                    raise _Unsafe("tree_entry_budget_exhausted")
                expected = reference_manifest.get(rel)
                if expected is None:
                    raise _Unsafe("extra_workspace_entry")
                mode, kind, oid = expected
                if not _SHA.fullmatch(oid):
                    raise _Unsafe("invalid_reference_manifest")
                seen.add(rel)
                if stat.S_ISDIR(meta.st_mode):
                    if (mode, kind) != ("040000", "tree"):
                        raise _Unsafe("workspace_entry_type_mismatch")
                    with _child(fd, entry.name) as child_fd:
                        if _stat_identity(os.fstat(child_fd)) != _stat_identity(meta):
                            raise _Unsafe("workspace_entry_changed")
                        verify(child_fd, rel + "/", root_dev, depth + 1)
                elif stat.S_ISLNK(meta.st_mode):
                    if (mode, kind) != ("120000", "blob") or meta.st_nlink != 1:
                        raise _Unsafe("workspace_entry_type_mismatch")
                    target = os.fsencode(os.readlink(entry.name, dir_fd=fd))
                    total += len(target)
                    if total > _MAX_TREE_BYTES:
                        raise _Unsafe("tree_byte_budget_exhausted")
                    if hashlib.sha1(f"blob {len(target)}\0".encode() + target).hexdigest() != oid:
                        raise _Unsafe("workspace_content_mismatch")
                elif stat.S_ISREG(meta.st_mode):
                    if kind != "blob" or mode not in {"100644", "100755"} or meta.st_nlink != 1:
                        raise _Unsafe("workspace_entry_type_mismatch")
                    if bool(meta.st_mode & 0o111) != (mode == "100755"):
                        raise _Unsafe("workspace_mode_mismatch")
                    if meta.st_size > _MAX_TREE_BYTES - total:
                        raise _Unsafe("tree_byte_budget_exhausted")
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                    with os.fdopen(os.open(entry.name, flags, dir_fd=fd), "rb") as stream:
                        if _stat_identity(os.fstat(stream.fileno())) != _stat_identity(meta):
                            raise _Unsafe("workspace_entry_changed")
                        digest = hashlib.sha1(f"blob {meta.st_size}\0".encode())
                        remaining = meta.st_size
                        while remaining:
                            chunk = stream.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise _Unsafe("workspace_entry_changed")
                            remaining -= len(chunk)
                            total += len(chunk)
                            digest.update(chunk)
                        if stream.read(1) or _stat_identity(os.fstat(stream.fileno())) != _stat_identity(meta):
                            raise _Unsafe("workspace_entry_changed")
                        if digest.hexdigest() != oid:
                            raise _Unsafe("workspace_content_mismatch")
                else:
                    raise _Unsafe("unsupported_workspace_entry")
                if _stat_identity(os.stat(entry.name, dir_fd=fd, follow_symlinks=False)) != _stat_identity(meta):
                    raise _Unsafe("workspace_entry_changed")
        if _stat_identity(os.fstat(fd)) != _stat_identity(before_dir):
            raise _Unsafe("workspace_directory_changed")

    try:
        if len(reference_manifest) > _MAX_TREE_ENTRIES:
            return result(False, "tree_entry_budget_exhausted")
        raw = managed_workspace_path(project, task_id)
        if raw is None:
            return result(False, "runtime_roots_unconfigured")
        workspace = Path(raw)
        if workspace.name != task_id or workspace.parent.name != project_state_key(project):
            return result(False, "workspace_identity_mismatch")
        with open_directory(workspace.parent) as parent, _child(parent, task_id) as fd:
            identity = os.fstat(fd)
            if identity.st_dev != os.fstat(parent).st_dev:
                return result(False, "tree_cross_device")
            initial_head = _head(fd, _Budget(remaining=_MAX_METADATA))
            if initial_head[0] != expected_head:
                return result(False, "workspace_head_mismatch")
            verify(fd, "", identity.st_dev, 0)
            if len(seen) != len(reference_manifest):
                return result(False, "missing_workspace_entry")
            if (
                _stat_identity(os.stat(task_id, dir_fd=parent, follow_symlinks=False)) != _stat_identity(identity)
                or _head(fd, _Budget(remaining=_MAX_METADATA)) != initial_head
            ):
                return result(False, "workspace_identity_changed")
        return result(True, "tree_matches_reference_git_metadata_unverified")
    except _Unsafe as exc:
        return result(False, str(exc))
    except _BudgetExhausted:
        return result(False, "metadata_budget_exhausted")
    except (OSError, ValueError, TypeError, RecursionError):
        return result(False, "workspace_tree_unavailable")


@dataclass(frozen=True)
class WorkspaceIndexEvidence:
    matches_reference: bool
    reason: str
    index_sha256: str | None = None
    entries_observed: int = 0


_MAX_INDEX_BYTES = 8 * 1024 * 1024


def _index_entries(raw: bytes) -> dict[str, tuple[str, str]]:
    """Parse only bounded SHA-1 index v2/v3 without extended flags.

    Do not execute Git against the worker's config or object database.
    Unknown index formats/extensions are deliberately retained for review.
    """
    import struct

    if len(raw) < 32 or raw[:4] != b"DIRC" or hashlib.sha1(raw[:-20]).digest() != raw[-20:]:
        raise _Unsafe("invalid_workspace_index")
    version, count = struct.unpack_from(">II", raw, 4)
    if version not in (2, 3):
        raise _Unsafe("unsupported_index_version")
    if count > _MAX_TREE_ENTRIES:
        raise _Unsafe("index_entry_budget_exhausted")
    end = len(raw) - 20
    offset = 12
    entries: dict[str, tuple[str, str]] = {}
    previous: bytes | None = None
    for _ in range(count):
        start = offset
        if start + 63 > end:
            raise _Unsafe("invalid_workspace_index")
        mode = struct.unpack_from(">I", raw, start + 24)[0]
        oid = raw[start + 40:start + 60].hex()
        flags = struct.unpack_from(">H", raw, start + 60)[0]
        if flags & 0x3000:
            raise _Unsafe("unmerged_workspace_index")
        if flags & 0xC000:
            raise _Unsafe("unsupported_index_flags")
        name_end = raw.find(b"\0", start + 62, end)
        if name_end < 0:
            raise _Unsafe("invalid_workspace_index")
        name = raw[start + 62:name_end]
        path = os.fsdecode(name)
        if (
            not name or (previous is not None and name <= previous)
            or (flags & 0xFFF) != min(len(name), 0xFFF)
            or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
            or mode not in (0o100644, 0o100755, 0o120000)
        ):
            raise _Unsafe("unsupported_index_entry")
        offset = start + ((name_end + 1 - start + 7) // 8) * 8
        if offset > end or any(raw[name_end:offset]):
            raise _Unsafe("invalid_workspace_index")
        entries[path] = (f"{mode:06o}", oid)
        previous = name
    # TREE is a derived cache, not staged content. Other extensions may carry
    # split-index entries, conflict recovery data or unsupported state.
    cache_seen = False
    while offset < end:
        if end - offset < 8:
            raise _Unsafe("invalid_workspace_index")
        signature = raw[offset:offset + 4]
        size = struct.unpack_from(">I", raw, offset + 4)[0]
        if signature != b"TREE" or cache_seen:
            raise _Unsafe("unsupported_index_extension")
        offset += 8 + size
        if offset > end:
            raise _Unsafe("invalid_workspace_index")
        cache_seen = True
    return entries


def compare_runtime_workspace_index(
    project: str, task_id: str, *, expected_head: str,
    reference_manifest: dict[str, tuple[str, str, str]],
) -> WorkspaceIndexEvidence:
    """Compare staged paths/modes/blob IDs to the independently trusted tree."""
    validate_task_id(task_id)
    if not _SHA.fullmatch(expected_head):
        raise ValueError("invalid expected workspace head")
    digest = None
    count = 0
    try:
        raw = managed_workspace_path(project, task_id)
        if raw is None:
            return WorkspaceIndexEvidence(False, "runtime_roots_unconfigured")
        workspace = Path(raw)
        if workspace.name != task_id or workspace.parent.name != project_state_key(project):
            return WorkspaceIndexEvidence(False, "workspace_identity_mismatch")
        budget = _Budget(remaining=_MAX_METADATA)
        with open_directory(workspace.parent) as parent, _child(parent, task_id) as fd:
            identity = os.fstat(fd)
            if identity.st_dev != os.fstat(parent).st_dev:
                raise _Unsafe("tree_cross_device")
            initial_head = _head(fd, budget)
            if initial_head[0] != expected_head:
                raise _Unsafe("workspace_head_mismatch")
            with _child(fd, ".git") as git_fd:
                git_identity = os.fstat(git_fd)
                if git_identity.st_dev != identity.st_dev:
                    raise _Unsafe("tree_cross_device")
                try:
                    os.stat("index.lock", dir_fd=git_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise _Unsafe("workspace_index_locked")
                index = _read(git_fd, "index", budget, max_file=_MAX_INDEX_BYTES)
                digest = hashlib.sha256(index).hexdigest()
                entries = _index_entries(index)
                count = len(entries)
                expected = {
                    path: (mode, oid) for path, (mode, kind, oid) in reference_manifest.items()
                    if kind == "blob"
                }
                if entries != expected:
                    raise _Unsafe("workspace_index_differs_from_reference")
                if (
                    _read(git_fd, "index", budget, max_file=_MAX_INDEX_BYTES) != index
                    or _stat_identity(os.stat(".git", dir_fd=fd, follow_symlinks=False))
                    != _stat_identity(git_identity)
                ):
                    raise _Unsafe("workspace_index_changed")
            if (
                _stat_identity(os.stat(task_id, dir_fd=parent, follow_symlinks=False))
                != _stat_identity(identity) or _head(fd, budget) != initial_head
            ):
                raise _Unsafe("workspace_identity_changed")
        return WorkspaceIndexEvidence(True, "index_matches_reference_objects_unverified", digest, count)
    except _Unsafe as exc:
        return WorkspaceIndexEvidence(False, str(exc), digest, count)
    except _BudgetExhausted:
        return WorkspaceIndexEvidence(False, "metadata_budget_exhausted", digest, count)
    except (OSError, ValueError, TypeError):
        return WorkspaceIndexEvidence(False, "workspace_index_unavailable", digest, count)


@dataclass(frozen=True)
class WorkspaceReconciliation:
    project: str
    task_id: str
    observation_sha256: str
    reason: str
    remote_branch: str | None = None
    remote_head: str | None = None
    workspace_head_reachable: bool | None = None
    delivery_head_reachable: bool | None = None
    tree: WorkspaceTreeEvidence | None = None
    index: WorkspaceIndexEvidence | None = None
    refs: WorkspaceRefsEvidence | None = None
    objects: WorkspaceObjectsEvidence | None = None
    deletion_authorized: bool = False


_REFERENCE_OUTPUT_LIMIT = 4_000_000
_REFERENCE_TIMEOUT = 30


def _reference_git(repo: Path, args: list[str], *, pass_fds: tuple[int, ...] = ()) -> tuple[int, bytes]:
    """Bounded local object reads only, never fetch or trust worker Git config."""
    import selectors
    import signal
    import subprocess
    import sys
    import time

    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_GRAFT_FILE": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    command = [
        "git", "--no-replace-objects", "-c", f"safe.directory={repo}",
        "-c", "protocol.allow=never", "-c", "core.commitGraph=false", *args,
    ]
    if pass_fds:
        # Pack expansion is driven by untrusted bytes. Apply child-only
        # resource limits before parsing and bound subprocess descendants.
        launcher = (
            "import os, resource, sys\n"
            "for kind, cap in ((resource.RLIMIT_AS, 1073741824), "
            "(resource.RLIMIT_CPU, 30), (resource.RLIMIT_FSIZE, 0), "
            "(resource.RLIMIT_CORE, 0)):\n"
            "    _, hard = resource.getrlimit(kind)\n"
            "    bound = cap if hard == resource.RLIM_INFINITY else min(cap, hard)\n"
            "    resource.setrlimit(kind, (bound, bound))\n"
            "os.execvp(sys.argv[1], sys.argv[1:])\n"
        )
        command = [sys.executable, "-I", "-S", "-c", launcher, *command]
    deadline = time.monotonic() + _REFERENCE_TIMEOUT
    output = bytearray()
    with subprocess.Popen(
        command, cwd=repo, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=pass_fds,
        start_new_session=True,
    ) as process:
        completed = False
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise _Unsafe("reference_git_timeout")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    if len(output) + len(chunk) > _REFERENCE_OUTPUT_LIMIT:
                        raise _Unsafe("reference_output_budget_exhausted")
                    output.extend(chunk)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Unsafe("reference_git_timeout")
            try:
                code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise _Unsafe("reference_git_timeout") from exc
            completed = True
            return code, bytes(output)
        finally:
            if not completed:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def _reference_ancestor(repo: Path, head: str, remote: str) -> bool:
    for sha in (head, remote):
        if not _SHA.fullmatch(sha):
            raise _Unsafe("invalid_reference_commit")
        code, raw = _reference_git(repo, ["rev-parse", "--verify", f"{sha}^{{commit}}"])
        if code != 0 or raw.strip() != sha.encode("ascii"):
            raise _Unsafe("reference_commit_unavailable")
    code, _ = _reference_git(repo, ["merge-base", "--is-ancestor", head, remote])
    if code not in (0, 1):
        raise _Unsafe("reference_ancestry_unavailable")
    return code == 0


def _reference_manifest(repo: Path, head: str) -> dict[str, tuple[str, str, str]]:
    code, raw = _reference_git(repo, ["ls-tree", "-r", "-t", "-z", "--full-tree", head])
    if code != 0 or (raw and not raw.endswith(b"\0")):
        raise _Unsafe("reference_tree_unavailable")
    manifest: dict[str, tuple[str, str, str]] = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        identity, name = record.split(b"\t", 1)
        mode, kind, oid = identity.decode("ascii").split(" ")
        path = os.fsdecode(name)
        if (
            not path or path in manifest or not _SHA.fullmatch(oid)
            or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
            or (mode, kind) not in {
                ("040000", "tree"), ("100644", "blob"), ("100755", "blob"), ("120000", "blob"),
            }
        ):
            raise _Unsafe("unsupported_reference_tree")
        if len(manifest) >= _MAX_TREE_ENTRIES:
            raise _Unsafe("tree_entry_budget_exhausted")
        manifest[path] = (mode, kind, oid)
    return manifest


@dataclass(frozen=True)
class WorkspaceRefsEvidence:
    all_commits_reachable: bool | None
    reason: str
    metadata_sha256: str | None = None
    commits_observed: int = 0


_MAX_REF_FILES = 2000
_MAX_REF_COMMITS = 512
_ZERO_SHA = "0" * 40


def _reference_metadata(git_fd: int) -> tuple[str, set[str]]:
    """Collect all observed ref and reflog commit IDs without Git execution.

    Packed refs shadowed by loose refs are retained conservatively. Unknown
    ref formats, operation state and tag objects require manual review.
    """
    budget = _Budget(remaining=_MAX_METADATA)
    root_dev = os.fstat(git_fd).st_dev
    records: dict[str, str] = {}
    commits: set[str] = set()
    refs: dict[str, str] = {}
    symbols: dict[str, str] = {}
    entries = 0

    def add(sha: str, *, allow_zero: bool = False) -> None:
        if not _SHA.fullmatch(sha) or (sha == _ZERO_SHA and not allow_zero):
            raise _Unsafe("invalid_workspace_ref")
        if sha != _ZERO_SHA:
            commits.add(sha)
        if len(commits) > _MAX_REF_COMMITS:
            raise _Unsafe("ref_commit_budget_exhausted")

    def read(fd: int, name: str, path: str) -> bytes:
        meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if meta.st_dev != root_dev:
            raise _Unsafe("tree_cross_device")
        raw = _read(fd, name, budget)
        if _stat_identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _stat_identity(meta):
            raise _Unsafe("workspace_refs_changed")
        records[path] = hashlib.sha256(raw).hexdigest()
        return raw

    def walk(fd: int, prefix: str, depth: int) -> None:
        nonlocal entries
        if depth > _MAX_TREE_DEPTH:
            raise _Unsafe("ref_depth_budget_exhausted")
        before = os.fstat(fd)
        if before.st_dev != root_dev:
            raise _Unsafe("tree_cross_device")
        with os.scandir(fd) as children:
            for child in children:
                entries += 1
                if entries > _MAX_REF_FILES:
                    raise _Unsafe("ref_file_budget_exhausted")
                name = child.name
                path = prefix + "/" + name
                if name.endswith(".lock"):
                    raise _Unsafe("workspace_ref_locked")
                meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(meta.st_mode):
                    with _child(fd, name) as nested:
                        if _stat_identity(os.fstat(nested)) != _stat_identity(meta):
                            raise _Unsafe("workspace_refs_changed")
                        walk(nested, path, depth + 1)
                else:
                    raw = read(fd, name, path)
                    if prefix == "refs" or prefix.startswith("refs/"):
                        value = raw.decode("ascii").strip()
                        if not _valid_branch(path.removeprefix("refs/")):
                            raise _Unsafe("invalid_workspace_ref")
                        if value.startswith("ref: refs/"):
                            target = value.removeprefix("ref: ")
                            if not _valid_branch(target.removeprefix("refs/")):
                                raise _Unsafe("invalid_workspace_ref")
                            symbols[path] = target
                        else:
                            add(value)
                            refs[path] = value
                    else:
                        for line in raw.splitlines():
                            fields = line.split(b" ", 2)
                            if len(fields) != 3 or not fields[2]:
                                raise _Unsafe("invalid_workspace_reflog")
                            add(fields[0].decode("ascii"), allow_zero=True)
                            add(fields[1].decode("ascii"), allow_zero=True)
        if _stat_identity(os.fstat(fd)) != _stat_identity(before):
            raise _Unsafe("workspace_refs_changed")

    for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
        "BISECT_HEAD", "AUTO_MERGE", "rebase-apply", "rebase-merge",
        "sequencer", "BISECT_LOG", "shallow", "commondir", "gitdir",
        "packed-refs.lock", "HEAD.lock", "index.lock",
        "worktrees", "modules", "reftable", "MERGE_AUTOSTASH",
    ):
        try:
            os.stat(name, dir_fd=git_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise _Unsafe("workspace_git_operation_or_unsupported_layout")

    # Grafts alter commit ancestry outside refs. Never follow a worker's
    # info directory symlink to inspect this legacy metadata.
    try:
        with _child(git_fd, "info") as info_fd:
            if os.fstat(info_fd).st_dev != root_dev:
                raise _Unsafe("tree_cross_device")
            try:
                os.stat("grafts", dir_fd=info_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise _Unsafe("workspace_git_operation_or_unsupported_layout")
    except FileNotFoundError:
        pass

    try:
        packed = read(git_fd, "packed-refs", "packed-refs").decode("ascii")
    except FileNotFoundError:
        packed = ""
    previous = False
    for line in packed.splitlines():
        if line.startswith("#"):
            previous = False
            continue
        if line.startswith("^") and previous:
            add(line[1:])
            previous = False
            continue
        fields = line.split(" ")
        if (
            len(fields) != 2 or not fields[1].startswith("refs/")
            or not _valid_branch(fields[1].removeprefix("refs/"))
            or fields[1] in refs
        ):
            raise _Unsafe("invalid_packed_ref")
        add(fields[0])
        refs[fields[1]] = fields[0]
        previous = True

    for name in ("refs", "logs"):
        try:
            with _child(git_fd, name) as fd:
                walk(fd, name, 0)
        except FileNotFoundError:
            # Only absence of the root itself is allowed.
            try:
                os.stat(name, dir_fd=git_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise _Unsafe("workspace_refs_changed") from None

    for path in symbols:
        target = symbols[path]
        visited = {path}
        while target in symbols:
            if target in visited:
                raise _Unsafe("invalid_symbolic_ref")
            visited.add(target)
            target = symbols[target]
        if target not in refs:
            raise _Unsafe("unresolved_symbolic_ref")

    for name in ("ORIG_HEAD", "FETCH_HEAD"):
        try:
            raw = read(git_fd, name, name)
        except FileNotFoundError:
            continue
        if name == "ORIG_HEAD":
            add(raw.decode("ascii").strip())
        else:
            for fetch_line in raw.splitlines():
                fetch_fields = fetch_line.split(b"\t", 2)
                if len(fetch_fields) != 3:
                    raise _Unsafe("invalid_fetch_head")
                add(fetch_fields[0].decode("ascii"))

    digest = hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()
    return digest, commits


def observe_runtime_workspace_refs(
    project: str, task_id: str, *, expected_head: str,
    reference_repo: Path, remote_head: str,
) -> WorkspaceRefsEvidence:
    """Check all observed ref/reflog commits against the trusted remote tip.

    The reference repo is the already resolved control-plane source, never
    worker-provided. This is not a proof of unreachable object preservation.
    """
    validate_task_id(task_id)
    if not _SHA.fullmatch(expected_head) or not _SHA.fullmatch(remote_head):
        raise ValueError("invalid expected workspace or remote head")
    digest = None
    count = 0
    try:
        raw = managed_workspace_path(project, task_id)
        if raw is None:
            return WorkspaceRefsEvidence(None, "runtime_roots_unconfigured")
        workspace = Path(raw)
        if workspace.name != task_id or workspace.parent.name != project_state_key(project):
            return WorkspaceRefsEvidence(None, "workspace_identity_mismatch")
        with open_directory(workspace.parent) as parent, _child(parent, task_id) as fd:
            identity = os.fstat(fd)
            if identity.st_dev != os.fstat(parent).st_dev:
                raise _Unsafe("tree_cross_device")
            initial_head = _head(fd, _Budget(remaining=_MAX_METADATA))
            if initial_head[0] != expected_head:
                raise _Unsafe("workspace_head_mismatch")
            with _child(fd, ".git") as git_fd:
                git_identity = os.fstat(git_fd)
                if git_identity.st_dev != identity.st_dev:
                    raise _Unsafe("tree_cross_device")
                digest, commits = _reference_metadata(git_fd)
                commits.add(expected_head)
                count = len(commits)
                ordered = sorted(commits | {remote_head})
                # Resolve each exact ID as a commit first. A tag, missing
                # object or blob must not silently disappear from rev-list.
                code, resolved = _reference_git(
                    reference_repo, ["rev-parse", *[f"{sha}^{{commit}}" for sha in ordered]],
                )
                if code != 0 or resolved.splitlines() != [sha.encode("ascii") for sha in ordered]:
                    raise _Unsafe("ref_commit_unavailable_or_unsupported")
                code, outstanding = _reference_git(
                    reference_repo, ["rev-list", "--max-count=1", *sorted(commits), "--not", remote_head],
                )
                if code != 0:
                    raise _Unsafe("ref_ancestry_unavailable")
                if outstanding and not _SHA.fullmatch(outstanding.decode("ascii").strip()):
                    raise _Unsafe("ref_ancestry_unavailable")
                reachable = not outstanding
                if (
                    _reference_metadata(git_fd)[0] != digest
                    or _stat_identity(os.stat(".git", dir_fd=fd, follow_symlinks=False))
                    != _stat_identity(git_identity)
                ):
                    raise _Unsafe("workspace_refs_changed")
            if (
                _stat_identity(os.stat(task_id, dir_fd=parent, follow_symlinks=False))
                != _stat_identity(identity) or _head(fd, _Budget(remaining=_MAX_METADATA)) != initial_head
            ):
                raise _Unsafe("workspace_identity_changed")
        return WorkspaceRefsEvidence(
            reachable,
            "refs_reachable_objects_unverified" if reachable else "local_ref_or_reflog_not_in_remote_default",
            digest, count,
        )
    except _Unsafe as exc:
        return WorkspaceRefsEvidence(None, str(exc), digest, count)
    except _BudgetExhausted:
        return WorkspaceRefsEvidence(None, "metadata_budget_exhausted", digest, count)
    except (OSError, ValueError, TypeError, RecursionError):
        return WorkspaceRefsEvidence(None, "workspace_refs_unavailable", digest, count)


@dataclass(frozen=True)
class WorkspaceObjectsEvidence:
    all_objects_reachable: bool | None
    reason: str
    object_ids_sha256: str | None = None
    objects_observed: int = 0


_MAX_OBJECTS = 80_000
_MAX_OBJECT_BYTES = 512 * 1024 * 1024
_MAX_LOOSE_BYTES = 8 * 1024 * 1024
_MAX_PACKS = 16
_PACK_NAME = re.compile(r"pack-[0-9a-f]{40}\.(pack|idx|rev|bitmap)")
_LOOSE_DIR = re.compile(r"[0-9a-f]{2}")
_LOOSE_NAME = re.compile(r"[0-9a-f]{38}")


def _loose_object_oid(raw: bytes) -> str:
    import zlib

    try:
        decoder = zlib.decompressobj()
        data = decoder.decompress(raw, _MAX_LOOSE_BYTES + 1)
    except zlib.error as exc:
        raise _Unsafe("invalid_loose_object") from exc
    if len(data) > _MAX_LOOSE_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise _Unsafe("unsupported_loose_object_size_or_format")
    header, separator, body = data.partition(b"\0")
    kind, space, length = header.partition(b" ")
    if (
        not separator or not space or kind not in {b"blob", b"tree", b"commit", b"tag"}
        or length != str(len(body)).encode("ascii")
    ):
        raise _Unsafe("invalid_loose_object")
    return hashlib.sha1(data).hexdigest()


def _object_inventory(
    git_fd: int, reference_repo: Path,
) -> tuple[set[str], dict[str, tuple[int, ...]]]:
    """Read worker object files as data; never use its repository as Git cwd.

    Pack verification uses a pinned directory descriptor and a trusted Git
    context. No Git config, alternate or hook from the worker is consumed.
    This is still a non-atomic observation, not a lifecycle fence.
    """
    ids: set[str] = set()
    observed: dict[str, tuple[int, ...]] = {}
    total = 0
    root_dev = os.fstat(git_fd).st_dev

    def remember(fd: int, name: str, rel: str, *, directory: bool = False) -> os.stat_result:
        nonlocal total
        meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if meta.st_dev != root_dev:
            raise _Unsafe("tree_cross_device")
        if directory:
            if not stat.S_ISDIR(meta.st_mode):
                raise _Unsafe("unsupported_object_layout")
        else:
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise _Unsafe("unsupported_object_layout")
            total += meta.st_size
            if total > _MAX_OBJECT_BYTES:
                raise _Unsafe("object_byte_budget_exhausted")
        observed[rel] = _stat_identity(meta)
        if len(observed) > _MAX_OBJECTS + 1024:
            raise _Unsafe("object_entry_budget_exhausted")
        return meta

    def add(oid: str) -> None:
        if not _SHA.fullmatch(oid):
            raise _Unsafe("invalid_object_id")
        ids.add(oid)
        if len(ids) > _MAX_OBJECTS:
            raise _Unsafe("object_count_budget_exhausted")

    def verify_pack(fd: int, name: str) -> None:
        # /proc/self/fd keeps the directory pinned across the trusted Git
        # process and its index-pack child; no pack is copied or unpacked.
        code, raw = _reference_git(
            reference_repo, ["verify-pack", "-v", "--", f"/proc/self/fd/{fd}/{name}"],
            pass_fds=(fd,),
        )
        if code != 0:
            raise _Unsafe("workspace_pack_verification_failed")
        count = 0
        for line in raw.splitlines():
            fields = line.split()
            if fields and re.fullmatch(rb"[0-9a-f]{40}", fields[0]):
                if len(fields) not in (5, 7) or fields[1] not in {b"commit", b"tree", b"blob", b"tag"}:
                    raise _Unsafe("invalid_pack_inventory")
                add(fields[0].decode("ascii"))
                count += 1
        if not count:
            raise _Unsafe("empty_or_unreadable_pack_inventory")

    with _child(git_fd, "objects") as objects_fd:
        remember(git_fd, "objects", "objects", directory=True)
        if _stat_identity(os.fstat(objects_fd)) != observed["objects"]:
            raise _Unsafe("workspace_objects_changed")
        with os.scandir(objects_fd) as roots:
            for entry in roots:
                name = entry.name
                rel = "objects/" + name
                meta = remember(objects_fd, name, rel, directory=True)
                with _child(objects_fd, name) as fd:
                    if _stat_identity(os.fstat(fd)) != _stat_identity(meta):
                        raise _Unsafe("workspace_objects_changed")
                    if name == "info":
                        # Alternates, commit graphs and unknown extensions
                        # require separate preservation analysis.
                        with os.scandir(fd) as children:
                            if next(children, None) is not None:
                                raise _Unsafe("unsupported_object_info")
                    elif name == "pack":
                        packs: set[str] = set()
                        indexes: set[str] = set()
                        with os.scandir(fd) as children:
                            for child in children:
                                if not _PACK_NAME.fullmatch(child.name):
                                    raise _Unsafe("unsupported_pack_entry")
                                remember(fd, child.name, rel + "/" + child.name)
                                stem, extension = child.name.rsplit(".", 1)
                                if extension == "pack":
                                    packs.add(stem)
                                elif extension == "idx":
                                    indexes.add(stem)
                                if len(packs | indexes) > _MAX_PACKS:
                                    raise _Unsafe("pack_count_budget_exhausted")
                        if packs != indexes:
                            raise _Unsafe("incomplete_pack_pair")
                        for stem in sorted(packs):
                            verify_pack(fd, stem + ".idx")
                        with os.scandir(fd) as children:
                            current = set()
                            for child in children:
                                key = rel + "/" + child.name
                                if key not in observed or _stat_identity(
                                    os.stat(child.name, dir_fd=fd, follow_symlinks=False),
                                ) != observed[key]:
                                    raise _Unsafe("workspace_objects_changed")
                                current.add(key)
                            if current != {key for key in observed if key.startswith(rel + "/")}:
                                raise _Unsafe("workspace_objects_changed")
                    elif _LOOSE_DIR.fullmatch(name):
                        with os.scandir(fd) as children:
                            for child in children:
                                if not _LOOSE_NAME.fullmatch(child.name):
                                    raise _Unsafe("unsupported_loose_object_entry")
                                file_rel = rel + "/" + child.name
                                remember(fd, child.name, file_rel)
                                raw = _read(fd, child.name, _Budget(remaining=_MAX_LOOSE_BYTES), max_file=_MAX_LOOSE_BYTES)
                                oid = name + child.name
                                if _loose_object_oid(raw) != oid:
                                    raise _Unsafe("loose_object_hash_mismatch")
                                if _stat_identity(os.stat(child.name, dir_fd=fd, follow_symlinks=False)) != observed[file_rel]:
                                    raise _Unsafe("workspace_objects_changed")
                                add(oid)
                    else:
                        raise _Unsafe("unsupported_object_layout")
                    if _stat_identity(os.fstat(fd)) != _stat_identity(meta):
                        raise _Unsafe("workspace_objects_changed")
        if _stat_identity(os.fstat(objects_fd)) != observed["objects"]:
            raise _Unsafe("workspace_objects_changed")
    return ids, observed


def observe_runtime_workspace_objects(
    project: str, task_id: str, *, expected_head: str,
    reference_repo: Path, remote_head: str,
) -> WorkspaceObjectsEvidence:
    """Compare verified local object IDs to the trusted remote tip closure."""
    validate_task_id(task_id)
    if not _SHA.fullmatch(expected_head) or not _SHA.fullmatch(remote_head):
        raise ValueError("invalid expected workspace or remote head")
    digest = None
    count = 0
    try:
        raw = managed_workspace_path(project, task_id)
        if raw is None:
            return WorkspaceObjectsEvidence(None, "runtime_roots_unconfigured")
        workspace = Path(raw)
        if workspace.name != task_id or workspace.parent.name != project_state_key(project):
            return WorkspaceObjectsEvidence(None, "workspace_identity_mismatch")
        with open_directory(workspace.parent) as parent, _child(parent, task_id) as fd:
            identity = os.fstat(fd)
            if identity.st_dev != os.fstat(parent).st_dev:
                raise _Unsafe("tree_cross_device")
            initial_head = _head(fd, _Budget(remaining=_MAX_METADATA))
            if initial_head[0] != expected_head:
                raise _Unsafe("workspace_head_mismatch")
            with _child(fd, ".git") as git_fd:
                git_identity = os.fstat(git_fd)
                if git_identity.st_dev != identity.st_dev:
                    raise _Unsafe("tree_cross_device")
                ids, metadata = _object_inventory(git_fd, reference_repo)
                count = len(ids)
                digest = hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()
                if expected_head not in ids:
                    raise _Unsafe("workspace_head_object_missing")
                code, output = _reference_git(
                    reference_repo, ["rev-list", "--objects", "--no-object-names", "--missing=error", remote_head],
                )
                if code != 0:
                    raise _Unsafe("reference_object_closure_unavailable")
                closure = set(output.decode("ascii").splitlines())
                if remote_head not in closure or any(not _SHA.fullmatch(oid) for oid in closure):
                    raise _Unsafe("invalid_reference_object_closure")
                # Recheck the whole observed pathname/metadata set, including
                # additions. A second pack verification is intentionally not
                # performed; lifecycle fencing is still required.
                with _child(git_fd, "objects") as object_fd:
                    for rel, expected in metadata.items():
                        parts = rel.split("/")
                        with ExitStack() as stack:
                            current_fd = git_fd
                            for component in parts[:-1]:
                                current_fd = stack.enter_context(_child(current_fd, component))
                            if _stat_identity(os.stat(parts[-1], dir_fd=current_fd, follow_symlinks=False)) != expected:
                                raise _Unsafe("workspace_objects_changed")
                    if _stat_identity(os.fstat(object_fd)) != metadata["objects"]:
                        raise _Unsafe("workspace_objects_changed")
                if _stat_identity(os.stat(".git", dir_fd=fd, follow_symlinks=False)) != _stat_identity(git_identity):
                    raise _Unsafe("workspace_objects_changed")
            if (
                _stat_identity(os.stat(task_id, dir_fd=parent, follow_symlinks=False))
                != _stat_identity(identity) or _head(fd, _Budget(remaining=_MAX_METADATA)) != initial_head
            ):
                raise _Unsafe("workspace_identity_changed")
        reachable = ids.issubset(closure)
        return WorkspaceObjectsEvidence(
            reachable,
            "object_ids_reachable_requires_lifecycle_proof" if reachable else "local_objects_not_in_remote_default",
            digest, count,
        )
    except _Unsafe as exc:
        return WorkspaceObjectsEvidence(None, str(exc), digest, count)
    except _BudgetExhausted:
        return WorkspaceObjectsEvidence(None, "metadata_budget_exhausted", digest, count)
    except (OSError, ValueError, TypeError, RecursionError):
        return WorkspaceObjectsEvidence(None, "workspace_objects_unavailable", digest, count)


def reconcile_runtime_workspace(
    project: str, task_id: str, *, config_dir: Path,
) -> WorkspaceReconciliation:
    """Read-only reconciliation using an existing registered, trusted source.

    No fetch, clone, bundle publication or cleanup is performed. A stale
    source object store yields unavailable evidence, never a negative proof
    of publication. A successful result remains a non-atomic observation:
    index/objects, open references, lifecycle and leases are not yet fenced.
    config_dir is supplied by the control plane, not by a worker.
    """
    from examples.mcp_server.agent_sources import (
        ManagedSourceBundleError,
        cleanup_remote_resolution_scope,
    )
    from examples.mcp_server.candidate_clone import (
        CandidateCloneError,
        RemoteRefStatus,
        _probe_remote_default_head,
        _source_root,
        _workspace_root,
    )

    before = observe_runtime_workspace(project, task_id)
    evidence = WorkspaceReconciliation(
        project, task_id, observation_sha256(before), "workspace_identity_unavailable",
    )
    if before.state_location == "tasks":
        return replace(evidence, reason="current_task_state")
    if before.delivery_reason in {
        "invalid_attempt_binding", "delivery_identity_mismatch", "missing_attempt_binding",
        "unverified_delivery_receipt", "invalid_trusted_task_state",
        "missing_delivery_contract", "invalid_delivery_contract",
    }:
        return replace(evidence, reason=before.delivery_reason)
    if before.attempt_id is not None and before.job_id is None:
        return replace(evidence, reason="unbound_attempt")
    if before.reason in {
        "ambiguous_task_state", "task_identity_mismatch", "invalid_task_source_contract",
        "invalid_task_metadata",
    }:
        return replace(evidence, reason=before.reason)
    if before.head is None or before.inode is None:
        return evidence
    try:
        root = _source_root(config_dir, project, workspace_root=_workspace_root(config_dir))
        runtime_root = Path(os.environ["MCP_AGENT_WORKSPACE_ROOT"]).resolve(strict=True)
        if root == runtime_root or root.is_relative_to(runtime_root):
            return replace(evidence, reason="untrusted_reference_root")
        code, shallow = _reference_git(root, ["rev-parse", "--is-shallow-repository"])
        if code != 0 or shallow.strip() != b"false":
            return replace(evidence, reason="reference_history_incomplete")
        with cleanup_remote_resolution_scope():
            default = _probe_remote_default_head(root)
            if (
                default.status is not RemoteRefStatus.FOUND
                or default.branch is None or default.sha is None
            ):
                return replace(evidence, reason="trusted_remote_unavailable")
            evidence = replace(evidence, remote_branch=default.branch, remote_head=default.sha)
            reachable = _reference_ancestor(root, before.head, default.sha)
            delivered = (
                _reference_ancestor(root, before.delivery_head, default.sha)
                if before.delivery_head is not None else None
            )
            tree = None
            index = None
            refs = None
            objects = None
            if reachable:
                manifest = _reference_manifest(root, before.head)
                tree = compare_runtime_workspace_tree(
                    project, task_id, expected_head=before.head,
                    reference_manifest=manifest,
                )
                index = compare_runtime_workspace_index(
                    project, task_id, expected_head=before.head,
                    reference_manifest=manifest,
                )
                refs = observe_runtime_workspace_refs(
                    project, task_id, expected_head=before.head,
                    reference_repo=root, remote_head=default.sha,
                )
                if tree.matches_reference and index.matches_reference and refs.all_commits_reachable is True:
                    objects = observe_runtime_workspace_objects(
                        project, task_id, expected_head=before.head,
                        reference_repo=root, remote_head=default.sha,
                    )
            # Do not publish even a negative ancestry observation if the
            # remote default or workspace identity changed during the scan.
            if _probe_remote_default_head(root) != default:
                return replace(evidence, reason="trusted_remote_changed")
            if (
                _source_root(config_dir, project, workspace_root=_workspace_root(config_dir)) != root
                or observation_sha256(observe_runtime_workspace(project, task_id)) != evidence.observation_sha256
            ):
                return replace(evidence, reason="workspace_or_reference_changed")
            reason = (
                "workspace_head_not_in_remote_default"
                if not reachable else
                "delivery_head_not_in_remote_default"
                if delivered is False else
                tree.reason if tree is not None and not tree.matches_reference else
                index.reason if index is not None and not index.matches_reference else
                refs.reason if refs is not None and refs.all_commits_reachable is not True else
                objects.reason if objects is not None and objects.all_objects_reachable is not True else
                "remote_tree_index_refs_objects_observed_requires_lifecycle_proof"
            )
            return replace(
                evidence, reason=reason, workspace_head_reachable=reachable,
                delivery_head_reachable=delivered, tree=tree, index=index, refs=refs, objects=objects,
            )
    except _Unsafe as exc:
        return replace(evidence, reason=str(exc))
    except (CandidateCloneError, ManagedSourceBundleError, OSError, ValueError, TypeError, KeyError):
        return replace(evidence, reason="trusted_reference_unavailable")


def inventory_runtime_workspaces(
    project: str, *, max_entries: int = _MAX_ENTRIES,
) -> WorkspaceInventory:
    """Observe one exact project's workspace/attempt/delivery identity.

    No remote reachability, current fleet/job lease, dirty tree, or ignored-file
    proof is implied. A verifier lock probe is only a momentary observation.
    Even a matching receipt is NOT proof of publication.
    The returned observations are not an atomic snapshot or cleanup plan.
    """
    if type(max_entries) is not int or not 1 <= max_entries <= _MAX_ENTRIES:
        raise ValueError("invalid workspace inventory budget")
    raw = managed_workspace_path(project, "inventory-placeholder")
    tasks = Path(task_tasks_dir(project))
    archive = Path(task_archive_dir(project))
    delivery = os.environ.get("MCP_TASK_CANDIDATE_ROOT", "").strip()
    if raw is None or not tasks.is_absolute() or not archive.is_absolute() or not delivery:
        return WorkspaceInventory(project, False, "runtime_roots_unconfigured", ())
    root = Path(raw).parent
    if root.name != project_state_key(project):
        return WorkspaceInventory(project, False, "workspace_identity_mismatch", ())
    rows: list[WorkspaceObservation] = []
    budget = _Budget(remaining=_MAX_METADATA)
    try:
        with (
            open_directory(root) as wfd,
            _optional_directory(tasks) as active_fd,
            _optional_directory(archive) as archive_fd,
            open_directory(Path(delivery)) as delivery_fd,
            os.scandir(wfd) as entries,
        ):
            names: list[str] = []
            for entry in entries:
                if len(names) >= max_entries:
                    return WorkspaceInventory(project, False, "entry_budget_exhausted", ())
                names.append(entry.name)
            for name in sorted(names):
                rows.append(_observe(
                    wfd, name, project, root / name,
                    active_fd, archive_fd, delivery_fd, budget,
                ))
    except _BudgetExhausted:
        return WorkspaceInventory(project, False, "metadata_budget_exhausted", ())
    except (OSError, ValueError, TypeError):
        return WorkspaceInventory(project, False, "runtime_inventory_unavailable", ())
    return WorkspaceInventory(project, True, None, tuple(rows))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--max-entries", type=int)
    parser.add_argument("--task-id", help="Reconcile exactly one managed task, read-only")
    parser.add_argument("--config-dir", type=Path, help="Trusted control-plane registry directory")
    args = parser.parse_args()
    if args.task_id is not None:
        if args.config_dir is None or not args.config_dir.is_absolute():
            parser.error("--task-id requires an absolute --config-dir")
        if args.max_entries is not None:
            parser.error("--max-entries is only supported for inventory")
        result = reconcile_runtime_workspace(args.project, args.task_id, config_dir=args.config_dir)
        print(json.dumps(asdict(result), sort_keys=True))
        # Exit 0 denotes a completed evidence check, NOT deletion permission.
        return 0 if result.reason == "remote_tree_index_refs_objects_observed_requires_lifecycle_proof" else 2
    if args.config_dir is not None:
        parser.error("--config-dir is only supported with --task-id")
    inventory = inventory_runtime_workspaces(
        args.project, max_entries=args.max_entries if args.max_entries is not None else _MAX_ENTRIES,
    )
    print(json.dumps(asdict(inventory), sort_keys=True))
    return 0 if inventory.scan_complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
