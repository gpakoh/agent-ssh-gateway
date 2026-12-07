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


def _read(fd: int, name: str, budget: _Budget) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        before = os.fstat(stream.fileno())
        limit = min(_MAX_FILE, budget.remaining)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _Unsafe("unsafe_metadata")
        if before.st_size > _MAX_FILE:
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
            contract = _json(tfd, CONTRACT_FILENAME, budget)
            binding = _json(tfd, ATTEMPT_BINDING_FILENAME, budget)
            if any(
                type(record.get("version")) is not int
                or record["version"] != 1
                or record.get("project") != project
                or record.get("task_id") != task_id
                for record in (contract, binding)
            ) or not base or contract.get("base_ref") != base:
                return None, None, None, None, "delivery_identity_mismatch"
            attempt = binding.get("attempt_id")
            fingerprint = binding.get("fingerprint")
            job = binding.get("job_id")
            if (
                not isinstance(attempt, str) or not _ATTEMPT.fullmatch(attempt)
                or not isinstance(fingerprint, str) or not fingerprint
            ):
                return None, None, None, None, "invalid_attempt_binding"
            if not isinstance(job, str) or not job:
                return attempt, None, None, None, "unbound_attempt"
            attempt_dir = "attempt-" + hashlib.sha256(attempt.encode()).hexdigest()[:24]
            try:
                with _child(tfd, attempt_dir) as afd:
                    receipt = _json(afd, RECEIPT_FILENAME, budget)
            except FileNotFoundError:
                return attempt, job, None, None, "missing_delivery_receipt"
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
            return attempt, job, head, digest, "delivery_observed_requires_remote_and_lease_proof"
    except FileNotFoundError:
        return None, None, None, None, "missing_trusted_task_state"


def _observe(
    root: int, task_id: str, project: str, workspace: Path,
    active: int | None, archive: int | None, delivery: int, budget: _Budget,
) -> WorkspaceObservation:
    try:
        validate_task_id(task_id)
        with _child(root, task_id) as fd:
            identity = os.fstat(fd)
            head, branch = _head(fd, budget)
            current = _task_metadata(active, task_id, budget)
            archived = _task_metadata(archive, task_id, budget)
            verifier_key = Path(verifier_project_root(str(workspace))).name
            observation = WorkspaceObservation(
                task_id=task_id, device=identity.st_dev, inode=identity.st_ino,
                head=head, branch=branch,
                verifier_key=verifier_key, verifier_lock=_verifier_lock_state(verifier_key),
            )
            if current is not None and archived is not None:
                return replace(observation, reason="ambiguous_task_state")
            meta = current if current is not None else archived
            if meta is None:
                return replace(observation, reason="missing_task_state")
            location = "tasks" if current is not None else "archive"
            if meta.get("task_id") != task_id:
                return replace(observation, reason="task_identity_mismatch")
            contract = resolve_task_source_contract(meta)
            base = contract["base_ref"]
            source = contract["source_ref"]
            attempt, job, delivered, receipt_digest, reason = _delivery(
                delivery, project, task_id, base, budget,
            )
            if current is not None:
                reason = "current_task_state"
            elif branch is not None or head is None:
                reason = "symbolic_head_requires_review"
            elif head != source:
                reason = "workspace_head_differs_from_source"
            return replace(
                observation, state_location=location, base_ref=base, source_ref=source,
                attempt_id=attempt, job_id=job, delivery_head=delivered,
                delivery_receipt_sha256=receipt_digest, reason=reason,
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
    parser.add_argument("--max-entries", type=int, default=_MAX_ENTRIES)
    args = parser.parse_args()
    result = inventory_runtime_workspaces(args.project, max_entries=args.max_entries)
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.scan_complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
