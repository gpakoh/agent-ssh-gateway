"""Prepare durable writeable candidate clones for supervised work."""

from __future__ import annotations

import contextlib
import copy
import enum
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from app.workspace.registry import (
    WorkspacePolicyError,
    get_registry,
    load_registry_roots,
    reset_registry,
    resolve_runtime_registry_path,
)
from examples.mcp_server.agent_paths import task_tasks_dir
from examples.mcp_server.agent_source_lifecycle import open_directory
from examples.mcp_server.agent_sources import (
    ManagedSourceBundleError,
    ManagedSourcePublicationStageError,
    _resolve_trusted_remote,
    _source_is_shallow,
    ensure_managed_source_bundle,
    managed_source_admission,
    materialize_trusted_remote_bundle,
)
from examples.mcp_server.git_trust import with_scoped_safe_directories
from examples.mcp_server.managed_git import _minimal_git_env
from examples.mcp_server.project_registry_control import (
    ProjectRegistrationError,
    ProjectUnregistrationResult,
    project_registry_mutation_lock,
    register_project,
    unregister_project_exact,
)
from examples.mcp_server.registered_source_clone import (
    RegisteredSourceCloneError,
    clone_registered_commit_via_bundle,
)
from examples.mcp_server.source_publication_policy import (
    SourceFailureCause,
    classify_source_failure_message,
)
from examples.mcp_server.verifier_storage import terminal_verifier_lease

logger = logging.getLogger(__name__)

_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,160}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,200}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PROTECTED_BRANCHES = frozenset({"master", "main"})
_METADATA_FILENAME = "mcp-candidate-clone.json"
_CANDIDATE_CLONES_DIRNAME = ".mcp-candidate-clones"
_LINEAGE_LOCKS_DIRNAME = ".locks"
_LINEAGE_LOCK_TIMEOUT_S = 30.0
_LINEAGE_LOCK_POLL_S = 0.05
_CANDIDATE_DEPENDENCY_SCAN_WORKERS = 8
_CLEANUP_TOMBSTONE_MAX_BYTES = 64 * 1024
_DEFAULT_GIT_NAME = "MCP Control Plane"
_DEFAULT_GIT_EMAIL = "control-plane@gateway.invalid"
_GIT_DIAGNOSTIC_LIMIT = 1200
_ABSOLUTE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:-])/(?:[^\s:'\"]+/)*[^\s:'\"]*")

# Preparation progress phases, emitted in order via the optional
# ``on_phase`` callback. ``registering`` is the point of no return: a
# cancellation observed only after this phase keeps the registered
# candidate; one observed before it must leave no registry entry.
_PREPARATION_PHASES = ("resolving", "fetching", "cloning", "checking-out", "registering")


class CandidateCloneError(RuntimeError):
    """Sanitized candidate-clone setup failure safe for MCP output."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details


@dataclass(frozen=True)
class CandidateCloneReceipt:
    project_id: str
    source_project: str
    branch: str
    base_ref: str
    base_sha: str
    head: str
    root: str
    recovered: bool
    registered: bool
    clean: bool
    git_identity: dict[str, str]
    recovery_policy: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "source_project": self.source_project,
            "branch": self.branch,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "head": self.head,
            "root": self.root,
            "recovered": self.recovered,
            "registered": self.registered,
            "clean": self.clean,
            "git_identity": self.git_identity,
            "recovery_policy": self.recovery_policy,
        }


@dataclass(frozen=True)
class CandidateCleanupReceipt:
    project_id: str
    source_project: str
    branch: str
    head: str
    preserved_ref: str | None
    registry_removed: bool
    directory_removed: bool
    already_cleaned: bool
    tombstone_id: str
    verifier_cache_cleanup: dict[str, int | str] | None = None
    verifier_cache_receipt_persisted: bool | None = None
    equivalent_merge: dict[str, str] | None = None
    tree_equivalent: dict[str, str] | None = None
    retired_preservation: dict[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "project_id": self.project_id,
            "source_project": self.source_project,
            "branch": self.branch,
            "head": self.head,
            "preserved_ref": self.preserved_ref,
            "registry_removed": self.registry_removed,
            "directory_removed": self.directory_removed,
            "already_cleaned": self.already_cleaned,
            "tombstone_id": self.tombstone_id,
        }
        if self.equivalent_merge is not None:
            result["equivalent_merge"] = self.equivalent_merge
        if self.tree_equivalent is not None:
            result["tree_equivalent"] = self.tree_equivalent
        if self.retired_preservation is not None:
            result["retired_preservation"] = self.retired_preservation
        if self.verifier_cache_cleanup is not None:
            result["verifier_cache_cleanup"] = self.verifier_cache_cleanup
        if self.verifier_cache_receipt_persisted is not None:
            result["verifier_cache_receipt_persisted"] = self.verifier_cache_receipt_persisted
        return result


def _fail(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> CandidateCloneError:
    return CandidateCloneError(code, message, retryable=retryable, details=details)


_SOURCE_PUBLICATION_PHASES = frozenset({
    "input_validation", "source_root", "remote_resolution", "scratch_init",
    "remote_fetch", "commit_verification", "ref_update", "bundle_creation",
    "bundle_verification", "artifact_install", "digest_binding",
})
_SOURCE_PUBLICATION_CAUSES = {
    "timeout": SourceFailureCause.TIMEOUT,
    "storage_full": SourceFailureCause.UNAVAILABLE,
    "commit_unavailable": SourceFailureCause.MISSING_REF,
    "authentication_failed": SourceFailureCause.AUTH,
    "permission_denied": SourceFailureCause.PERMISSION,
    "failed": SourceFailureCause.UNKNOWN,
}


def _source_failure_details(exc: ManagedSourceBundleError) -> dict[str, Any]:
    """Keep validated publication evidence; never expose exception text or causes."""
    if not isinstance(exc, ManagedSourcePublicationStageError):
        return {"source_cause": classify_source_failure_message(str(exc)).value}
    phase, reason, elapsed_ms = exc.phase, exc.reason, exc.elapsed_ms
    if (
        type(phase) is not str or phase not in _SOURCE_PUBLICATION_PHASES
        or type(reason) is not str or reason not in _SOURCE_PUBLICATION_CAUSES
        or type(elapsed_ms) is not int or not 0 <= elapsed_ms <= 600_000
    ):
        return {"source_cause": SourceFailureCause.UNKNOWN.value}
    return {
        "source_cause": _SOURCE_PUBLICATION_CAUSES[reason].value,
        "source_phase": phase,
        "source_reason": reason,
        "source_elapsed_ms": elapsed_ms,
    }


def _validate_branch(branch: str) -> str:
    if not isinstance(branch, str):
        raise _fail("INVALID_INPUT", "branch must be a string")
    branch = branch.strip()
    invalid = (
        not branch
        or branch in _PROTECTED_BRANCHES
        or not _BRANCH_RE.fullmatch(branch)
        or branch.startswith("-")
        or branch.endswith("/")
        or branch.endswith(".lock")
        or ".." in branch
        or "//" in branch
        or ":" in branch
        or "\\" in branch
        or "@{" in branch
    )
    if invalid:
        raise _fail("INVALID_INPUT", "branch is not a safe non-protected feature branch")
    return branch


def _validate_ref(ref: str | None) -> str | None:
    if ref is None:
        return None
    if not isinstance(ref, str):
        raise _fail("INVALID_INPUT", "base_ref must be a string")
    ref = ref.strip()
    invalid = (
        not ref
        or not _REF_RE.fullmatch(ref)
        or ref.startswith("-")
        or ref.endswith("/")
        or ref.endswith(".lock")
        or ".." in ref
        or "//" in ref
        or ":" in ref
        or "\\" in ref
        or "@{" in ref
    )
    if invalid:
        raise _fail("INVALID_INPUT", "base_ref is not a safe git ref")
    return ref


def _slug(value: str, *, limit: int) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-._").lower()
    return (slug or "x")[:limit].strip("-._") or "x"


def _git_diagnostic_tail(text: str | None, cwd: Path) -> str:
    """Return a bounded, host-path-redacted Git diagnostic snippet."""
    if not text:
        return ""
    cleaned = text
    for path in {str(cwd), str(cwd.parent)}:
        if path and path != "/":
            cleaned = cleaned.replace(f"{path}/", "./").replace(path, ".")
    cleaned = _ABSOLUTE_PATH_RE.sub("<path>", cleaned).strip()
    if len(cleaned) <= _GIT_DIAGNOSTIC_LIMIT:
        return cleaned
    return cleaned[-_GIT_DIAGNOSTIC_LIMIT:]


def _git_command(
    cwd: Path,
    args: list[str],
    *,
    extra_safe_directories: tuple[Path, ...] = (),
) -> list[str]:
    """Build a Git command with scoped per-command safe.directory exceptions.

    Candidate clone only calls this helper with registry-derived source roots,
    their Git directories, or candidate clone roots. Exceptions are deliberately
    per-command and never widened to '*', so operators do not need mutable
    global Git config.
    """
    safe_directories: list[str] = []
    for path in (cwd, *extra_safe_directories):
        safe_directory = str(path.resolve())
        if safe_directory == "*":
            raise _fail("POLICY_DENIED", "refusing wildcard git safe.directory")
        if safe_directory not in safe_directories:
            safe_directories.append(safe_directory)
    command = ["git"]
    for safe_directory in safe_directories:
        command.extend(["-c", f"safe.directory={safe_directory}"])
    command.extend(args)
    return command


def _git_ownership_error_code(operation: str) -> str:
    """Return the typed diagnostic for Git dubious-ownership failures."""
    source_operations = {
        "resolve base ref",
        "clone source repository",
    }
    if operation in source_operations:
        return "SOURCE_REPO_OWNERSHIP_BLOCKED"
    return "GIT_SAFE_DIRECTORY_REQUIRED"


def _git_failure(
    *,
    cwd: Path,
    operation: str,
    exit_code: int,
    stdout: str | None,
    stderr: str | None,
) -> CandidateCloneError:
    stdout_tail = _git_diagnostic_tail(stdout, cwd)
    stderr_tail = _git_diagnostic_tail(stderr, cwd)
    details = {
        "operation": operation,
        "exit_code": exit_code,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }
    if "detected dubious ownership" in stderr_tail.lower():
        code = _git_ownership_error_code(operation)
        message = (
            "source repository ownership is not trusted by Git"
            if code == "SOURCE_REPO_OWNERSHIP_BLOCKED"
            else "git safe.directory trust is required for this workspace"
        )
        return _fail(code, message, retryable=False, details=details)
    return _fail(
        "TOOL_EXECUTION_FAILED",
        f"git {operation} failed",
        retryable=False,
        details=details,
    )


def _source_ownership_error(
    *,
    operation: str,
    exc: BaseException,
    source_root: Path,
) -> CandidateCloneError | None:
    diagnostic = _git_diagnostic_tail(str(exc), source_root)
    if "detected dubious ownership" not in diagnostic.lower():
        return None
    return _fail(
        "SOURCE_REPO_OWNERSHIP_BLOCKED",
        "source repository ownership is not trusted by Git",
        retryable=False,
        details={"operation": operation, "stderr_tail": diagnostic},
    )


def _run_git(
    cwd: Path,
    args: list[str],
    *,
    timeout: int = 60,
    operation: str = "git command",
    extra_safe_directories: tuple[Path, ...] = (),
) -> str:
    try:
        git_env = with_scoped_safe_directories(
            (cwd, *extra_safe_directories),
        )
        result = subprocess.run(
            _git_command(cwd, args, extra_safe_directories=extra_safe_directories),
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
            env=git_env,
        )
    except ValueError as exc:
        raise _fail(
            "POLICY_DENIED",
            "scoped Git safe.directory configuration is invalid",
            retryable=False,
            details={"operation": operation},
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise _fail(
            "TOOL_EXECUTION_FAILED",
            f"git {operation} did not complete",
            retryable=True,
            details={"operation": operation, "timeout_s": timeout},
        ) from exc
    except OSError as exc:
        raise _fail(
            "TOOL_EXECUTION_FAILED",
            f"git {operation} could not start",
            retryable=True,
            details={"operation": operation, "error": type(exc).__name__},
        ) from exc
    if result.returncode != 0:
        raise _git_failure(
            cwd=cwd,
            operation=operation,
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return result.stdout.strip()


def _local_commit_or_none(source_root: Path, ref: str) -> str | None:
    try:
        resolved = _run_git(
            source_root,
            ["rev-parse", "--verify", f"{ref}^{{commit}}"],
            operation="resolve base ref",
        ).lower()
    except CandidateCloneError as exc:
        details = exc.details or {}
        if (
            re.fullmatch(r"[0-9a-fA-F]{40}", ref)
            and exc.code == "TOOL_EXECUTION_FAILED"
            and exc.retryable
            and details.get("operation") == "resolve base ref"
        ):
            return None
        stderr = str(details.get("stderr_tail") or "").lower()
        missing_markers = (
            "needed a single revision",
            "unknown revision",
            "bad revision",
            "bad object",
            "not a valid object name",
            "ambiguous argument",
        )
        if any(marker in stderr for marker in missing_markers):
            return None
        raise
    return resolved if re.fullmatch(r"[0-9a-f]{40}", resolved) else None


class RemoteRefStatus(enum.StrEnum):
    """Strict trusted-remote ref probe outcome."""

    FOUND = "found"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RemoteRefProbe:
    status: RemoteRefStatus
    sha: str | None = None


@dataclass(frozen=True)
class RemoteDefaultHeadProbe:
    status: RemoteRefStatus
    branch: str | None = None
    sha: str | None = None


def _probe_remote_default_head(source_root: Path) -> RemoteDefaultHeadProbe:
    """Resolve the trusted remote's symbolic default branch and exact HEAD."""
    try:
        username, clone_url, token = _resolve_trusted_remote(source_root)
    except ManagedSourceBundleError:
        return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)
    env = _minimal_git_env(username, token)
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--symref", "--exit-code", clone_url, "HEAD"],
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)
    if result.returncode == 2:
        return RemoteDefaultHeadProbe(RemoteRefStatus.ABSENT)
    if result.returncode != 0:
        return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)

    branches: set[str] = set()
    heads: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=2)
        if len(parts) == 3 and parts[0] == "ref:" and parts[2] == "HEAD":
            refname = parts[1]
            prefix = "refs/heads/"
            if not refname.startswith(prefix):
                return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)
            branch = refname[len(prefix) :]
            try:
                validated = _validate_ref(branch)
            except CandidateCloneError:
                return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)
            if validated is not None:
                branches.add(validated)
            continue
        if len(parts) == 2 and parts[1] == "HEAD":
            sha = parts[0].lower()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                heads.add(sha)

    if len(branches) != 1 or len(heads) != 1:
        return RemoteDefaultHeadProbe(RemoteRefStatus.UNKNOWN)
    return RemoteDefaultHeadProbe(
        RemoteRefStatus.FOUND,
        branch=next(iter(branches)),
        sha=next(iter(heads)),
    )


def _remote_tracking_target(ref: str) -> str | None:
    """Resolve the supported origin aliases against the trusted repository.

    ``refs/heads/origin/main`` remains an explicit remote branch name; an
    origin tracking alias must never silently select stale local objects.
    """
    for prefix in ("refs/remotes/origin/", "origin/"):
        if ref.startswith(prefix):
            branch = ref[len(prefix) :]
            if branch and branch != "HEAD":
                return f"refs/heads/{branch}"
    return None


def _probe_remote_ref(source_root: Path, ref: str) -> RemoteRefProbe:
    """Resolve one ref through the trusted remote with strict outcomes.

    FOUND means the ref definitively exists and resolved to a SHA, ABSENT
    means the remote definitively reported no matching ref, and UNKNOWN
    means the remote state could not be proven (networking, authentication,
    or protocol errors). Cleanup only proceeds on an ABSENT delivery branch
    and fails closed retryably on UNKNOWN.
    """
    try:
        username, clone_url, token = _resolve_trusted_remote(source_root)
    except ManagedSourceBundleError:
        return RemoteRefProbe(RemoteRefStatus.UNKNOWN)
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return RemoteRefProbe(RemoteRefStatus.FOUND, ref.lower())
    if ref.startswith("refs/"):
        patterns = [ref]
        if ref.startswith("refs/tags/"):
            patterns.append(ref + "^{}")
    else:
        patterns = [
            f"refs/heads/{ref}",
            f"refs/tags/{ref}",
            f"refs/tags/{ref}^{{}}",
        ]
    env = _minimal_git_env(username, token)
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", clone_url, *patterns],
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return RemoteRefProbe(RemoteRefStatus.UNKNOWN)
    if result.returncode == 2:
        return RemoteRefProbe(RemoteRefStatus.ABSENT)
    if result.returncode != 0:
        return RemoteRefProbe(RemoteRefStatus.UNKNOWN)
    candidates: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) != 2:
            continue
        sha, refname = parts
        sha = sha.lower()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            candidates.append((refname, sha))
    peeled = [sha for refname, sha in candidates if refname.endswith("^{}")]
    if peeled:
        return RemoteRefProbe(RemoteRefStatus.FOUND, peeled[0])
    exact_heads = [sha for refname, sha in candidates if refname == f"refs/heads/{ref}"]
    if exact_heads:
        return RemoteRefProbe(RemoteRefStatus.FOUND, exact_heads[0])
    if candidates:
        return RemoteRefProbe(RemoteRefStatus.FOUND, candidates[0][1])
    return RemoteRefProbe(RemoteRefStatus.UNKNOWN)


def _source_has_configured_remote(source_root: Path) -> bool:
    """Return whether the registered source advertises any Git remote.

    A configured remote means an explicit symbolic ``base_ref`` is expected to
    be reconciled against remote state. If the trusted-remote probe is UNKNOWN,
    silently falling back to a local branch can materialize a stale candidate.
    Local-only repositories remain supported for development/test workflows.
    """
    remotes = _run_git(
        source_root,
        ["remote"],
        operation="list source remotes",
    )
    return any(line.strip() for line in remotes.splitlines())


def _status_state(repo: Path) -> tuple[bool, str, int]:
    try:
        result = subprocess.run(
            _git_command(repo, ["status", "--porcelain=v1"]),
            cwd=str(repo),
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "could not inspect candidate clone status", retryable=True) from exc
    if result.returncode != 0:
        raise _fail("TOOL_EXECUTION_FAILED", "could not inspect candidate clone status")
    stdout = result.stdout
    return bool(stdout.strip()), hashlib.sha256(stdout.encode()).hexdigest(), len([line for line in stdout.splitlines() if line.strip()])


def _require_tracked_files_match_head(candidate_root: Path) -> None:
    """Prove tracked worktree blobs against HEAD without trusting Git index stat hints.

    Git's assume-unchanged/skip-worktree index flags can hide modified bytes
    from porcelain status. Cleanup must not discard those bytes just because
    status is empty. This is a bounded, read-only content proof; gitlinks are
    still governed by the existing Git status and active-reference guards.
    """
    tree = _run_git(
        candidate_root,
        ["ls-tree", "-r", "-z", "--full-tree", "HEAD"],
        operation="read tracked head tree",
    )
    entries = [entry for entry in tree.split("\0") if entry]
    if len(tree) > 4_000_000 or len(entries) > 20_000:
        raise _fail(
            "CHECK_FAILED", "tracked candidate content proof exceeds safe bounds",
            retryable=True, details={"reason": "tracked_proof_limit"},
        )
    root = candidate_root.resolve(strict=True)
    bytes_seen = 0
    for entry in entries:
        if "\t" not in entry:
            raise _fail("CHECK_FAILED", "tracked candidate tree is malformed")
        identity, name = entry.split("\t", 1)
        parts = identity.split(" ")
        if len(parts) != 3:
            raise _fail("CHECK_FAILED", "tracked candidate tree is malformed")
        mode, kind, expected_oid = parts
        if kind == "commit" and mode == "160000":
            continue  # gitlink content is not a tracked blob in this tree
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise _fail("CHECK_FAILED", "tracked candidate tree entry is unsupported")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected_oid):
            raise _fail("CHECK_FAILED", "tracked candidate blob identity is invalid")
        relative = Path(name)
        if relative.is_absolute() or not name or ".." in relative.parts:
            raise _fail("WORKSPACE_CONTENDED", "candidate tracked path is unsafe")
        target = candidate_root / relative
        try:
            target.parent.resolve(strict=True).relative_to(root)
            info = target.lstat()
            if mode == "120000":
                if not stat.S_ISLNK(info.st_mode):
                    raise _fail("WORKSPACE_CONTENDED", "candidate tracked file type drifted", details={"reason": "tracked_blob_mismatch"})
                data = os.fsencode(os.readlink(target))
                raw_size = len(data)
                blob = hashlib.sha1() if len(expected_oid) == 40 else hashlib.sha256()
                blob.update(f"blob {raw_size}\0".encode("ascii"))
                blob.update(data)
            else:
                if not stat.S_ISREG(info.st_mode) or bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"):
                    raise _fail("WORKSPACE_CONTENDED", "candidate tracked file type or mode drifted", details={"reason": "tracked_blob_mismatch"})
                raw_size = info.st_size
                blob = hashlib.sha1() if len(expected_oid) == 40 else hashlib.sha256()
                blob.update(f"blob {raw_size}\0".encode("ascii"))
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(target, flags), "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise _fail("WORKSPACE_CONTENDED", "candidate tracked file changed during verification", retryable=True)
                    while chunk := stream.read(1024 * 1024):
                        blob.update(chunk)
                    finished = os.fstat(stream.fileno())
                if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (finished.st_size, finished.st_mtime_ns, finished.st_ctime_ns):
                    raise _fail("WORKSPACE_CONTENDED", "candidate tracked file changed during verification", retryable=True)
            bytes_seen += raw_size
            if bytes_seen > 512 * 1024 * 1024:
                raise _fail("CHECK_FAILED", "tracked candidate content proof exceeds safe bounds", retryable=True, details={"reason": "tracked_proof_limit"})
        except (OSError, ValueError) as exc:
            raise _fail("WORKSPACE_CONTENDED", "candidate tracked file could not be safely read", retryable=True, details={"reason": "tracked_proof_unavailable"}) from exc
        if blob.hexdigest() != expected_oid:
            raise _fail("WORKSPACE_CONTENDED", "candidate tracked content differs from HEAD", details={"reason": "tracked_blob_mismatch"})


def _workspace_root(config_dir: Path) -> Path:
    registry_path = config_dir / "projects.yaml"
    try:
        registry_roots = load_registry_roots(registry_path)
    except (OSError, UnicodeError, yaml.YAMLError, WorkspacePolicyError) as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "workspace registry cannot be read") from exc
    root = registry_roots["default"]
    try:
        resolved = root.resolve(strict=True)
    except OSError as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "workspace registry root is unavailable") from exc
    if not resolved.is_dir():
        raise _fail("TOOL_EXECUTION_FAILED", "workspace registry root is unavailable")
    return resolved


def _registry_root_allowlist(config_dir: Path) -> tuple[Path, ...]:
    registry_path = config_dir / "projects.yaml"
    try:
        return tuple(load_registry_roots(registry_path).values())
    except (OSError, UnicodeError, yaml.YAMLError, WorkspacePolicyError) as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "workspace registry cannot be read") from exc


def _is_under_any_root(path: Path, roots: tuple[Path, ...]) -> bool:
    resolved = path.resolve()
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def _candidate_clones_root(workspace_root: Path) -> Path:
    return workspace_root / _CANDIDATE_CLONES_DIRNAME


def _source_root(config_dir: Path, project: str, *, workspace_root: Path) -> Path:
    try:
        info = get_registry(config_dir / "projects.yaml").project_info(project)
        raw = info.get("root")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("missing root")
        root = Path(raw).resolve(strict=True)
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise _fail("PROJECT_NOT_FOUND", "source project is not registered or unavailable") from exc

    project_type = info.get("type") if isinstance(info, dict) else None
    clones_root = _candidate_clones_root(workspace_root).resolve(strict=False)
    try:
        under_candidate_root = root.relative_to(clones_root) is not None
    except ValueError:
        under_candidate_root = False
    if project_type == "candidate-clone" or under_candidate_root:
        raise _fail(
            "CANDIDATE_SOURCE_DENIED",
            "candidate clones cannot be used as candidate-clone sources",
            retryable=False,
            details={"source_project": project},
        )
    if not (root / ".git").exists():
        raise _fail("INVALID_INPUT", "source project must be a git worktree")
    return root


def _project_id(project: str, branch: str, base_sha: str) -> str:
    digest = hashlib.sha256(f"{project}\0{branch}\0{base_sha}".encode()).hexdigest()[:12]
    prefix = f"candidate-{_slug(project, limit=32)}-{_slug(branch, limit=48)}"
    value = f"{prefix}-{base_sha[:12]}-{digest}"
    if len(value) <= 128:
        return value
    return f"candidate-{_slug(project, limit=24)}-{base_sha[:12]}-{digest}"


def _metadata_path(candidate_root: Path) -> Path:
    return candidate_root / ".git" / _METADATA_FILENAME


def _write_metadata(path: Path, data: dict[str, Any]) -> None:
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "candidate clone metadata could not be written") from exc


def _read_metadata(candidate_root: Path) -> dict[str, Any]:
    git_dir = candidate_root / ".git"
    metadata_path = _metadata_path(candidate_root)
    try:
        git_stat = git_dir.lstat()
        metadata_stat = metadata_path.lstat()
    except OSError as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid") from exc
    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
        raise _fail("WORKSPACE_CONTENDED", "candidate clone is not a safe git worktree")
    if stat.S_ISLNK(metadata_stat.st_mode) or not stat.S_ISREG(metadata_stat.st_mode):
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unsafe")
    try:
        data = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid") from exc
    if not isinstance(data, dict):
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid")
    return data


_RESUME_CANDIDATE_SCAN_LIMIT = 64
_RESUME_CANDIDATE_DISPLAY_LIMIT = 12
_RESUME_METADATA_MAX_BYTES = 64 * 1024


def _resume_candidate_lineage(
    registry: Any, candidates_root: Path, project_id: str,
) -> dict[str, Any] | None:
    """Read bounded recorded lineage; never treat it as current Git evidence."""
    try:
        if not project_id.startswith("candidate-") or not _PROJECT_ID_RE.fullmatch(project_id):
            return None
        registered = registry.project_info(project_id)
        candidate_root = candidates_root / project_id
        if (
            registered.get("project_id") != project_id
            or registered.get("type") != "candidate-clone"
            or registered.get("root") != str(candidate_root)
        ):
            return None
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with contextlib.ExitStack() as stack:
            fd = os.open(candidates_root, directory_flags)
            stack.callback(os.close, fd)
            candidate_fd = os.open(project_id, directory_flags, dir_fd=fd)
            stack.callback(os.close, candidate_fd)
            git_fd = os.open(".git", directory_flags, dir_fd=candidate_fd)
            stack.callback(os.close, git_fd)
            record_fd = os.open(_METADATA_FILENAME, file_flags, dir_fd=git_fd)
            stack.callback(os.close, record_fd)
            before = os.fstat(record_fd)
            if (
                not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or not 0 < before.st_size <= _RESUME_METADATA_MAX_BYTES
            ):
                return None
            data = bytearray()
            while len(data) <= _RESUME_METADATA_MAX_BYTES:
                part = os.read(record_fd, min(65536, _RESUME_METADATA_MAX_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            after = os.fstat(record_fd)
            if (
                len(data) != before.st_size or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns
            ):
                return None
        record = json.loads(data)
        if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] not in (1, 2):
            return None
        source = record.get("source_project")
        branch = record.get("branch")
        base = record.get("base_sha")
        if (
            not isinstance(source, str) or not source or len(source) > 128
            or not isinstance(branch, str) or _validate_branch(branch) != branch
            or record.get("project_id") != project_id
            or record.get("root") != f"{_CANDIDATE_CLONES_DIRNAME}/{project_id}"
        ):
            return None
        if record["version"] == 1:
            if (not isinstance(base, str) or re.fullmatch(r"[a-f0-9]{40}", base) is None
                    or _project_id(source, branch, base) != project_id):
                return None
        else:
            # Adoption explicitly cannot reconstruct the creation base. Never
            # present the adoption HEAD or the ID suffix as that historical SHA.
            head = record.get("head")
            if (record.get("lineage_reconstructed") is not True
                    or record.get("historical_provenance") != {"kind": "unknown", "base_ref": None, "base_sha": None}
                    or "base_sha" in record or "base_ref" in record
                    or not isinstance(head, str) or re.fullmatch(r"[a-f0-9]{40}", head) is None
                    or record.get("recovery_mode") not in (None, "delivered_managed_bundle")):
                return None
        source_info = registry.project_info(source)
        if (
            source_info.get("project_id") != source
            or source_info.get("type") in {"candidate-clone", "coordination-only"}
            or not isinstance(source_info.get("root"), str)
        ):
            return None
        projection = {
            "project_id": project_id, "source_project": source,
            "recorded_branch": branch, "creation_base_sha": base,
        }
        if record["version"] == 2:
            projection.update(creation_base_sha=None, lineage_reconstructed=True,
                              adoption_head_sha=record["head"], historical_provenance="unknown")
        return projection
    except (CandidateCloneError, OSError, ValueError, TypeError, RecursionError, WorkspacePolicyError):
        return None


def candidate_resume_projection(
    *, registry: Any, project: str, config_dir: Path,
) -> dict[str, Any]:
    """Bounded, source-scoped read-only inventory of visible registered candidates."""
    common: dict[str, Any] = {
        "state": "unavailable", "atomic_snapshot": False,
        "authorizes_mutation": False,
        "note": "Recorded lineage only; creation provenance may be unknown. Inspect info(candidate) for current local Git state. "
                "Not a delivery, activity or cleanup lease; unavailable/unregistered roots are not inventoried.",
    }
    metadata = registry.project_info(project)
    candidates_root = _candidate_clones_root(_workspace_root(config_dir))
    if metadata.get("type") == "candidate-clone":
        lineage = _resume_candidate_lineage(registry, candidates_root, project)
        return {**common, "state": "observed" if lineage else "unavailable", "lineage": lineage}

    registered = [
        row for row in registry.list_projects()
        if isinstance(row, dict) and row.get("type") == "candidate-clone"
    ]
    matches: list[dict[str, Any]] = []
    unknown = 0
    for row in registered[:_RESUME_CANDIDATE_SCAN_LIMIT]:
        project_id = row.get("project_id")
        lineage = (
            _resume_candidate_lineage(registry, candidates_root, project_id)
            if isinstance(project_id, str) else None
        )
        if lineage is None:
            unknown += 1
        else:
            # Reconstructed records have no full creation base with which to
            # reproduce the ID. Include their reported identity, but do not
            # claim an exhaustive verified source association from metadata.
            if lineage.get("lineage_reconstructed"):
                unknown += 1
            if lineage["source_project"] == project:
                matches.append(lineage)
    scan_truncated = len(registered) > _RESUME_CANDIDATE_SCAN_LIMIT
    exact = not scan_truncated and unknown == 0
    return {
        **common, "state": "observed" if exact else "partial",
        "coverage": "visible_registered_candidates_only",
        "count": len(matches), "count_exact": exact,
        "registered_candidates": matches[:_RESUME_CANDIDATE_DISPLAY_LIMIT],
        "scan_truncated": scan_truncated,
        "display_truncated": len(matches) > _RESUME_CANDIDATE_DISPLAY_LIMIT,
    }


def _cleanup_tombstone_path(journal_root: Path, project_id: str) -> tuple[Path, str]:
    tombstone_id = hashlib.sha256(f"candidate-cleanup\0{project_id}".encode()).hexdigest()
    return journal_root / "candidate-cleanup" / f"{tombstone_id}.json", tombstone_id


@contextlib.contextmanager
def _cleanup_journal_dir(path: Path, *, create: bool) -> Iterator[int | None]:
    """Open the cleanup journal directory without following symlinks."""
    journal_root = path.parent.parent
    if path.parent.name != "candidate-cleanup":
        raise _fail("POLICY_DENIED", "candidate cleanup tombstone path is outside its journal area")

    nofollow = getattr(os, "O_NOFOLLOW", None)
    odirectory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or odirectory is None:
        raise _fail(
            "POLICY_DENIED",
            "secure candidate cleanup journal access is unavailable",
        )
    flags = os.O_RDONLY | nofollow | odirectory | getattr(os, "O_CLOEXEC", 0)

    if create:
        try:
            journal_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate cleanup journal root could not be prepared",
            ) from exc
    elif not journal_root.exists():
        yield None
        return

    root_fd: int | None = None
    cleanup_fd: int | None = None
    try:
        root_fd = os.open(journal_root, flags)
        if create:
            try:
                os.mkdir("candidate-cleanup", 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        try:
            cleanup_fd = os.open("candidate-cleanup", flags, dir_fd=root_fd)
        except FileNotFoundError:
            if not create:
                yield None
                return
            raise
        metadata = os.fstat(cleanup_fd)
        if not stat.S_ISDIR(metadata.st_mode):
            raise _fail("WORKSPACE_CONTENDED", "candidate cleanup journal directory is invalid")
        yield cleanup_fd
    except CandidateCloneError:
        raise
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate cleanup journal directory is unsafe or unavailable",
        ) from exc
    finally:
        if cleanup_fd is not None:
            os.close(cleanup_fd)
        if root_fd is not None:
            os.close(root_fd)


def _read_cleanup_tombstone(
    path: Path, *, max_bytes: int = _CLEANUP_TOMBSTONE_MAX_BYTES
) -> dict[str, Any] | None:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise _fail("POLICY_DENIED", "secure candidate cleanup tombstone reads are unavailable")
    flags = os.O_RDONLY | nofollow | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)

    with _cleanup_journal_dir(path, create=False) as cleanup_fd:
        if cleanup_fd is None:
            return None
        try:
            fd = os.open(path.name, flags, dir_fd=cleanup_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is unsafe") from exc
        try:
            metadata = os.fstat(fd)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_size > max_bytes
            ):
                raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is invalid")
            remaining = max_bytes + 1
            chunks: list[bytes] = []
            while remaining > 0:
                chunk = os.read(fd, min(64 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > max_bytes:
                raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is invalid")
        finally:
            os.close(fd)

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is invalid") from exc
    if not isinstance(data, dict):
        raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is invalid")
    return data


def _write_cleanup_tombstone(
    path: Path, data: dict[str, Any], *, max_bytes: int = _CLEANUP_TOMBSTONE_MAX_BYTES
) -> None:
    encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise _fail("TOOL_EXECUTION_FAILED", "candidate cleanup tombstone is too large")

    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise _fail("POLICY_DENIED", "secure candidate cleanup tombstone writes are unavailable")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
    )

    with _cleanup_journal_dir(path, create=True) as cleanup_fd:
        assert cleanup_fd is not None
        try:
            existing = os.stat(path.name, dir_fd=cleanup_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is unsafe") from exc
        if existing is not None and (
            not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1
        ):
            raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone is unsafe")

        tmp_name: str | None = None
        tmp_fd: int | None = None
        try:
            for _ in range(16):
                candidate = f".{path.name}.{secrets.token_hex(12)}.tmp"
                try:
                    tmp_fd = os.open(candidate, flags, 0o600, dir_fd=cleanup_fd)
                except FileExistsError:
                    continue
                tmp_name = candidate
                break
            if tmp_fd is None or tmp_name is None:
                raise _fail(
                    "TOOL_EXECUTION_FAILED",
                    "candidate cleanup tombstone temporary file could not be allocated",
                )

            view = memoryview(encoded)
            while view:
                written = os.write(tmp_fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = None
            os.replace(
                tmp_name,
                path.name,
                src_dir_fd=cleanup_fd,
                dst_dir_fd=cleanup_fd,
            )
            tmp_name = None
            os.fsync(cleanup_fd)
        except CandidateCloneError:
            raise
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate cleanup tombstone could not be persisted",
            ) from exc
        finally:
            if tmp_fd is not None:
                os.close(tmp_fd)
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=cleanup_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass


_PLAN_FINGERPRINT_MAX_BYTES = 1024 * 1024


def _candidate_plan_fingerprint(
    bridge: Path, *, bridge_stat: os.stat_result, plan_stat: os.stat_result
) -> dict[str, Any]:
    """Digest a bounded regular plan through nofollow dirfds without exposing text.

    This is diagnostic evidence ONLY: a matching SHA never grants cleanup or
    claims that a task/lease has terminated.
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return {"plan_fingerprint_status": "unavailable"}
    dir_flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    dir_flags |= getattr(os, "O_DIRECTORY", 0)
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    file_flags |= getattr(os, "O_NONBLOCK", 0)
    bridge_fd: int | None = None
    plan_fd: int | None = None
    try:
        bridge_fd = os.open(bridge, dir_flags)
        verified_bridge = os.fstat(bridge_fd)
        if (
            not stat.S_ISDIR(verified_bridge.st_mode)
            or (verified_bridge.st_dev, verified_bridge.st_ino)
            != (bridge_stat.st_dev, bridge_stat.st_ino)
        ):
            return {"plan_fingerprint_status": "unstable"}
        plan_fd = os.open("current-plan.md", file_flags, dir_fd=bridge_fd)
        before = os.fstat(plan_fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (plan_stat.st_dev, plan_stat.st_ino, plan_stat.st_size, plan_stat.st_mtime_ns, plan_stat.st_ctime_ns)
        ):
            return {"plan_fingerprint_status": "unsafe"}
        if before.st_size > _PLAN_FINGERPRINT_MAX_BYTES:
            return {"plan_fingerprint_status": "oversize"}
        digest = hashlib.sha256()
        total = 0
        while total <= _PLAN_FINGERPRINT_MAX_BYTES:
            chunk = os.read(plan_fd, min(64 * 1024, _PLAN_FINGERPRINT_MAX_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
        after = os.fstat(plan_fd)
        if total > _PLAN_FINGERPRINT_MAX_BYTES:
            return {"plan_fingerprint_status": "oversize"}
        if (
            before.st_size != total
            or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            return {"plan_fingerprint_status": "unstable"}
        return {
            "plan_fingerprint_status": "verified",
            "plan_sha256": digest.hexdigest(),
            "plan_size_bytes": total,
        }
    except OSError:
        return {"plan_fingerprint_status": "unavailable"}
    finally:
        if plan_fd is not None:
            os.close(plan_fd)
        if bridge_fd is not None:
            os.close(bridge_fd)


def _candidate_active_evidence_details(candidate_root: Path) -> dict[str, Any] | None:
    """Explain physical evidence blockers without guessing task or lease state.

    Files are never deleted or interpreted as terminal proof. Symlinks and
    unexpected types are blockers; only bounded safe entry IDs are returned.
    """
    bridge = candidate_root / ".ai-bridge"
    try:
        bridge_stat = bridge.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "candidate evidence root cannot be inspected") from exc
    if not stat.S_ISDIR(bridge_stat.st_mode):
        return {"evidence_root_type": "unsafe", "plan_present": False,
                "task_entries": [], "inspection": "physical_only"}

    plan = bridge / "current-plan.md"
    try:
        plan_stat = plan.lstat()
        plan_present = True
        plan_type = "regular" if stat.S_ISREG(plan_stat.st_mode) else "unsafe"
    except FileNotFoundError:
        plan_present = False
        plan_type = "absent"
    except OSError as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "candidate plan evidence cannot be inspected") from exc

    tasks = bridge / "tasks"
    task_entries: list[dict[str, str]] = []
    task_entries_truncated = False
    try:
        task_stat = tasks.lstat()
    except FileNotFoundError:
        task_type = "absent"
    except OSError as exc:
        raise _fail("TOOL_EXECUTION_FAILED", "candidate tasks root cannot be inspected") from exc
    else:
        if not stat.S_ISDIR(task_stat.st_mode):
            task_type = "unsafe"
        else:
            task_type = "directory"
            try:
                with os.scandir(tasks) as entries:
                    for index, entry in enumerate(entries):
                        if index >= 30:
                            task_entries_truncated = True
                            break
                        # Never return path contents or unusual names to callers.
                        name = entry.name
                        safe_name = (
                            name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)
                            else "opaque-" + hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
                        )
                        if entry.is_symlink():
                            entry_type = "symlink"
                        elif entry.is_dir(follow_symlinks=False):
                            entry_type = "directory"
                        elif entry.is_file(follow_symlinks=False):
                            entry_type = "file"
                        else:
                            entry_type = "other"
                        task_entries.append({"id": safe_name, "kind": entry_type})
            except OSError as exc:
                raise _fail("TOOL_EXECUTION_FAILED", "candidate task evidence could not be inspected") from exc

    if not plan_present and task_type in {"absent", "directory"} and not task_entries and not task_entries_truncated:
        return None
    plan_fingerprint: dict[str, Any] = {}
    if plan_present:
        plan_fingerprint = (
            _candidate_plan_fingerprint(bridge, bridge_stat=bridge_stat, plan_stat=plan_stat)
            if plan_type == "regular"
            else {"plan_fingerprint_status": "unsafe"}
        )
    return {
        "evidence_root_type": "directory",
        **plan_fingerprint,
        "plan_present": plan_present,
        "plan_type": plan_type,
        "tasks_type": task_type,
        "task_entries": task_entries,
        "task_entries_truncated": task_entries_truncated,
        "inspection": "physical_only",
        "task_status": "unverified",
        "delivery_status": "unverified",
        "lease_status": "unverified",
    }


def _managed_task_empty_snapshot(tasks: Path) -> tuple[tuple[int, ...], ...]:
    """Observe only this candidate's configured task namespace, not all tasks.

    The configured root must exist and be readable/searchable through a
    no-follow descriptor chain. ENOENT is trusted only for its two direct
    suffix components. Any task entry blocks, even a claimed terminal task:
    its status text alone is not proof of worker termination or archival.
    """
    if not tasks.is_absolute() or tasks.name != "tasks" or ".." in tasks.parts:
        raise ValueError("invalid managed task path")
    root = tasks.parent.parent
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def identity(fd: int, *, content: bool = False) -> tuple[int, ...]:
        item = os.fstat(fd)
        result = (item.st_dev, item.st_ino)
        return (*result, item.st_mtime_ns, item.st_ctime_ns) if content else result

    with open_directory(root) as root_fd, contextlib.ExitStack() as stack:
        # Opening a directory proves readability, but searchability is
        # required as well to interpret an absent child.
        os.stat(".", dir_fd=root_fd, follow_symlinks=False)
        root_id = identity(root_fd)
        fd = root_fd
        observed = [root_id]
        for name in (tasks.parent.name, tasks.name):
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                return (*observed, ())
            stack.callback(os.close, child)
            fd = child
            os.stat(".", dir_fd=fd, follow_symlinks=False)
            observed.append(identity(fd, content=True))
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise _fail(
                    "WORKSPACE_CONTENDED", "candidate has unarchived managed task evidence",
                    details={"reference_check": "managed_task_state", "state": "present"},
                )
        if identity(fd, content=True) != observed[-1]:
            raise ValueError("managed tasks changed during scan")
        return tuple(observed)


def _require_no_managed_task_evidence(project_id: str) -> None:
    """Additional fail-closed observation, not an atomic writer-lifetime fence.

    Legacy unconfigured storage remains covered by the existing local
    .ai-bridge guard. For configured storage, observe the exact namespace
    twice to detect disappearance/replacement or entry churn. Do not follow
    links, read status/log contents, or modify any coordination state.
    """
    try:
        tasks = Path(task_tasks_dir(project_id))
        if tasks == Path(".ai-bridge/tasks"):
            return
        before = _managed_task_empty_snapshot(tasks)
        if before != _managed_task_empty_snapshot(tasks):
            raise ValueError("managed task state changed")
    except (OSError, ValueError) as exc:
        raise _fail(
            "WORKSPACE_CONTENDED", "candidate managed task state cannot be verified",
            details={"reference_check": "managed_task_state", "state": "unverifiable"},
        ) from exc


def _candidate_has_active_evidence(candidate_root: Path) -> bool:
    return _candidate_active_evidence_details(candidate_root) is not None


def _validate_candidate_root(candidate_root: Path, candidates_root: Path) -> tuple[int, int]:
    if candidate_root.is_symlink() or candidates_root.is_symlink():
        raise _fail("POLICY_DENIED", "candidate cleanup refuses symlinked roots")
    try:
        resolved_candidates = candidates_root.resolve(strict=True)
        resolved_candidate = candidate_root.resolve(strict=True)
    except OSError as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone root is unavailable") from exc
    if resolved_candidate.parent != resolved_candidates:
        raise _fail("POLICY_DENIED", "candidate clone root escapes the server-owned candidate area")
    if not resolved_candidate.is_dir():
        raise _fail("WORKSPACE_CONTENDED", "candidate clone root is unavailable")
    stat = resolved_candidate.stat()
    return stat.st_dev, stat.st_ino


def _reject_symlinked_git_dir(candidate_root: Path) -> None:
    git_dir = candidate_root / ".git"
    try:
        git_stat = git_dir.lstat()
    except OSError as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone is not a git worktree") from exc
    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
        raise _fail("WORKSPACE_CONTENDED", "candidate clone is not a git worktree")


def _verify_unmodified_partial_tree(candidate_root: Path, head_sha: str, source_project: str) -> None:
    """Prove a registry-removed worktree is only a subset of its unchanged base.

    This is not a general dirty-worktree cleanup. Missing tracked paths may be
    the result of an interrupted rmtree, but no staged or surviving changed
    bytes, untracked entries (including ignored files), or Git links qualify.
    The caller must already have the exact original cleanup journal and root
    inode, and still enforce the ordinary abandonment and reference guards.
    """
    from examples.mcp_server.candidate_orphan_finalize import _verify_subset

    # _run_git strips surrounding whitespace, so use NUL-delimited
    # name-status records rather than porcelain's leading space.
    changes = _run_git(
        candidate_root,
        ["diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "HEAD", "--"],
        operation="inspect partial cleanup deletions",
    ).split("\0")
    if (
        len(changes) < 3 or changes[-1] != "" or len(changes) % 2 != 1
        or any(
            code != "D" or not name
            for code, name in zip(changes[0:-1:2], changes[1:-1:2], strict=True)
        )
    ):
        raise _fail("WORKSPACE_CONTENDED", "partial candidate cleanup is not deletion-only")

    tree = _run_git(
        candidate_root,
        ["ls-tree", "-r", "-z", "--full-tree", head_sha],
        operation="inspect partial cleanup base tree",
    )
    index = _run_git(
        candidate_root, ["ls-files", "--stage", "-z"],
        operation="inspect partial cleanup index",
    )
    if len(tree) > 4_000_000 or len(index) > 4_000_000:
        raise _fail("CHECK_FAILED", "partial candidate index proof exceeds safe bounds")
    expected = []
    for entry in tree.split("\0"):
        if not entry:
            continue
        identity, name = entry.split("\t", 1)
        mode, kind, oid = identity.split(" ")
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise _fail("WORKSPACE_CONTENDED", "partial candidate cleanup contains unsupported Git entries")
        expected.append(f"{mode} {oid} 0\t{name}")
    if len(expected) > 20_000 or sorted(expected) != sorted(item for item in index.split("\0") if item):
        raise _fail("WORKSPACE_CONTENDED", "partial candidate index differs from the unchanged base")

    # Reuse the delivered-subset walker, which checks surviving bytes and
    # rejects extra paths, including ignored files and special entries.
    _verify_subset(
        candidate_root, candidate_root, head_sha,
        allow_empty_site_audit_staging=(source_project == "site-audit-platform"),
        allow_retained_git_metadata=True,
    )


def _verify_candidate_clean(
    candidate_root: Path,
    *,
    project_id: str,
    source_project: str,
    branch: str,
    head_sha: str,
    expected_registry_root: str,
    allow_partial_unmodified_cleanup: bool = False,
) -> None:
    _reject_symlinked_git_dir(candidate_root)
    metadata = _read_metadata(candidate_root)
    for key, value in {
        "project_id": project_id,
        "source_project": source_project,
        "branch": branch,
        "root": expected_registry_root,
    }.items():
        if metadata.get(key) != value:
            raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata identity mismatch")
    # Modern prepared lineage binds its creation base to the candidate ID.
    # Adopted v2 lineage deliberately does not claim a recoverable base.
    if metadata.get("version") == 1:
        base = metadata.get("base_sha")
        if (not isinstance(base, str) or re.fullmatch(r"[a-f0-9]{40}", base) is None
                or _project_id(source_project, branch, base) != project_id):
            raise _fail("WORKSPACE_CONTENDED", "candidate creation base identity mismatch")
    dirty, _status_sha, _status_entries = _status_state(candidate_root)
    current_branch = _run_git(
        candidate_root,
        ["rev-parse", "--abbrev-ref", "HEAD"],
        operation="read candidate branch",
    )
    current_head = _run_git(
        candidate_root,
        ["rev-parse", "HEAD"],
        operation="read candidate head",
    ).lower()
    if (dirty and not allow_partial_unmodified_cleanup) or current_branch != branch or current_head != head_sha:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate git state does not match cleanup expectations",
            details={
                "project_id": project_id,
                "branch": current_branch,
                "head": current_head,
                "dirty": dirty,
            },
        )
    if dirty:
        _require_cleanup_tree_removable(candidate_root, expected_dev=candidate_root.lstat().st_dev)
        _verify_unmodified_partial_tree(candidate_root, head_sha, source_project)
    else:
        _require_tracked_files_match_head(candidate_root)
    _require_secondary_branch_history(candidate_root, branch=branch, head=head_sha)
    if metadata.get("recovery_mode") == "delivered_managed_bundle":
        _require_delivered_bundle_local_history(candidate_root, branch=branch, head=head_sha)
    evidence = _candidate_active_evidence_details(candidate_root)
    if evidence is not None:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone still has active task or delivery evidence",
            details={"project_id": project_id, "evidence": evidence},
        )


def _require_secondary_branch_history(root: Path, *, branch: str, head: str) -> None:
    """A delivered primary HEAD cannot authorize deletion of independent local branches."""
    refs = _equivalent_git(
        root, ["for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/heads/"],
        "inspect candidate local branch history",
    ).splitlines()
    expected = f"refs/heads/{branch}"
    secondary: list[tuple[str, str]] = []
    found = False
    for line in refs:
        fields = line.split()
        if (
            len(fields) != 2 or not fields[0].startswith("refs/heads/")
            or not re.fullmatch(r"[a-f0-9]{40}", fields[1])
        ):
            raise _fail("WORKSPACE_CONTENDED", "candidate local branch identity is unproven")
        ref, sha = fields
        if ref == expected:
            found = sha == head
        else:
            secondary.append((ref, sha))
    if not found or len(secondary) > 128:
        raise _fail("WORKSPACE_CONTENDED", "candidate local branch inventory is unproven")
    if secondary:
        _require_unaltered_history(root)
        for ref, sha in secondary:
            try:
                _equivalent_git(root, ["merge-base", "--is-ancestor", sha, head],
                                "prove secondary branch preserved in cleanup head")
            except CandidateCloneError as exc:
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate has secondary branch history not proven in the cleanup head",
                    details={"ref": ref, "head": sha, "cleanup_head": head},
                ) from exc


def validate_equivalent_merge(value: dict[str, str] | None) -> dict[str, str] | None:
    """Strict, explicit acknowledgement of dropping only redundant merge history."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"base_sha", "tree_sha", "other_parent_sha", "reason"}:
        raise _fail("INVALID_INPUT", "equivalent_merge requires base_sha, tree_sha, other_parent_sha and reason")
    if any(not isinstance(item, str) for item in value.values()):
        raise _fail("INVALID_INPUT", "equivalent_merge values must be strings")
    for key in ("base_sha", "tree_sha", "other_parent_sha"):
        if not re.fullmatch(r"[0-9a-f]{40}", value[key]):
            raise _fail("INVALID_INPUT", "equivalent_merge requires exact lowercase Git object IDs")
    reason = value["reason"].strip()
    if not 20 <= len(reason) <= 500 or not reason.isprintable():
        raise _fail("INVALID_INPUT", "equivalent_merge requires a bounded explicit owner discard reason")
    return {**value, "reason": reason}


def validate_tree_equivalent(value: dict[str, str] | None) -> dict[str, str] | None:
    """Strict, explicit acknowledgement of dropping only a tree-equal no-op commit."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"base_sha", "tree_sha", "reason"}:
        raise _fail("INVALID_INPUT", "tree_equivalent requires base_sha, tree_sha and reason")
    if any(not isinstance(item, str) for item in value.values()):
        raise _fail("INVALID_INPUT", "tree_equivalent values must be strings")
    for key in ("base_sha", "tree_sha"):
        if not re.fullmatch(r"[0-9a-f]{40}", value[key]):
            raise _fail("INVALID_INPUT", "tree_equivalent requires exact lowercase Git object IDs")
    reason = value["reason"].strip()
    if not 20 <= len(reason) <= 500 or not reason.isprintable():
        raise _fail("INVALID_INPUT", "tree_equivalent requires a bounded explicit owner discard reason")
    return {**value, "reason": reason}


def _equivalent_git(root: Path, args: list[str], operation: str) -> str:
    return _run_git(
        root, ["--no-replace-objects", "-c", "core.commitGraph=false", *args],
        operation=operation,
    )


def _require_complete_history(root: Path) -> None:
    if _equivalent_git(root, ["rev-parse", "--is-shallow-repository"], "inspect equivalent history") != "false":
        raise _fail("CHECK_FAILED", "equivalent merge proof requires complete Git history")
    _require_unaltered_history(root)


def _require_unaltered_history(root: Path) -> None:
    grafts = Path(_equivalent_git(root, ["rev-parse", "--git-path", "info/grafts"], "inspect Git graft path"))
    if not grafts.is_absolute():
        grafts = root / grafts
    if grafts.exists() or grafts.is_symlink():
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge proof refuses grafted history")
    if _equivalent_git(root, ["for-each-ref", "--format=%(refname)", "refs/replace/"], "inspect replacement refs"):
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge proof refuses replacement refs")


def _prove_retired_preservation(
    source_root: Path, preserved_ref: str, expected_head_sha: str,
) -> dict[str, str]:
    """Prove exact history, never a patch-equivalent replacement.

    Only called for cache replay after an exact completed source transaction.
    Reuse existing canonical objects; do not fetch, restore refs or clone.
    """
    if _probe_remote_ref(source_root, preserved_ref).status is not RemoteRefStatus.ABSENT:
        raise _fail("CHECK_FAILED", "retired preservation ref absence is unproven", retryable=True)
    observed = _probe_remote_default_head(source_root)
    if (
        observed.status is not RemoteRefStatus.FOUND
        or observed.branch not in _PROTECTED_BRANCHES
        or not observed.sha
        or not re.fullmatch(r"[0-9a-f]{40}", observed.sha)
    ):
        raise _fail("CHECK_FAILED", "retired preservation default history is unproven", retryable=True)
    # A shallow boundary only removes parent edges. Positive reachability
    # through the remaining real commit graph is sufficient; a missing
    # path or object is still a failure. Never permit grafts or replacements.
    _require_unaltered_history(source_root)
    try:
        _equivalent_git(
            source_root, ["merge-base", "--is-ancestor", expected_head_sha, observed.sha],
            "prove retired preservation exact head delivered",
        )
    except CandidateCloneError as exc:
        raise _fail(
            "CHECK_FAILED", "retired preservation head is not proven in exact remote default history",
            retryable=True,
        ) from exc
    if (
        _probe_remote_default_head(source_root) != observed
        or _probe_remote_ref(source_root, preserved_ref).status is not RemoteRefStatus.ABSENT
    ):
        raise _fail("CHECK_FAILED", "retired preservation remote state changed", retryable=True)
    assert observed.branch is not None
    return {"default_branch": observed.branch, "default_head": observed.sha}


def _require_equivalent_merge_remote(source_root: Path, proof: dict[str, str]) -> None:
    """Prove both immutable parents are reachable from the live trusted default.

    Use the already-present source objects, not a fresh clone or an untrusted
    candidate tracking ref. If the canonical checkout lacks the remote tip,
    fail closed until the existing supported exact fetch has refreshed it.
    """
    observed = _probe_remote_default_head(source_root)
    if (
        observed.status is not RemoteRefStatus.FOUND
        or observed.branch not in _PROTECTED_BRANCHES
        or not observed.sha
        or not re.fullmatch(r"[0-9a-f]{40}", observed.sha)
    ):
        raise _fail("CHECK_FAILED", "equivalent merge remote default history is unproven", retryable=True)
    _require_complete_history(source_root)
    try:
        for parent in (proof["base_sha"], proof["other_parent_sha"]):
            _equivalent_git(
                source_root, ["merge-base", "--is-ancestor", parent, observed.sha],
                "prove equivalent merge parent delivered",
            )
        tree = _equivalent_git(
            source_root, ["rev-parse", "--verify", proof["base_sha"] + "^{tree}"],
            "prove delivered equivalent base tree",
        )
    except CandidateCloneError as exc:
        raise _fail(
            "CHECK_FAILED", "equivalent merge parents are not proven in the exact remote default history",
            retryable=True,
        ) from exc
    if tree != proof["tree_sha"] or _probe_remote_default_head(source_root) != observed:
        raise _fail("CHECK_FAILED", "equivalent merge remote tree or default ref changed", retryable=True)


def _require_equivalent_merge(
    candidate_root: Path, *, expected_head_sha: str, expected_branch: str, proof: dict[str, str],
) -> None:
    """Allow only one two-parent merge with no unique tree or parent history."""
    base, other, tree = proof["base_sha"], proof["other_parent_sha"], proof["tree_sha"]
    metadata = _read_metadata(candidate_root)
    if (
        len({base, other, expected_head_sha}) != 3
        or metadata.get("version") != 1
        or metadata.get("base_sha") != base
        or metadata.get("head") != base
        or not isinstance(metadata.get("source_project"), str)
        or _project_id(metadata["source_project"], expected_branch, base) != candidate_root.name
    ):
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge has no immutable creation-base proof")
    _require_complete_history(candidate_root)
    identity = _equivalent_git(
        candidate_root, ["show", "-s", "--no-show-signature", "--format=%T%n%P", expected_head_sha],
        "inspect exact redundant merge",
    ).splitlines()
    if identity != [tree, f"{base} {other}"] or _equivalent_git(
        candidate_root, ["rev-parse", "--verify", base + "^{tree}"], "inspect creation base tree",
    ) != tree:
        raise _fail("WORKSPACE_CONTENDED", "candidate is not a single merge with the identical creation-base tree")

    refs = _equivalent_git(
        candidate_root, ["for-each-ref", "--format=%(refname) %(objectname)"],
        "inspect equivalent merge refs",
    ).splitlines()
    expected_ref = f"refs/heads/{expected_branch} {expected_head_sha}"
    if expected_ref not in refs or any(
        line != expected_ref
        and not (
            line.startswith("refs/heads/archive/candidate-") and line.endswith(f" {expected_head_sha}")
        )
        and not (
            line.startswith("refs/remotes/origin/") and line.rsplit(" ", 1)[-1] in {base, other}
        )
        for line in refs
    ):
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge contains extra or changed Git refs")
    if _equivalent_git(
        candidate_root, ["ls-files", "--others", "--ignored", "--exclude-standard"],
        "inspect ignored equivalent merge files",
    ):
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge contains ignored files")
    if _equivalent_git(
        candidate_root, ["fsck", "--full", "--no-reflogs", "--unreachable"],
        "inspect equivalent merge unreachable Git objects",
    ):
        raise _fail("WORKSPACE_CONTENDED", "equivalent merge contains unreachable Git objects")


def _require_tree_equivalent_remote(source_root: Path, proof: dict[str, str]) -> None:
    """Prove the creation base is reachable from the live trusted default.

    Use the already-present source objects, not a fresh clone or an untrusted
    candidate tracking ref. If the canonical checkout lacks the remote tip,
    fail closed until the existing supported exact fetch has refreshed it.
    """
    observed = _probe_remote_default_head(source_root)
    if (
        observed.status is not RemoteRefStatus.FOUND
        or observed.branch not in _PROTECTED_BRANCHES
        or not observed.sha
        or not re.fullmatch(r"[0-9a-f]{40}", observed.sha)
    ):
        raise _fail("CHECK_FAILED", "tree-equivalent remote default history is unproven", retryable=True)
    _require_complete_history(source_root)
    try:
        _equivalent_git(
            source_root, ["merge-base", "--is-ancestor", proof["base_sha"], observed.sha],
            "prove tree-equivalent base delivered",
        )
        tree = _equivalent_git(
            source_root, ["rev-parse", "--verify", proof["base_sha"] + "^{tree}"],
            "prove delivered tree-equivalent base tree",
        )
    except CandidateCloneError as exc:
        raise _fail(
            "CHECK_FAILED", "tree-equivalent base is not proven in the exact remote default history",
            retryable=True,
        ) from exc
    if tree != proof["tree_sha"] or _probe_remote_default_head(source_root) != observed:
        raise _fail("CHECK_FAILED", "tree-equivalent remote tree or default ref changed", retryable=True)


def _require_tree_equivalent(
    candidate_root: Path, *, expected_head_sha: str, expected_branch: str, proof: dict[str, str],
) -> None:
    """Allow only one single-parent commit whose tree equals the creation base."""
    base, tree = proof["base_sha"], proof["tree_sha"]
    metadata = _read_metadata(candidate_root)
    if (
        len({base, expected_head_sha}) != 2
        or metadata.get("version") != 1
        or metadata.get("base_sha") != base
        or metadata.get("head") != base
        or not isinstance(metadata.get("source_project"), str)
        or _project_id(metadata["source_project"], expected_branch, base) != candidate_root.name
    ):
        raise _fail("WORKSPACE_CONTENDED", "tree-equivalent has no immutable creation-base proof")
    _require_complete_history(candidate_root)
    identity = _equivalent_git(
        candidate_root, ["show", "-s", "--no-show-signature", "--format=%T%n%P", expected_head_sha],
        "inspect exact tree-equivalent commit",
    ).splitlines()
    if identity != [tree, base] or _equivalent_git(
        candidate_root, ["rev-parse", "--verify", base + "^{tree}"], "inspect creation base tree",
    ) != tree:
        raise _fail("WORKSPACE_CONTENDED", "candidate is not a single-parent commit with the identical creation-base tree")

    refs = _equivalent_git(
        candidate_root, ["for-each-ref", "--format=%(refname) %(objectname)"],
        "inspect tree-equivalent refs",
    ).splitlines()
    expected_ref = f"refs/heads/{expected_branch} {expected_head_sha}"
    if expected_ref not in refs or any(
        line != expected_ref
        and not (
            line.startswith("refs/heads/archive/candidate-") and line.endswith(f" {expected_head_sha}")
        )
        and not (
            line.startswith("refs/remotes/origin/") and line.rsplit(" ", 1)[-1] == base
        )
        for line in refs
    ):
        raise _fail("WORKSPACE_CONTENDED", "tree-equivalent contains extra or changed Git refs")
    if _equivalent_git(
        candidate_root, ["ls-files", "--others", "--ignored", "--exclude-standard"],
        "inspect ignored tree-equivalent files",
    ):
        raise _fail("WORKSPACE_CONTENDED", "tree-equivalent contains ignored files")
    if _equivalent_git(
        candidate_root, ["fsck", "--full", "--no-reflogs", "--unreachable"],
        "inspect tree-equivalent unreachable Git objects",
    ):
        raise _fail("WORKSPACE_CONTENDED", "tree-equivalent contains unreachable Git objects")


def _require_unmodified_abandonment(candidate_root: Path, *, expected_head_sha: str, expected_branch: str) -> None:
    """Refuse to discard even a clean candidate if it contains unique Git data.

    The base identity is immutable provenance from prepare_candidate_clone; the
    worktree and all local refs are checked separately at cleanup time.  An
    unreachable object may represent work saved only in the Git object store.
    """
    metadata = _read_metadata(candidate_root)
    if (
        metadata.get("version") != 1
        or metadata.get("base_sha") != expected_head_sha
        or metadata.get("head") != expected_head_sha
        or not re.fullmatch(r"[0-9a-f]{40}", expected_head_sha)
        or not isinstance(metadata.get("source_project"), str)
        or _project_id(metadata["source_project"], expected_branch, expected_head_sha)
        != candidate_root.name
    ):
        raise _fail(
            "WORKSPACE_CONTENDED",
            "abandoned candidate has no exact immutable unchanged-base proof",
        )
    refs = _run_git(
        candidate_root,
        ["for-each-ref", "--format=%(refname) %(objectname)"],
        operation="inspect abandoned candidate refs",
    ).splitlines()
    expected_ref = f"refs/heads/{expected_branch} {expected_head_sha}"
    if expected_ref not in refs or any(
        line != expected_ref
        and not (
            line.startswith("refs/remotes/origin/")
            and line.endswith(f" {expected_head_sha}")
        )
        for line in refs
    ):
        raise _fail(
            "WORKSPACE_CONTENDED",
            "abandoned candidate has extra or changed Git refs",
        )
    unreachable = _run_git(
        candidate_root,
        ["fsck", "--full", "--no-reflogs", "--unreachable"],
        timeout=60,
        operation="inspect abandoned candidate unreachable Git objects",
    )
    if unreachable.strip():
        raise _fail(
            "WORKSPACE_CONTENDED",
            "abandoned candidate contains unreachable Git objects",
        )


def _require_cleanup_tree_removable(candidate_root: Path, *, expected_dev: int) -> None:
    """Fail closed before unregistering when rmtree cannot safely finish.

    Git status ignores generated build output, which may contain root-owned
    directories. A late rmtree PermissionError used to remove the registry
    entry and some Git objects before stopping at that generated directory.
    Inspect with lstat and never descend through symlinks. A permission scan
    is not an atomic ownership lease; run it again at the removal boundary.
    """
    candidate_uid = os.geteuid()
    pending = [candidate_root]
    examined = 0
    max_entries = 200_000
    try:
        if not os.access(
            candidate_root.parent, os.W_OK | os.X_OK, effective_ids=True
        ):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate cleanup parent is not writable",
                details={"failure_class": "parent_permission"},
            )
        while pending:
            directory = pending.pop()
            directory_stat = directory.lstat()
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_dev != expected_dev
                or directory_stat.st_uid != candidate_uid
            ):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate cleanup tree has an unsafe directory identity",
                    details={"failure_class": "directory_identity"},
                )
            if not os.access(
                directory, os.R_OK | os.W_OK | os.X_OK, effective_ids=True
            ):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate cleanup tree has an inaccessible directory",
                    details={"failure_class": "directory_permission"},
                )
            with os.scandir(directory) as children:
                for entry in children:
                    examined += 1
                    if examined > max_entries:
                        raise _fail(
                            "WORKSPACE_CONTENDED",
                            "candidate cleanup tree exceeds bounded preflight",
                            details={"failure_class": "inventory_limit"},
                        )
                    child = Path(entry.path)
                    child_stat = child.lstat()
                    if (
                        child_stat.st_uid != candidate_uid
                        or child_stat.st_dev != expected_dev
                    ):
                        raise _fail(
                            "WORKSPACE_CONTENDED",
                            "candidate cleanup tree contains foreign-owned or mounted data",
                            details={"failure_class": "foreign_entry"},
                        )
                    if stat.S_ISDIR(child_stat.st_mode):
                        pending.append(child)
                    elif not (
                        stat.S_ISREG(child_stat.st_mode)
                        or stat.S_ISLNK(child_stat.st_mode)
                    ):
                        raise _fail(
                            "WORKSPACE_CONTENDED",
                            "candidate cleanup tree contains a special filesystem entry",
                            details={"failure_class": "special_entry"},
                        )
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate cleanup tree cannot be inspected safely",
            retryable=True,
            details={"failure_class": "inventory_unavailable"},
        ) from exc


def _is_resumable_partial_cleanup_tail(
    candidate_root: Path,
    *,
    config_dir: Path,
    project_id: str,
    phase: str | None,
) -> bool:
    """Recognize the exact post-unregister tail of an interrupted rmtree.

    A ``registry_removed`` tombstone is written only after the candidate was
    proven clean, dependency-free, reference-safe, and unregistered. If the
    same leased directory inode still exists but its ``.git`` directory is
    already gone, a failed ``shutil.rmtree`` may have removed Git metadata
    before returning an error. Requiring Git metadata again makes that
    transaction impossible to resume.

    The caller has already verified the tombstone identity and directory
    device/inode. Keep this recovery narrow: only a missing ``.git`` after
    ``registry_removed`` with the project still absent from every registry is
    eligible. Any present-but-unsafe Git entry remains fail-closed.
    """
    if phase != "registry_removed":
        return False

    git_dir = candidate_root / ".git"
    try:
        git_stat = git_dir.lstat()
    except FileNotFoundError:
        if _registry_has_candidate(config_dir, project_id):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "partially removed candidate unexpectedly reappeared in the registry",
            ) from None
        return True
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "partially removed candidate git state cannot be inspected",
            retryable=True,
        ) from exc

    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
        raise _fail(
            "WORKSPACE_CONTENDED",
            "partially removed candidate has unsafe git metadata",
        )
    return False


def _require_preserved_head(
    source_root: Path,
    preserved_ref: str,
    expected_head_sha: str,
    *,
    context: str,
) -> None:
    probe = _probe_remote_ref(source_root, preserved_ref)
    if probe.status is not RemoteRefStatus.FOUND or probe.sha != expected_head_sha:
        raise _fail(
            "CHECK_FAILED",
            f"candidate head is not proven at the requested preservation ref ({context})",
            retryable=True,
        )


def _require_delivery_branch_absent(
    source_root: Path,
    branch: str,
    *,
    context: str,
) -> None:
    probe = _probe_remote_ref(source_root, branch)
    if probe.status is RemoteRefStatus.FOUND:
        raise _fail(
            "WORKSPACE_CONTENDED",
            f"candidate delivery branch is still published remotely ({context})",
        )
    if probe.status is RemoteRefStatus.UNKNOWN:
        raise _fail(
            "CHECK_FAILED",
            f"candidate delivery branch remote state is unknown ({context})",
            retryable=True,
        )


def _enforce_reference_guard(reference_guard: Callable[[], None]) -> None:
    if not callable(reference_guard):
        raise _fail(
            "INVALID_INPUT",
            "reference_guard must be a callable that raises on blocking active references",
        )
    try:
        reference_guard()
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "active reference guard blocked candidate cleanup",
            retryable=False,
            details={"guard_error": type(exc).__name__},
        ) from exc


def _enforce_delivery_guard(delivery_guard: Callable[[], None] | None) -> None:
    if not callable(delivery_guard):
        raise _fail(
            "INVALID_INPUT",
            "delivery_guard must be callable when preserved_ref is omitted",
        )
    try:
        delivery_guard()
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise _fail(
            "CHECK_FAILED",
            "candidate delivery proof could not be verified",
            retryable=True,
            details={"guard_error": type(exc).__name__},
        ) from exc


def _reset_all_registry_caches() -> None:
    """Invalidate both registry caches after a candidate registry mutation.

    ``app.workspace.registry`` and ``mcp_infra.adapters.workspace`` keep
    independent singletons; resetting only one leaves ``project_list``
    serving a stale snapshot until restart.  Best-effort: a cache reset
    failure must not mask the registry mutation itself, but it is logged
    so a stale cache is observable instead of silently hidden.
    """
    try:
        reset_registry()
    except Exception:  # noqa: BLE001 - cache invalidation is best-effort
        logger.exception("App workspace registry cache reset failed")
    try:
        from examples.mcp_server.mcp_infra.adapters.workspace import (
            reset_workspace_registry_cache,
        )

        reset_workspace_registry_cache()
    except Exception:  # noqa: BLE001 - cache invalidation is best-effort
        logger.exception("MCP workspace registry cache reset failed")


def _unregister_candidate(
    *,
    config_dir: Path,
    journal_root: Path,
    project_id: str,
    root: str,
) -> ProjectUnregistrationResult:
    try:
        result = unregister_project_exact(
            config_dir=config_dir,
            journal_root=journal_root,
            project_id=project_id,
            expected_root=root,
            expected_type="candidate-clone",
        )
    except ProjectRegistrationError as exc:
        raise _fail(exc.code, exc.message) from exc
    _reset_all_registry_caches()
    return result


def _registry_store_paths(config_dir: Path) -> list[Path]:
    paths = [config_dir / "projects.yaml"]
    runtime = resolve_runtime_registry_path(config_dir / "projects.yaml")
    if runtime is not None:
        paths.append(runtime)
    return paths


def _registry_has_candidate(
    config_dir: Path, project_id: str, *, expected_root: str | None = None,
) -> bool:
    """Inspect raw registry identity before any managed cleanup journal mutation.

    A legacy git-source may share a project ID but is not a managed candidate
    clone. Refuse it before writing a prepared tombstone; otherwise unregister
    fails its later CAS and strands a transaction that blocks adoption.
    """
    present = False
    for path in _registry_store_paths(config_dir):
        if not path.exists():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise _fail("TOOL_EXECUTION_FAILED", "workspace registry cannot be read") from exc
        if not isinstance(data, dict):
            continue
        projects = data.get("projects")
        if not isinstance(projects, dict):
            continue
        entry = projects.get(project_id)
        if entry is None:
            continue
        if expected_root is not None:
            if (
                not isinstance(entry, dict)
                or entry.get("root") != expected_root
                or entry.get("type") != "candidate-clone"
                or entry.get("root_selector", "default") != "default"
            ):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate registry identity does not match managed cleanup scope",
                    retryable=False,
                    details={"recovery_action": "legacy_source_requires_separate_guarded_reconciliation"},
                )
            if present:
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate is registered in multiple registry stores",
                    retryable=False,
                )
        if isinstance(entry, dict) and entry:
            present = True
    return present


def candidate_store_inventory(*, config_dir: Path) -> dict[str, Any]:
    """Compare persisted candidate registrations with the physical candidate store.

    This is deliberately read-only and does not adopt filesystem entries into the
    trusted project registry.  A direct ``candidate-*`` directory can survive an
    interrupted unregister/cleanup transaction, while ``WorkspaceRegistry`` omits
    missing roots by design.  Expose both sides so callers can detect either drift
    direction instead of treating ``project_list`` as proof that the store is clean.
    """
    config_dir = config_dir.resolve()
    workspace_root = _workspace_root(config_dir)
    candidates_root = _candidate_clones_root(workspace_root)

    registered: set[str] = set()
    for path in _registry_store_paths(config_dir):
        if not path.exists():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "workspace registry cannot be read",
                retryable=True,
            ) from exc
        if not isinstance(data, dict):
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "workspace registry is malformed",
                retryable=False,
            )
        projects = data.get("projects", {})
        if projects is None:
            projects = {}
        if not isinstance(projects, dict):
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "workspace registry projects mapping is malformed",
                retryable=False,
            )
        for project_id, entry in projects.items():
            if not isinstance(project_id, str) or not isinstance(entry, dict):
                continue
            if entry.get("type") != "candidate-clone":
                continue
            if entry.get("root") != f"{_CANDIDATE_CLONES_DIRNAME}/{project_id}":
                continue
            if _PROJECT_ID_RE.fullmatch(project_id):
                registered.add(project_id)

    physical: set[str] = set()
    unsafe_entries: list[str] = []
    invalid_entry_count = 0
    try:
        root_stat = candidates_root.lstat()
    except FileNotFoundError:
        root_stat = None
    except OSError as exc:
        raise _fail(
            "TOOL_EXECUTION_FAILED",
            "candidate store cannot be inspected",
            retryable=True,
        ) from exc

    if root_stat is not None:
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise _fail(
                "POLICY_DENIED",
                "candidate store root is not a safe directory",
                retryable=False,
            )
        try:
            with os.scandir(candidates_root) as entries:
                for entry in entries:
                    if not entry.name.startswith("candidate-"):
                        continue
                    if not _PROJECT_ID_RE.fullmatch(entry.name):
                        invalid_entry_count += 1
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            unsafe_entries.append(entry.name)
                            continue
                    except OSError as exc:
                        raise _fail(
                            "TOOL_EXECUTION_FAILED",
                            "candidate store entry cannot be inspected",
                            retryable=True,
                        ) from exc
                    physical.add(entry.name)
        except CandidateCloneError:
            raise
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate store cannot be scanned",
                retryable=True,
            ) from exc

    unregistered = sorted(physical - registered)
    missing = sorted(registered - physical)
    unsafe_entries.sort()
    consistent = not unregistered and not missing and not unsafe_entries and invalid_entry_count == 0
    return {
        "consistent": consistent,
        "physical_candidate_count": len(physical),
        "registered_candidate_count": len(registered),
        "unregistered_candidate_ids": unregistered,
        "missing_candidate_ids": missing,
        "unsafe_candidate_entries": unsafe_entries,
        "invalid_candidate_entry_count": invalid_entry_count,
    }


def _register_candidate(
    *,
    config_dir: Path,
    journal_root: Path,
    project_id: str,
    root: str,
    source_project: str,
) -> tuple[bool, str | None]:
    try:
        runtime_overlay = resolve_runtime_registry_path(config_dir / "projects.yaml")
        result = register_project(
            config_dir=config_dir,
            journal_root=journal_root,
            project_id=project_id,
            root=root,
            project_type="candidate-clone",
            description=f"Durable writeable candidate clone for {source_project}",
            tags=["candidate", "agent", "durable"],
            parent=None,
            persist_to_source=runtime_overlay is None,
        )
        _reset_all_registry_caches()
        return True, result.registry_hash
    except ProjectRegistrationError as exc:
        if exc.code == "ALREADY_EXISTS":
            _reset_all_registry_caches()
            return False, None
        raise _fail(exc.code, exc.message) from exc


def _lineage_lock_name(project: str, branch: str) -> str:
    digest = hashlib.sha256(f"{project}\0{branch}".encode()).hexdigest()[:16]
    return f"{_slug(project, limit=32)}-{_slug(branch, limit=48)}-{digest}.lock"


@contextlib.contextmanager
def _lineage_lock(workspace_root: Path, project: str, branch: str) -> Iterator[None]:
    """Serialize one source-project/branch lineage without following symlinks."""
    clones_root = _candidate_clones_root(workspace_root)
    try:
        clones_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _fail(
            "CANDIDATE_LOCK_FAILED",
            "candidate lineage lock storage could not be prepared",
            retryable=True,
        ) from exc

    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        clones_fd = os.open(str(clones_root), directory_flags | nofollow)
    except OSError as exc:
        raise _fail(
            "CANDIDATE_LOCK_FAILED",
            "candidate lineage lock storage is unsafe or unavailable",
            retryable=True,
        ) from exc

    locks_fd: int | None = None
    lock_fd: int | None = None
    acquired = False
    try:
        try:
            os.mkdir(_LINEAGE_LOCKS_DIRNAME, 0o700, dir_fd=clones_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _fail(
                "CANDIDATE_LOCK_FAILED",
                "candidate lineage lock directory could not be prepared",
                retryable=True,
            ) from exc

        try:
            locks_fd = os.open(
                _LINEAGE_LOCKS_DIRNAME,
                directory_flags | nofollow,
                dir_fd=clones_fd,
            )
        except OSError as exc:
            raise _fail(
                "CANDIDATE_LOCK_FAILED",
                "candidate lineage lock directory is unsafe or unavailable",
                retryable=True,
            ) from exc

        lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | nofollow
        try:
            lock_fd = os.open(
                _lineage_lock_name(project, branch),
                lock_flags,
                0o600,
                dir_fd=locks_fd,
            )
        except OSError as exc:
            raise _fail(
                "CANDIDATE_LOCK_FAILED",
                "candidate lineage lock is unsafe or unavailable",
                retryable=True,
            ) from exc

        try:
            lock_stat = os.fstat(lock_fd)
        except OSError as exc:
            raise _fail(
                "CANDIDATE_LOCK_FAILED",
                "candidate lineage lock could not be inspected",
                retryable=True,
            ) from exc
        if not stat.S_ISREG(lock_stat.st_mode):
            raise _fail(
                "CANDIDATE_LOCK_FAILED",
                "candidate lineage lock is not a regular file",
                retryable=False,
            )

        deadline = time.monotonic() + _LINEAGE_LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _fail(
                        "CANDIDATE_LOCK_TIMEOUT",
                        "candidate lineage lock could not be acquired",
                        retryable=True,
                    ) from None
                time.sleep(_LINEAGE_LOCK_POLL_S)
            except OSError as exc:
                raise _fail(
                    "CANDIDATE_LOCK_FAILED",
                    "candidate lineage lock could not be acquired",
                    retryable=True,
                ) from exc
        yield
    finally:
        if lock_fd is not None:
            if acquired:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(lock_fd)
        if locks_fd is not None:
            os.close(locks_fd)
        os.close(clones_fd)


def _lineage_scan_failure(message: str) -> CandidateCloneError:
    return _fail("CANDIDATE_LINEAGE_SCAN_FAILED", message, retryable=True)


def _read_candidate_metadata(candidate_dir: Path) -> dict[str, Any]:
    git_dir = candidate_dir / ".git"
    metadata_path = git_dir / _METADATA_FILENAME
    try:
        git_stat = git_dir.lstat()
        metadata_stat = metadata_path.lstat()
    except OSError as exc:
        raise _lineage_scan_failure("candidate lineage metadata is unavailable") from exc
    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
        raise _lineage_scan_failure("candidate lineage git metadata is unsafe")
    if stat.S_ISLNK(metadata_stat.st_mode) or not stat.S_ISREG(metadata_stat.st_mode):
        raise _lineage_scan_failure("candidate lineage metadata is unsafe")
    try:
        data = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise _lineage_scan_failure("candidate lineage metadata cannot be read") from exc
    if not isinstance(data, dict):
        raise _lineage_scan_failure("candidate lineage metadata is malformed")
    if data.get("project_id") != candidate_dir.name:
        raise _lineage_scan_failure("candidate lineage metadata identity does not match its directory")
    if not isinstance(data.get("source_project"), str) or not isinstance(data.get("branch"), str):
        raise _lineage_scan_failure("candidate lineage metadata is incomplete")
    return data


_MAX_LEGACY_REMOTE_HOPS = 8


def _legacy_local_origin(candidate_dir: Path) -> Path | None:
    """Return one safe sibling-clone origin, or fail closed.

    Some pre-lineage candidate clones were cloned from another candidate
    instead of directly from Gitea. A local path is not itself a repository
    identity, so it is useful only as a bounded link to a sibling clone whose
    trusted Gitea identity can be resolved independently.
    """
    try:
        names = {
            line.strip()
            for line in _run_git(
                candidate_dir,
                ["remote"],
                operation="inspect legacy candidate remotes",
            ).splitlines()
            if line.strip()
        }
        urls = {
            _run_git(
                candidate_dir,
                ["remote", "get-url", "--push", name],
                operation="inspect legacy candidate remote",
            ).strip()
            for name in names
        }
        urls.discard("")
        if len(urls) != 1:
            return None
        raw_target = Path(next(iter(urls)))
        if not raw_target.is_absolute():
            return None
        sibling_root = candidate_dir.parent.resolve(strict=True)
        target_stat = raw_target.lstat()
        target = raw_target.resolve(strict=True)
        git_stat = (target / ".git").lstat()
    except (CandidateCloneError, OSError):
        return None
    if target.parent != sibling_root or target == candidate_dir.resolve():
        return None
    if not target.name.startswith("candidate-"):
        return None
    if stat.S_ISLNK(target_stat.st_mode) or not stat.S_ISDIR(target_stat.st_mode):
        return None
    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
        return None
    return target


def _legacy_trusted_remote(candidate_dir: Path) -> str | None:
    """Resolve a legacy clone's trusted Gitea identity through safe local hops."""
    current = candidate_dir
    visited: set[Path] = set()
    for _ in range(_MAX_LEGACY_REMOTE_HOPS):
        try:
            resolved = current.resolve(strict=True)
            git_stat = (resolved / ".git").lstat()
        except OSError:
            return None
        if resolved in visited:
            return None
        visited.add(resolved)
        if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
            return None
        try:
            _username, candidate_url, _token = _resolve_trusted_remote(resolved)
        except ManagedSourceBundleError:
            next_root = _legacy_local_origin(resolved)
            if next_root is None:
                return None
            current = next_root
            continue
        return candidate_url or None
    return None


def _is_verified_foreign_repository(candidate_dir: Path, source_root: Path) -> bool:
    """Exclude a legacy clone only on two unambiguous trusted repo identities."""
    try:
        git_stat = (candidate_dir / ".git").lstat()
        if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
            return False
        _username, requested_url, _token = _resolve_trusted_remote(source_root)
        candidate_url = _legacy_trusted_remote(candidate_dir)
    except (OSError, ManagedSourceBundleError):
        return False
    return bool(requested_url and candidate_url and requested_url != candidate_url)


def _find_lineage_claimant(
    workspace_root: Path,
    *,
    source_project: str,
    branch: str,
    exclude_project_id: str,
    source_root: Path,
) -> dict[str, Any] | None:
    clones_root = _candidate_clones_root(workspace_root)
    try:
        with os.scandir(clones_root) as entries:
            for entry in entries:
                if entry.name == _LINEAGE_LOCKS_DIRNAME or entry.name == exclude_project_id:
                    continue
                if not entry.name.startswith("candidate-"):
                    continue
                # Candidate ids encode a fixed project/branch prefix followed
                # by base and identity hashes. A well-formed id outside that
                # prefix cannot claim this lineage; do not let abandoned
                # clones for other lineages poison every new preparation.
                # Unknown names and matching prefixes still fail closed.
                suffix = re.fullmatch(r"(candidate-.+)-[0-9a-f]{12}-[0-9a-f]{12}", entry.name)
                requested_prefix = _project_id(source_project, branch, "0" * 40).rsplit("-", 2)[0]
                if suffix is not None and suffix.group(1) != requested_prefix:
                    continue
                # A name that carries the requested lineage prefix but a
                # non-hash tail (e.g. a manually suffixed "-wt-<issue>"
                # clone) is not a managed id and not a legacy clone either:
                # it is an unregistered foreign directory that happens to
                # shadow this lineage. Never silently skip it -- that would
                # let a fresh clone be created beside an unadopted one and
                # leave the store permanently inconsistent (physical
                # candidate with no registry entry and no metadata). Fail
                # closed with the same repair path as other unproven
                # lineage entries. Check this before the foreign-repository
                # skip below: a suffixed clone of the same repository is
                # exactly the case that skip must not excuse.
                if suffix is None and entry.name.startswith(requested_prefix + "-"):
                    raise _lineage_scan_failure(
                        "candidate lineage entry has a non-managed id suffix"
                    )
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        raise _lineage_scan_failure("candidate lineage entry is unsafe")
                except OSError as exc:
                    raise _lineage_scan_failure("candidate lineage entry cannot be inspected") from exc
                # Legacy manually registered clones lack the managed id suffix.
                # Their names alone prove nothing; only a trusted, distinct Git
                # repository identity can exclude them from this lineage.
                if suffix is None and _is_verified_foreign_repository(Path(entry.path), source_root):
                    continue
                try:
                    metadata = _read_candidate_metadata(Path(entry.path))
                except CandidateCloneError as exc:
                    candidate_dir = Path(entry.path)
                    try:
                        git_stat = (candidate_dir / ".git").lstat()
                    except OSError:
                        git_stat = None
                    if git_stat is None or stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISDIR(git_stat.st_mode):
                        exc.details = {
                            "candidate_project_id": entry.name,
                            "repair_action": "Adopt this candidate only after its Git metadata is restored to a safe directory.",
                        }
                        raise
                    try:
                        actual_branch = _run_git(
                            candidate_dir,
                            ["rev-parse", "--abbrev-ref", "HEAD"],
                            operation="inspect legacy candidate lineage branch",
                        )
                    except CandidateCloneError:
                        actual_branch = None
                    if actual_branch not in {None, "HEAD", branch}:
                        continue
                    exc.details = {
                        "candidate_project_id": entry.name,
                        "observed_branch": actual_branch,
                        "repair_action": "Adopt this candidate with candidate_adopt before preparing or cleaning the same lineage.",
                    }
                    raise
                if metadata.get("source_project") == source_project and metadata.get("branch") == branch:
                    return metadata
    except CandidateCloneError:
        raise
    except OSError as exc:
        raise _lineage_scan_failure("candidate lineage directory cannot be scanned") from exc
    return None



def _safe_claimant_details(claimant: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    project_id = claimant.get("project_id")
    if isinstance(project_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", project_id):
        safe["existing_project_id"] = project_id
    base_sha = claimant.get("base_sha")
    if isinstance(base_sha, str) and re.fullmatch(r"[0-9a-f]{40}", base_sha):
        safe["existing_base_sha"] = base_sha
    head = claimant.get("head")
    if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head):
        safe["existing_head"] = head
    return safe


def _emit_phase(
    on_phase: Callable[[str], None] | None,
    phase: str,
    *,
    cancel_event: threading.Event | None = None,
    registered: bool = False,
) -> None:
    if on_phase is not None:
        on_phase(phase)
    if registered:
        # Registration is the point of no return: once we reach this
        # phase the candidate must be registered and its receipt
        # returned, even if cancellation was requested meanwhile.
        return
    if cancel_event is not None and cancel_event.is_set():
        raise _fail(
            "CANCELLED",
            "candidate preparation was cancelled before registration",
            details={"phase": phase},
        )


def _prepare_candidate_locked(
    *,
    workspace_root: Path,
    source_root: Path,
    project: str,
    branch: str,
    base_ref: str | None,
    requested_ref: str,
    base_sha: str,
    local_has_base: bool,
    config_dir: Path,
    journal_root: Path,
    on_phase: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> CandidateCloneReceipt:
    project_id = _project_id(project, branch, base_sha)
    candidate_root = _candidate_clones_root(workspace_root) / project_id
    relative_root = candidate_root.relative_to(workspace_root).as_posix()
    try:
        candidate_stat = candidate_root.lstat()
    except FileNotFoundError:
        candidate_stat = None
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone path cannot be inspected safely",
            retryable=True,
        ) from exc
    recovered = candidate_stat is not None
    _emit_phase(on_phase, "fetching", cancel_event=cancel_event)

    if candidate_stat is not None:
        if stat.S_ISLNK(candidate_stat.st_mode) or not stat.S_ISDIR(candidate_stat.st_mode):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone path exists but is not a safe git worktree",
                retryable=False,
            )
        git_dir = candidate_root / ".git"
        try:
            git_stat = git_dir.lstat()
        except OSError:
            git_stat = None
        if (
            git_stat is None
            or stat.S_ISLNK(git_stat.st_mode)
            or not stat.S_ISDIR(git_stat.st_mode)
        ):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone git directory is missing or unsafe",
                retryable=False,
            )
        dirty, status_sha, status_entries = _status_state(candidate_root)
        current_branch = _run_git(
            candidate_root,
            ["rev-parse", "--abbrev-ref", "HEAD"],
            operation="read candidate branch",
        )
        current_head = _run_git(
            candidate_root,
            ["rev-parse", "HEAD"],
            operation="read candidate head",
        ).lower()
        if dirty or current_branch != branch or current_head != base_sha:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone already exists with different git state",
                retryable=True,
                details={
                    "project_id": project_id,
                    "branch": current_branch,
                    "head": current_head,
                    "dirty": dirty,
                    "status_sha256": status_sha,
                    "status_entries": status_entries,
                },
            )
    else:
        claimant = _find_lineage_claimant(
            workspace_root,
            source_project=project,
            branch=branch,
            exclude_project_id=project_id,
            source_root=source_root,
        )
        if claimant is not None:
            details: dict[str, Any] = {
                "branch": branch,
                "requested_base_sha": base_sha,
            }
            details.update(_safe_claimant_details(claimant))
            raise _fail(
                "CANDIDATE_LINEAGE_EXISTS",
                "a candidate clone already exists for this source project and branch",
                retryable=False,
                details=details,
            )

        candidate_root.parent.mkdir(parents=True, exist_ok=True)
        _emit_phase(on_phase, "cloning", cancel_event=cancel_event)
        # The previous predictable .<project>.tmp path may be somebody else's
        # unfinished worktree. Never delete it to make room for a new clone.
        try:
            tmp = Path(
                tempfile.mkdtemp(
                    prefix=f".{candidate_root.name}.tmp-",
                    dir=str(candidate_root.parent),
                )
            )
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate staging directory could not be created",
                retryable=True,
            ) from exc
        # Pin the newly created directory open until cleanup is finished.
        # An inode can be immediately reused after unlink, so a bare lstat
        # before deletion is not sufficient proof of directory ownership.
        try:
            owned_tmp_fd = os.open(
                tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate staging directory could not be inspected",
                retryable=True,
            ) from exc
        owned_tmp_stat = os.fstat(owned_tmp_fd)
        try:
            # Preserve Git-clone 0755 traversal semantics for read-only verifiers
            # while applying permissions to the pinned object, not its pathname.
            os.fchmod(owned_tmp_fd, 0o755)
            if local_has_base:
                try:
                    clone_registered_commit_via_bundle(
                        source_root=source_root,
                        expected_sha=base_sha,
                        destination=tmp,
                        timeout=120,
                    )
                except RegisteredSourceCloneError as exc:
                    if exc.phase == "create_bundle":
                        # A readable ref can still point into an inaccessible
                        # local object pack. Never chmod/fetch into the source
                        # checkout: rebuild the exact commit from the trusted
                        # remote inside private scratch storage instead.
                        try:
                            with tempfile.TemporaryDirectory(
                                prefix=".candidate-remote-",
                                dir=str(candidate_root.parent),
                            ) as scratch_raw:
                                remote_publication = materialize_trusted_remote_bundle(
                                    source_root,
                                    base_sha,
                                    Path(scratch_raw) / "source.bundle",
                                )
                                _run_git(
                                    candidate_root.parent,
                                    [
                                        "clone",
                                        "--no-checkout",
                                        remote_publication.path,
                                        str(tmp),
                                    ],
                                    timeout=120,
                                    operation="clone trusted remote bundle after local failure",
                                )
                        except ManagedSourceBundleError as remote_exc:
                            raise _fail(
                                "SOURCE_REPO_STALE",
                                "local source bundle failed and the exact trusted remote base is unavailable",
                                retryable=True,
                                details={
                                    "base_ref": requested_ref,
                                    "base_sha": base_sha,
                                    "local_phase": exc.phase,
                                    **_source_failure_details(remote_exc),
                                },
                            ) from remote_exc
                    else:
                        raise _fail(
                            "SOURCE_REPO_OWNERSHIP_BLOCKED"
                            if exc.phase in {"source_trust", "resolve_source", "resolve_source_objects"}
                            else "TOOL_EXECUTION_FAILED",
                            "source repository could not be materialized through the trusted bundle bridge",
                            retryable=exc.retryable,
                            details={
                                "operation": "clone source repository",
                                "phase": exc.phase,
                                "exit_code": exc.exit_code,
                            },
                        ) from exc
            else:
                with contextlib.ExitStack() as source_guard:
                    try:
                        source_guard.enter_context(managed_source_admission(project, create=True))
                        publication = ensure_managed_source_bundle(project, base_sha)
                    except ManagedSourceBundleError as exc:
                        raise _fail(
                            "SOURCE_REPO_STALE",
                            "trusted remote base exists but cannot be materialized",
                            retryable=True,
                            details={
                                "base_ref": requested_ref,
                                "base_sha": base_sha,
                                **_source_failure_details(exc),
                            },
                        ) from exc
                    except ValueError as exc:
                        raise _fail(
                            "SOURCE_REPO_STALE",
                            "trusted remote base exists but cannot be materialized",
                            retryable=False,
                            details={
                                "base_ref": requested_ref,
                                "base_sha": base_sha,
                                "source_cause": "invalid_source_metadata",
                            },
                        ) from exc
                    if publication is None:
                        try:
                            with tempfile.TemporaryDirectory(
                                prefix=".candidate-remote-",
                                dir=str(candidate_root.parent),
                            ) as scratch_raw:
                                remote_publication = materialize_trusted_remote_bundle(
                                    source_root,
                                    base_sha,
                                    Path(scratch_raw) / "source.bundle",
                                )
                                _run_git(
                                    candidate_root.parent,
                                    [
                                        "clone",
                                        "--no-checkout",
                                        remote_publication.path,
                                        str(tmp),
                                    ],
                                    timeout=120,
                                    operation="clone trusted remote bundle",
                                )
                        except ManagedSourceBundleError as exc:
                            raise _fail(
                                "SOURCE_REPO_STALE",
                                "trusted remote base exists but cannot be materialized",
                                retryable=True,
                                details={
                                    "base_ref": requested_ref,
                                    "base_sha": base_sha,
                                    **_source_failure_details(exc),
                                },
                            ) from exc
                    else:
                        _run_git(
                            candidate_root.parent,
                            ["clone", "--no-checkout", publication.path, str(tmp)],
                            timeout=120,
                            operation="clone managed source bundle",
                        )
            _emit_phase(on_phase, "checking-out", cancel_event=cancel_event)
            _run_git(
                tmp,
                ["checkout", "-B", branch, base_sha],
                operation="checkout candidate branch",
            )
            _run_git(
                tmp,
                ["config", "user.name", _DEFAULT_GIT_NAME],
                operation="configure candidate git user.name",
            )
            _run_git(
                tmp,
                ["config", "user.email", _DEFAULT_GIT_EMAIL],
                operation="configure candidate git user.email",
            )
            tmp.replace(candidate_root)
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            # Only remove the exact directory created by this invocation.
            # An unrelated replacement or symlink must never be traversed.
            try:
                current_tmp_stat = tmp.lstat()
            except OSError:
                pass
            else:
                if (
                    stat.S_ISDIR(current_tmp_stat.st_mode)
                    and current_tmp_stat.st_dev == owned_tmp_stat.st_dev
                    and current_tmp_stat.st_ino == owned_tmp_stat.st_ino
                ):
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        # An interrupted external writer may not have reached
                        # its normal teardown. Only empty staging is safe to
                        # remove here; rmdir refuses nonempty trees atomically.
                        try:
                            tmp.rmdir()
                        except OSError:
                            pass
                    else:
                        shutil.rmtree(tmp, ignore_errors=True)
            raise
        finally:
            os.close(owned_tmp_fd)

    _emit_phase(on_phase, "registering", cancel_event=cancel_event, registered=True)
    registered, registry_hash = _register_candidate(
        config_dir=config_dir,
        journal_root=journal_root,
        project_id=project_id,
        root=relative_root,
        source_project=project,
    )
    # Registration is durable: a cancellation arriving only now must not
    # roll it back. The caller still receives the receipt; async callers
    # distinguish this case via their own cancellation state.
    head = _run_git(
        candidate_root,
        ["rev-parse", "HEAD"],
        operation="read prepared candidate head",
    ).lower()
    dirty, status_sha, status_entries = _status_state(candidate_root)
    metadata = {
        "version": 1,
        "project_id": project_id,
        "source_project": project,
        "branch": branch,
        "base_ref": base_ref or "HEAD",
        "base_sha": base_sha,
        "head": head,
        "root": relative_root,
        "registry_hash": registry_hash,
        "status_sha256": status_sha,
        "status_entries": status_entries,
    }
    # Record only an origin observed during creation. Never manufacture this
    # provenance when recovering a legacy clone from its current Git config.
    if not recovered:
        metadata["clone_origin"] = _run_git(
            candidate_root,
            ["remote", "get-url", "origin"],
            operation="record candidate clone origin",
        )
    else:
        previous_metadata = _read_metadata(candidate_root)
        if any(
            previous_metadata.get(key) != metadata[key]
            for key in ("version", "project_id", "source_project", "branch", "base_sha", "head", "root")
        ):
            raise _fail("WORKSPACE_CONTENDED", "recovered candidate creation identity does not match")
        if "clone_origin" in previous_metadata:
            metadata["clone_origin"] = previous_metadata["clone_origin"]
    _write_metadata(_metadata_path(candidate_root), metadata)
    return CandidateCloneReceipt(
        project_id=project_id,
        source_project=project,
        branch=branch,
        base_ref=base_ref or "HEAD",
        base_sha=base_sha,
        head=head,
        root=".",
        recovered=recovered,
        registered=registered,
        clean=not dirty,
        git_identity={"user.name": _DEFAULT_GIT_NAME, "user.email": _DEFAULT_GIT_EMAIL},
        recovery_policy=(
            "Clone is durable under the workspace registry root and is unique per exact source "
            "project and feature branch. Exact-base recovery is idempotent; a different base for "
            "an existing lineage fails closed until that lineage is explicitly reconciled."
        ),
    )


def prepare_candidate_clone(
    project: str,
    branch: str,
    base_ref: str | None = None,
    *,
    config_dir: Path,
    journal_root: Path,
    on_phase: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> CandidateCloneReceipt:
    """Create or recover one durable writeable clone and register it as a project.

    ``on_phase`` (when given) is called with each preparation phase in
    order: ``resolving``, ``fetching``, ``cloning``, ``checking-out``,
    ``registering``. ``cancel_event`` is honoured at phase boundaries:
    cancellation before ``registering`` raises a ``CANCELLED`` error and
    leaves no registry entry (partial staging is removed by the existing
    inode-pinned cleanup). Cancellation at or after ``registering`` does
    not raise: registration is the point of no return, so the receipt is
    returned and the registered candidate is kept; async callers map a
    late cancel to their own ``cancelled_after_registration`` status
    (this function never raises ``CANCELLED_AFTER_REGISTRATION``).
    Both default to the previous synchronous behaviour.
    """
    if not isinstance(project, str) or not project.strip():
        raise _fail("INVALID_INPUT", "project must be a non-empty string")
    project = project.strip()
    branch = _validate_branch(branch)
    base_ref = _validate_ref(base_ref)
    _emit_phase(on_phase, "resolving", cancel_event=cancel_event)
    config_dir = config_dir.resolve()
    journal_root = journal_root.resolve()
    workspace_root = _workspace_root(config_dir)
    source_root = _source_root(config_dir, project, workspace_root=workspace_root)
    if not _is_under_any_root(source_root, _registry_root_allowlist(config_dir)):
        raise _fail("POLICY_DENIED", "source project root is outside configured registry roots")

    requested_ref = base_ref or "HEAD"
    resolved_base_ref = base_ref
    remote_probe: RemoteRefProbe | None = None
    if base_ref is None and _source_has_configured_remote(source_root):
        default_probe = _probe_remote_default_head(source_root)
        if (
            default_probe.status is not RemoteRefStatus.FOUND
            or default_probe.branch is None
            or default_probe.sha is None
        ):
            raise _fail(
                "SOURCE_REMOTE_STATE_UNKNOWN",
                "trusted remote default branch state is unknown; refusing local HEAD fallback",
                retryable=True,
                details={
                    "base_ref": "HEAD",
                    "remote_status": default_probe.status.value,
                    "recovery_action": "refresh_or_restore_trusted_remote_access",
                },
            )
        resolved_base_ref = default_probe.branch
        requested_ref = default_probe.branch
        remote_probe = RemoteRefProbe(RemoteRefStatus.FOUND, default_probe.sha)
    elif base_ref is not None:
        remote_probe = _probe_remote_ref(
            source_root, _remote_tracking_target(requested_ref) or requested_ref
        )

    if (
        _remote_tracking_target(requested_ref) is not None
        and remote_probe is not None
        and remote_probe.status is RemoteRefStatus.ABSENT
    ):
        raise _fail(
            "SOURCE_REF_NOT_AVAILABLE",
            "trusted remote tracking target is absent; refusing stale local ref fallback",
            retryable=False,
            details={"base_ref": requested_ref},
        )
    local_sha = _local_commit_or_none(source_root, requested_ref)
    remote_sha = (
        remote_probe.sha
        if remote_probe is not None and remote_probe.status is RemoteRefStatus.FOUND
        else None
    )
    exact_local_ref = bool(
        base_ref
        and re.fullmatch(r"[0-9a-fA-F]{40}", requested_ref)
        and local_sha == requested_ref.lower()
    )
    if (
        base_ref
        and remote_probe is not None
        and remote_probe.status is RemoteRefStatus.UNKNOWN
        and not exact_local_ref
        and (
            _remote_tracking_target(requested_ref) is not None
            or _source_has_configured_remote(source_root)
        )
    ):
        raise _fail(
            "SOURCE_REMOTE_STATE_UNKNOWN",
            "trusted remote state is unknown; refusing local base-ref fallback",
            retryable=True,
            details={
                "base_ref": requested_ref,
                "remote_status": remote_probe.status.value,
                "recovery_action": "refresh_or_restore_trusted_remote_access",
            },
        )
    if base_ref and remote_sha is None and local_sha is None:
        raise _fail(
            "SOURCE_REF_NOT_AVAILABLE",
            "base ref is unavailable in both trusted remote and local source",
            retryable=True,
            details={"base_ref": requested_ref},
        )
    base_sha = remote_sha or local_sha
    if base_sha is None:
        raise _fail(
            "SOURCE_REPO_STALE",
            "source repository cannot resolve the requested base commit",
            retryable=True,
            details={"base_ref": requested_ref},
        )
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise _fail("SOURCE_REF_NOT_AVAILABLE", "base ref did not resolve to a commit")
    try:
        source_is_shallow = _source_is_shallow(source_root)
    except ManagedSourceBundleError as exc:
        ownership_error = _source_ownership_error(
            operation="inspect source repository completeness",
            exc=exc,
            source_root=source_root,
        )
        if ownership_error is not None:
            raise ownership_error from exc
        raise _fail(
            "SOURCE_REPO_STALE",
            "source repository completeness could not be inspected",
            retryable=True,
            details={
                "base_ref": requested_ref,
                "base_sha": base_sha,
                "source_cause": classify_source_failure_message(str(exc)).value,
            },
        ) from exc
    local_has_base = (
        _local_commit_or_none(source_root, base_sha) == base_sha
        and not source_is_shallow
    )
    # Retention must not observe the gap between cloning and publishing the
    # durable creation record. The inner bundle reader may take a nested
    # shared admission on the same inode.
    try:
        with managed_source_admission(project, create=True):
            with _lineage_lock(workspace_root, project, branch):
                return _prepare_candidate_locked(
                    workspace_root=workspace_root,
                    source_root=source_root,
                    project=project,
                    branch=branch,
                    base_ref=resolved_base_ref,
                    requested_ref=requested_ref,
                    base_sha=base_sha,
                    local_has_base=local_has_base,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    on_phase=on_phase,
                    cancel_event=cancel_event,
                )
    except ManagedSourceBundleError as exc:
        raise _fail("SOURCE_REPO_STALE", "managed source admission unavailable", retryable=True) from exc


def _resolve_git_dependency_path(raw: str, *, relative_to: Path) -> Path | None:
    value = raw.strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = relative_to / path
    try:
        return path.resolve(strict=False)
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate dependency path cannot be resolved safely",
            retryable=True,
        ) from exc


def _inbound_candidate_dependencies(
    candidates_root: Path,
    candidate_root: Path,
) -> list[dict[str, Any]]:
    """Check inbound Git dependencies with bounded parallel origin reads.

    Git still resolves every origin with its full configuration semantics.
    Only independent reads overlap; all results are joined before returning,
    and cleanup retains its existing locks and repeated dependency scans.
    """
    try:
        with ThreadPoolExecutor(
            max_workers=_CANDIDATE_DEPENDENCY_SCAN_WORKERS,
            thread_name_prefix="candidate-origin",
        ) as origin_pool:
            return _scan_inbound_candidate_dependencies(candidates_root, candidate_root, origin_pool)
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate dependency scan could not complete",
            retryable=True,
        ) from exc


def _scan_inbound_candidate_dependencies(
    candidates_root: Path,
    candidate_root: Path,
    origin_pool: ThreadPoolExecutor,
) -> list[dict[str, Any]]:
    """Return sibling candidate clones that still depend on ``candidate_root``.

    Historical candidates may have been cloned with ``--shared`` or directly
    from another candidate. Deleting that source can make the dependant lose
    objects even when the source itself is clean and remotely preserved. Scan
    the concrete Git dependency seams we have observed: linked-worktree gitdir,
    object alternates, and a local sibling origin.
    """
    try:
        target_root = candidate_root.resolve(strict=True)
        target_objects = (target_root / ".git" / "objects").resolve(strict=True)
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate dependency target cannot be inspected safely",
            retryable=True,
        ) from exc

    dependency_sets: dict[str, set[str]] = {}
    origin_checks: list[tuple[set[str], Future[Path | None]]] = []
    try:
        entries = list(os.scandir(candidates_root))
    except OSError as exc:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate dependency directory cannot be scanned",
            retryable=True,
        ) from exc

    for entry in entries:
        if entry.name in {_LINEAGE_LOCKS_DIRNAME, candidate_root.name}:
            continue
        if not entry.name.startswith("candidate-"):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate dependency entry is unsafe",
                    retryable=True,
                    details={"dependent_project_id": entry.name},
                )
        except OSError as exc:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate dependency entry cannot be inspected",
                retryable=True,
                details={"dependent_project_id": entry.name},
            ) from exc

        dependant = Path(entry.path)
        git_path = dependant / ".git"
        try:
            git_stat = git_path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate dependency git metadata cannot be inspected",
                retryable=True,
                details={"dependent_project_id": entry.name},
            ) from exc

        dependency_types: set[str] = set()
        if stat.S_ISREG(git_stat.st_mode):
            try:
                raw_gitdir = git_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate dependency git metadata cannot be read",
                    retryable=True,
                    details={"dependent_project_id": entry.name},
                ) from exc
            if len(raw_gitdir) > 4096:
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate dependency git metadata is unexpectedly large",
                    retryable=True,
                    details={"dependent_project_id": entry.name},
                )
            prefix = "gitdir:"
            if not raw_gitdir.lower().startswith(prefix):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate dependency gitfile is malformed",
                    retryable=True,
                    details={"dependent_project_id": entry.name},
                )
            linked = _resolve_git_dependency_path(
                raw_gitdir[len(prefix) :],
                relative_to=dependant,
            )
            if linked is not None and (linked == target_root or target_root in linked.parents):
                dependency_types.add("worktree_gitdir")
        elif stat.S_ISDIR(git_stat.st_mode) and not stat.S_ISLNK(git_stat.st_mode):
            alternates = git_path / "objects" / "info" / "alternates"
            try:
                alternate_stat = alternates.lstat()
            except FileNotFoundError:
                alternate_stat = None
            except OSError as exc:
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate dependency alternates cannot be inspected",
                    retryable=True,
                    details={"dependent_project_id": entry.name},
                ) from exc
            if alternate_stat is not None:
                if stat.S_ISLNK(alternate_stat.st_mode) or not stat.S_ISREG(alternate_stat.st_mode):
                    raise _fail(
                        "WORKSPACE_CONTENDED",
                        "candidate dependency alternates metadata is unsafe",
                        retryable=True,
                        details={"dependent_project_id": entry.name},
                    )
                try:
                    alternate_lines = alternates.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeError) as exc:
                    raise _fail(
                        "WORKSPACE_CONTENDED",
                        "candidate dependency alternates cannot be read",
                        retryable=True,
                        details={"dependent_project_id": entry.name},
                    ) from exc
                for line in alternate_lines:
                    alternate = _resolve_git_dependency_path(
                        line,
                        relative_to=git_path / "objects",
                    )
                    if alternate is not None and (
                        alternate == target_objects or target_objects in alternate.parents
                    ):
                        dependency_types.add("alternates")
                        break

            origin_checks.append(
                (
                    dependency_types,
                    origin_pool.submit(_legacy_local_origin, dependant),
                )
            )
        else:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate dependency git metadata is unsafe",
                retryable=True,
                details={"dependent_project_id": entry.name},
            )

        dependency_sets[entry.name] = dependency_types

    # Do not permit removal until every scheduled Git lookup has completed.
    # The caller's executor context also joins outstanding work if a lookup
    # raises, so an incomplete dependency scan never becomes an empty result.
    for dependency_types, check in origin_checks:
        local_origin = check.result()
        if local_origin is not None:
            try:
                if local_origin.resolve(strict=True) == target_root:
                    dependency_types.add("local_origin")
            except OSError:
                pass

    return [
        {
            "dependent_project_id": project_id,
            "dependency_types": sorted(dependency_types),
        }
        for project_id, dependency_types in sorted(dependency_sets.items())
        if dependency_types
    ]


def _require_no_inbound_candidate_dependencies(
    candidates_root: Path,
    candidate_root: Path,
) -> None:
    dependencies = _inbound_candidate_dependencies(candidates_root, candidate_root)
    if dependencies:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate cleanup is blocked by inbound Git dependencies",
            retryable=False,
            details={
                "dependent_candidates": dependencies,
                "recovery_action": "make_dependants_self_contained_then_retry_cleanup",
            },
        )


@dataclass(frozen=True)
class CandidateAdoptionReceipt:
    project_id: str
    source_project: str
    branch: str
    head: str
    already_adopted: bool
    lineage_reconstructed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "source_project": self.source_project,
            "branch": self.branch,
            "head": self.head,
            "already_adopted": self.already_adopted,
            "lineage_reconstructed": self.lineage_reconstructed,
        }


@dataclass(frozen=True)
class CandidateReconciliationReceipt:
    project_id: str
    source_project: str
    branch: str
    head: str
    # Compatibility field: reconciliation intentionally accepts stale v1 only
    # and rejects v2, so successful receipts always report False.
    already_reconciled: bool
    reconciled_from_metadata_version: int
    conflicting_metadata_keys: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "source_project": self.source_project,
            "branch": self.branch,
            "head": self.head,
            "already_reconciled": self.already_reconciled,
            "reconciled_from_metadata_version": self.reconciled_from_metadata_version,
            "conflicting_metadata_keys": list(self.conflicting_metadata_keys),
        }


@dataclass(frozen=True)
class IdentityProof:
    source_project: str
    branch: str
    head_sha: str
    candidate_dir_name: str
    managed_bundle: bool = False


def _validate_full_sha(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", value.strip()):
        raise _fail("INVALID_INPUT", f"{field} must be a full commit SHA")
    return value.strip().lower()


def _require_delivered_bundle_local_history(
    root: Path, *, branch: str, head: str,
) -> None:
    """Refuse to discard unknown local history after bundle lineage recovery."""
    _require_complete_history(root)
    refs = _equivalent_git(
        root, ["for-each-ref", "--format=%(refname) %(objectname)"],
        "inspect delivered bundle refs",
    ).splitlines()
    expected = f"refs/heads/{branch} {head}"
    if expected not in refs or len(refs) > 128:
        raise _fail("WORKSPACE_CONTENDED", "bundle candidate refs are unproven")
    for line in refs:
        if line == expected:
            continue
        ref, sep, sha = line.partition(" ")
        if not sep or not ref.startswith("refs/remotes/origin/") or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise _fail("WORKSPACE_CONTENDED", "bundle candidate has extra Git refs")
        _equivalent_git(root, ["merge-base", "--is-ancestor", sha, head], "prove bundle tracking history")
    if _equivalent_git(root, ["ls-files", "--others", "--ignored", "--exclude-standard"],
                       "inspect bundle candidate ignored files"):
        raise _fail("WORKSPACE_CONTENDED", "bundle candidate has ignored files")
    if _run_git(
        root, ["--no-replace-objects", "-c", "core.commitGraph=false",
               "fsck", "--full", "--no-reflogs", "--unreachable"],
        timeout=60, operation="inspect delivered bundle unreachable Git objects",
    ).strip():
        raise _fail("WORKSPACE_CONTENDED", "bundle candidate contains unreachable Git objects")


def _require_managed_bundle_marker(
    root: Path, *, project: str, branch: str, head: str,
) -> None:
    """Bind the legacy origin marker without opening or trusting bundle bytes."""
    from examples.mcp_server.agent_paths import managed_source_bundle_path

    names = _run_git(root, ["remote"], operation="inspect bundle remotes").splitlines()
    fetch = _run_git(root, ["remote", "get-url", "--all", "origin"],
                     operation="inspect bundle origin").splitlines()
    push = _run_git(root, ["remote", "get-url", "--push", "--all", "origin"],
                    operation="inspect bundle push origin").splitlines()
    if names != ["origin"] or len(fetch) != 1 or push != fetch:
        raise _fail("POLICY_DENIED", "bundle candidate remote identity is ambiguous")
    origin = fetch[0]
    match = re.fullmatch(r"([0-9a-f]{40})[.]bundle", Path(origin).name)
    if match is None:
        raise _fail("POLICY_DENIED", "bundle candidate origin is unproven")
    base = match.group(1)
    if (
        origin != managed_source_bundle_path(project, base)
        or _project_id(project, branch, base) != root.name
    ):
        raise _fail("POLICY_DENIED", "bundle candidate origin or identity does not match")
    _require_delivered_bundle_local_history(root, branch=branch, head=head)
    _equivalent_git(root, ["merge-base", "--is-ancestor", base, head], "prove bundle base ancestry")


def _candidate_metadata_conflicts(
    metadata: dict[str, Any], *, expected: dict[str, str],
) -> list[str]:
    conflicts: list[str] = []
    for key, value in expected.items():
        if metadata.get(key) != value:
            conflicts.append(key)
    return conflicts


_RECONCILE_METADATA_MAX_BYTES = 64 * 1024
_RECONCILE_METADATA_MAX_DEPTH = 8
_RECONCILE_METADATA_MAX_NODES = 256
_RECONCILE_METADATA_MAX_ITEMS = 64
_RECONCILE_METADATA_MAX_STRING = 4096
_RECONCILE_METADATA_MAX_KEY = 128
_RECONCILE_METADATA_MAX_INT = 2**53


def _reject_non_json_constant(value: str) -> Any:
    raise ValueError(f"non-JSON constant in metadata: {value}")


def _validate_bounded_json_safe(value: Any, *, depth: int, budget: list[int]) -> None:
    budget[0] += 1
    if (
        budget[0] > _RECONCILE_METADATA_MAX_NODES
        or depth > _RECONCILE_METADATA_MAX_DEPTH
    ):
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata is not bounded JSON-safe data",
            details={"recovery_action": "manual_review_required"},
        )
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) > _RECONCILE_METADATA_MAX_STRING:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is not bounded JSON-safe data",
                details={"recovery_action": "manual_review_required"},
            )
        return
    if isinstance(value, int):
        if abs(value) > _RECONCILE_METADATA_MAX_INT:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is not bounded JSON-safe data",
                details={"recovery_action": "manual_review_required"},
            )
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is not bounded JSON-safe data",
                details={"recovery_action": "manual_review_required"},
            )
        return
    if isinstance(value, list):
        if len(value) > _RECONCILE_METADATA_MAX_ITEMS:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is not bounded JSON-safe data",
                details={"recovery_action": "manual_review_required"},
            )
        for item in value:
            _validate_bounded_json_safe(item, depth=depth + 1, budget=budget)
        return
    if isinstance(value, dict):
        if len(value) > _RECONCILE_METADATA_MAX_ITEMS:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is not bounded JSON-safe data",
                details={"recovery_action": "manual_review_required"},
            )
        for key, item in value.items():
            if (
                not isinstance(key, str)
                or not key
                or len(key) > _RECONCILE_METADATA_MAX_KEY
            ):
                raise _fail(
                    "WORKSPACE_CONTENDED",
                    "candidate clone metadata is not bounded JSON-safe data",
                    details={"recovery_action": "manual_review_required"},
                )
            _validate_bounded_json_safe(key, depth=depth + 1, budget=budget)
            _validate_bounded_json_safe(item, depth=depth + 1, budget=budget)
        return
    raise _fail(
        "WORKSPACE_CONTENDED",
        "candidate clone metadata is not bounded JSON-safe data",
        details={"recovery_action": "manual_review_required"},
    )


def _read_bounded_reconcile_metadata(metadata_path: Path) -> dict[str, Any]:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    try:
        # Pin the .git directory itself, then open the metadata relative to
        # that descriptor. This rejects both a metadata symlink and a .git
        # directory swap to a symlink between the caller's path checks.
        git_dir_fd = os.open(metadata_path.parent, os.O_RDONLY | directory_flag | nofollow | cloexec)
    except OSError as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid") from exc
    try:
        descriptor = os.open(metadata_path.name, os.O_RDONLY | nofollow | cloexec, dir_fd=git_dir_fd)
    except OSError as exc:
        os.close(git_dir_fd)
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid") from exc
    try:
        metadata_stat = os.fstat(descriptor)
        if not stat.S_ISREG(metadata_stat.st_mode):
            raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unsafe")
        if not 0 < metadata_stat.st_size <= _RECONCILE_METADATA_MAX_BYTES:
            raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid")
        chunks: list[bytes] = []
        remaining = _RECONCILE_METADATA_MAX_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 8192))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > _RECONCILE_METADATA_MAX_BYTES:
            raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid")
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_json_constant)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid") from exc
    finally:
        os.close(descriptor)
        os.close(git_dir_fd)
    if not isinstance(data, dict):
        raise _fail("WORKSPACE_CONTENDED", "candidate clone metadata is unavailable or invalid")
    _validate_bounded_json_safe(data, depth=0, budget=[0])
    return data


def _metadata_branch(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if _validate_branch(value) == value else None
    except CandidateCloneError:
        return None


def _metadata_full_sha(value: Any) -> str | None:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{40}", value) is None:
        return None
    return value


def _metadata_project(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    return value


def _metadata_root(value: Any) -> str | None:
    if not isinstance(value, str) or not value.startswith(f"{_CANDIDATE_CLONES_DIRNAME}/"):
        return None
    candidate_id = value.removeprefix(f"{_CANDIDATE_CLONES_DIRNAME}/")
    if not _PROJECT_ID_RE.fullmatch(candidate_id):
        return None
    return value


def _sanitized_v1_metadata_for_audit(
    metadata: dict[str, Any], *, expected_project_id: str, expected_root: str,
) -> dict[str, Any]:
    """Bounded, validated v1 summary for audit; never raw paths or unknown strings."""
    source = _metadata_project(metadata.get("source_project"))
    branch = _metadata_branch(metadata.get("branch"))
    base_sha = _metadata_full_sha(metadata.get("base_sha"))
    head = _metadata_full_sha(metadata.get("head"))
    root = metadata.get("root")
    project_id = metadata.get("project_id")
    return {
        "version": 1,
        "project_id_matches_expected": project_id == expected_project_id,
        "source_project": source,
        "branch": branch,
        "base_sha": base_sha,
        "head": head,
        "root_matches_expected": root == expected_root,
        "deterministic_id_matches": (
            isinstance(source, str)
            and isinstance(branch, str)
            and isinstance(base_sha, str)
            and _project_id(source, branch, base_sha) == expected_project_id
        ),
    }


def summarize_candidate_lineage_for_reconcile(
    project_id: str,
    *,
    config_dir: Path,
    expected_source_project: str,
) -> dict[str, Any]:
    """Return a bounded sanitized metadata summary for audit; no raw paths/secrets."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _fail("INVALID_INPUT", "project_id has an invalid format")
    if not isinstance(expected_source_project, str) or not expected_source_project.strip():
        raise _fail("INVALID_INPUT", "expected_source_project must be non-empty")
    config_dir = config_dir.resolve()
    workspace_root = _workspace_root(config_dir)
    candidate_root = _candidate_clones_root(workspace_root) / project_id
    expected_registry_root = f".mcp-candidate-clones/{project_id}"
    _validate_candidate_root(candidate_root, candidate_root.parent)
    _reject_symlinked_git_dir(candidate_root)
    metadata_path = _metadata_path(candidate_root)
    if not (metadata_path.exists() or metadata_path.is_symlink()):
        return {"metadata_present": False}
    metadata = _read_bounded_reconcile_metadata(metadata_path)
    version = metadata.get("version")
    if type(version) is int and version == 1:
        summary = _sanitized_v1_metadata_for_audit(
            metadata, expected_project_id=project_id, expected_root=expected_registry_root,
        )
        if summary["source_project"] != expected_source_project:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata conflicts with the requested source project",
                details={"recovery_action": "manual_review_required"},
            )
        summary["metadata_present"] = True
        summary["metadata_version"] = 1
        return summary
    if type(version) is int and version == 2:
        prior = metadata.get("reconciled_creation_metadata")
        prior_summary = (
            _sanitized_v1_metadata_for_audit(prior, expected_project_id=project_id, expected_root=expected_registry_root)
            if isinstance(prior, dict) and type(prior.get("version")) is int and prior["version"] == 1
            else None
        )
        return {
            "metadata_present": True,
            "metadata_version": 2,
            "lineage_reconstructed": metadata.get("lineage_reconstructed") is True,
            "has_reconciled_creation_metadata": prior_summary is not None,
            "reconciled_creation_metadata": prior_summary,
        }
    return {
        "metadata_present": True,
        "metadata_version": version if type(version) is int else "invalid",
    }


def _reconcile_candidate_metadata_locked(
    *,
    metadata_path: Path,
    project_id: str,
    expected_source_project: str,
    expected_branch: str,
    expected_head_sha: str,
    expected_registry_root: str,
) -> tuple[bool, int, tuple[str, ...]]:
    metadata = _read_bounded_reconcile_metadata(metadata_path)
    version = metadata.get("version")
    expected = {
        "project_id": project_id,
        "source_project": expected_source_project,
        "branch": expected_branch,
        "head": expected_head_sha,
        "root": expected_registry_root,
    }
    if type(version) is int and version == 2:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata version is unsupported for reconciliation",
            details={"metadata_version": 2, "recovery_action": "manual_review_required"},
        )
    if type(version) is not int or version != 1:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata version is unsupported for reconciliation",
            details={"metadata_version": version if type(version) is int else "invalid", "recovery_action": "manual_review_required"},
        )

    conflicts = _candidate_metadata_conflicts(metadata, expected=expected)
    immutable_conflicts = [key for key in conflicts if key in {"project_id", "source_project", "root"}]
    mutable_conflicts = [key for key in conflicts if key in {"branch", "head"}]
    if immutable_conflicts or any(key not in {"branch", "head"} for key in conflicts):
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata conflicts with proven identity",
            details={
                "metadata_version": 1,
                "conflicting_metadata_keys": sorted(conflicts),
                "recovery_action": "manual_review_required",
            },
        )
    if not mutable_conflicts:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata is not a stale v1 lineage record",
            details={"metadata_version": 1, "conflicting_metadata_keys": [], "recovery_action": "manual_review_required"},
        )

    source = _metadata_project(metadata.get("source_project"))
    branch = _metadata_branch(metadata.get("branch"))
    base_sha = _metadata_full_sha(metadata.get("base_sha"))
    root = _metadata_root(metadata.get("root"))
    if source is None or branch is None or base_sha is None or root is None:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata conflicts with proven identity",
            details={
                "metadata_version": 1,
                "conflicting_metadata_keys": sorted(conflicts),
                "recovery_action": "manual_review_required",
            },
        )
    if _project_id(source, branch, base_sha) != project_id:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata conflicts with proven identity",
            details={
                "metadata_version": 1,
                "conflicting_metadata_keys": sorted(set(conflicts + ["project_id"])),
                "recovery_action": "manual_review_required",
            },
        )
    # Deterministic lineage id is immutable for the original creation claim.
    # Reconciliation may only refresh mutable branch/head facts.
    if source != expected_source_project or root != expected_registry_root:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata conflicts with proven identity",
            details={
                "metadata_version": 1,
                "conflicting_metadata_keys": sorted(set(conflicts + ["source_project", "root"])),
                "recovery_action": "manual_review_required",
            },
        )

    preserved_prior = copy.deepcopy(metadata)
    _write_metadata(
        metadata_path,
        {
            "version": 2,
            "project_id": project_id,
            "source_project": expected_source_project,
            "branch": expected_branch,
            "head": expected_head_sha,
            "root": expected_registry_root,
            "lineage_reconstructed": True,
            "historical_provenance": {"kind": "unknown", "base_ref": None, "base_sha": None},
            "reconciled_from_version": 1,
            "reconciled_conflicting_keys": sorted(mutable_conflicts),
            "reconciled_creation_metadata": preserved_prior,
        },
    )
    return False, 1, tuple(sorted(mutable_conflicts))


def _prove_candidate_identity_locked(
    *,
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    workspace_root: Path,
    source_root: Path,
    config_dir: Path,
    reference_guard: Callable[[], None],
    bundle_delivery_guard: Callable[[], None] | None = None,
    allow_stale_v1_reconcile: bool = False,
) -> IdentityProof:
    candidates_root = _candidate_clones_root(workspace_root)
    candidate_root = candidates_root / project_id
    root_identity = _validate_candidate_root(candidate_root, candidates_root)
    _reject_symlinked_git_dir(candidate_root)
    try:
        _source_username, source_url, _source_token = _resolve_trusted_remote(source_root)
    except ManagedSourceBundleError as exc:
        raise _fail("CHECK_FAILED", "trusted source repository identity could not be resolved", retryable=True) from exc
    candidate_url = _legacy_trusted_remote(candidate_root)
    managed_bundle = candidate_url is None and callable(bundle_delivery_guard)
    if candidate_url != source_url and not managed_bundle:
        raise _fail(
            "POLICY_DENIED",
            "legacy candidate repository identity does not match the requested source project",
            retryable=False,
        )
    dirty, _status_sha, _status_entries = _status_state(candidate_root)
    current_branch = _run_git(
        candidate_root,
        ["rev-parse", "--abbrev-ref", "HEAD"],
        operation="read legacy candidate branch",
    )
    current_head = _run_git(
        candidate_root,
        ["rev-parse", "HEAD"],
        operation="read legacy candidate head",
    ).lower()
    if current_branch == "HEAD":
        raise _fail("WORKSPACE_CONTENDED", "legacy candidate is detached; adoption requires an exact branch")
    if dirty or current_branch != expected_branch or current_head != expected_head_sha:
        raise _fail(
            "WORKSPACE_CONTENDED",
            "legacy candidate git state does not match adoption expectations",
            details={"branch": current_branch, "head": current_head, "dirty": dirty},
        )
    if _candidate_has_active_evidence(candidate_root):
        raise _fail("WORKSPACE_CONTENDED", "legacy candidate still has active task or delivery evidence")
    metadata_path = _metadata_path(candidate_root)
    if metadata_path.exists() or metadata_path.is_symlink():
        metadata = _read_bounded_reconcile_metadata(metadata_path)
        expected_registry_root = f".mcp-candidate-clones/{project_id}"
        conflicts = _candidate_metadata_conflicts(
            metadata,
            expected={
                "project_id": project_id,
                "source_project": expected_source_project,
                "branch": expected_branch,
                "head": expected_head_sha,
                "root": expected_registry_root,
            },
        )
        if conflicts and not allow_stale_v1_reconcile:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata conflicts with proven identity",
                details={
                    "conflicting_metadata_keys": sorted(conflicts),
                    "metadata_version": metadata.get("version") if type(metadata.get("version")) is int else "invalid",
                    "recovery_action": "candidate_reconcile_lineage",
                },
            )
        if conflicts and allow_stale_v1_reconcile:
            # Reconciliation rechecks the full proof and performs its own
            # strict v1-only mutation checks under the same lock.
            pass
    if managed_bundle:
        if not _registry_has_candidate(config_dir, project_id, expected_root=f".mcp-candidate-clones/{project_id}"):
            raise _fail("POLICY_DENIED", "bundle candidate registration is unproven")
        _require_tracked_files_match_head(candidate_root)
        _require_managed_bundle_marker(
            candidate_root, project=expected_source_project,
            branch=expected_branch, head=expected_head_sha,
        )
        _enforce_delivery_guard(bundle_delivery_guard)
        # Reobserve after the remote proof; never accept an open or changed worktree.
        if (
            _validate_candidate_root(candidate_root, candidates_root) != root_identity
            or _status_state(candidate_root)[0]
            or _equivalent_git(candidate_root, ["rev-parse", "--abbrev-ref", "HEAD"],
                               "recheck bundle branch") != expected_branch
            or _equivalent_git(candidate_root, ["rev-parse", "HEAD"],
                               "recheck bundle HEAD") != expected_head_sha
            or _candidate_has_active_evidence(candidate_root)
        ):
            raise _fail("WORKSPACE_CONTENDED", "bundle candidate changed during adoption")
        _require_tracked_files_match_head(candidate_root)
        _require_managed_bundle_marker(
            candidate_root, project=expected_source_project,
            branch=expected_branch, head=expected_head_sha,
        )
    _enforce_reference_guard(reference_guard)
    return IdentityProof(
        source_project=expected_source_project,
        branch=expected_branch,
        head_sha=expected_head_sha,
        candidate_dir_name=project_id,
        managed_bundle=managed_bundle,
    )


def adopt_candidate_lineage(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    *,
    config_dir: Path,
    journal_root: Path,
    reference_guard: Callable[[], None],
    bundle_delivery_guard: Callable[[], None] | None = None,
) -> CandidateAdoptionReceipt:
    """Adopt one proven same-repository legacy candidate without deleting or registering it."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _fail("INVALID_INPUT", "project_id has an invalid format")
    expected_head_sha = _validate_full_sha(expected_head_sha, field="expected_head_sha")
    expected_branch = _validate_branch(expected_branch)
    if not isinstance(expected_source_project, str) or not expected_source_project.strip():
        raise _fail("INVALID_INPUT", "expected_source_project must be non-empty")
    expected_source_project = expected_source_project.strip()
    if not callable(reference_guard):
        raise _fail("INVALID_INPUT", "reference_guard must be callable and is required")
    config_dir = config_dir.resolve()
    journal_root = journal_root.resolve()
    workspace_root = _workspace_root(config_dir)
    source_root = _source_root(config_dir, expected_source_project, workspace_root=workspace_root)
    candidate_root = _candidate_clones_root(workspace_root) / project_id
    expected_registry_root = f".mcp-candidate-clones/{project_id}"
    tombstone_path, _tombstone_id = _cleanup_tombstone_path(journal_root, project_id)
    with (
        _lineage_lock(workspace_root, expected_source_project, expected_branch),
        project_registry_mutation_lock(journal_root),
    ):
        if _read_cleanup_tombstone(tombstone_path) is not None:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate cleanup transaction already exists; adoption is not allowed",
                retryable=False,
                details={"project_id": project_id, "recovery_action": "resume_candidate_cleanup"},
            )
        proof = _prove_candidate_identity_locked(
            project_id=project_id,
            expected_head_sha=expected_head_sha,
            expected_branch=expected_branch,
            expected_source_project=expected_source_project,
            workspace_root=workspace_root,
            source_root=source_root,
            config_dir=config_dir,
            reference_guard=reference_guard,
            bundle_delivery_guard=bundle_delivery_guard,
        )
        metadata_path = _metadata_path(candidate_root)
        if metadata_path.exists() or metadata_path.is_symlink():
            return CandidateAdoptionReceipt(
                project_id=project_id,
                source_project=proof.source_project,
                branch=proof.branch,
                head=proof.head_sha,
                already_adopted=True,
                lineage_reconstructed=bool(_read_metadata(candidate_root).get("lineage_reconstructed")),
            )
        metadata = {
            "version": 2,
            "project_id": project_id,
            "source_project": expected_source_project,
            "branch": expected_branch,
            "head": expected_head_sha,
            "root": expected_registry_root,
            "lineage_reconstructed": True,
            "historical_provenance": {"kind": "unknown", "base_ref": None, "base_sha": None},
        }
        if proof.managed_bundle:
            metadata["recovery_mode"] = "delivered_managed_bundle"
        _write_metadata(metadata_path, metadata)
        return CandidateAdoptionReceipt(
            project_id=project_id,
            source_project=proof.source_project,
            branch=proof.branch,
            head=proof.head_sha,
            already_adopted=False,
            lineage_reconstructed=True,
        )


def reconcile_candidate_lineage(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    *,
    config_dir: Path,
    journal_root: Path,
    reference_guard: Callable[[], None],
) -> CandidateReconciliationReceipt:
    """Reconcile stale mutable v1 lineage facts after proving the current candidate."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _fail("INVALID_INPUT", "project_id has an invalid format")
    expected_head_sha = _validate_full_sha(expected_head_sha, field="expected_head_sha")
    expected_branch = _validate_branch(expected_branch)
    if not isinstance(expected_source_project, str) or not expected_source_project.strip():
        raise _fail("INVALID_INPUT", "expected_source_project must be non-empty")
    expected_source_project = expected_source_project.strip()
    if not callable(reference_guard):
        raise _fail("INVALID_INPUT", "reference_guard must be callable and is required")
    config_dir = config_dir.resolve()
    journal_root = journal_root.resolve()
    workspace_root = _workspace_root(config_dir)
    source_root = _source_root(config_dir, expected_source_project, workspace_root=workspace_root)
    candidate_root = _candidate_clones_root(workspace_root) / project_id
    expected_registry_root = f".mcp-candidate-clones/{project_id}"
    tombstone_path, _tombstone_id = _cleanup_tombstone_path(journal_root, project_id)
    with (
        _lineage_lock(workspace_root, expected_source_project, expected_branch),
        project_registry_mutation_lock(journal_root),
    ):
        if _read_cleanup_tombstone(tombstone_path) is not None:
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate cleanup transaction already exists; reconciliation is not allowed",
                retryable=False,
                details={"project_id": project_id, "recovery_action": "resume_candidate_cleanup"},
            )
        proof = _prove_candidate_identity_locked(
            project_id=project_id,
            expected_head_sha=expected_head_sha,
            expected_branch=expected_branch,
            expected_source_project=expected_source_project,
            workspace_root=workspace_root,
            source_root=source_root,
            config_dir=config_dir,
            reference_guard=reference_guard,
            allow_stale_v1_reconcile=True,
        )
        metadata_path = _metadata_path(candidate_root)
        if not (metadata_path.exists() or metadata_path.is_symlink()):
            raise _fail(
                "WORKSPACE_CONTENDED",
                "candidate clone metadata is missing; adoption is required before reconciliation",
                retryable=False,
                details={"recovery_action": "candidate_adopt"},
            )
        # Re-prove exact current branch/HEAD immediately before mutation.
        _validate_candidate_root(candidate_root, _candidate_clones_root(workspace_root))
        if (
            _equivalent_git(candidate_root, ["rev-parse", "--abbrev-ref", "HEAD"], "recheck candidate branch") != expected_branch
            or _equivalent_git(candidate_root, ["rev-parse", "HEAD"], "recheck candidate HEAD") != expected_head_sha
            or _status_state(candidate_root)[0]
            or _candidate_has_active_evidence(candidate_root)
        ):
            raise _fail("WORKSPACE_CONTENDED", "legacy candidate git state changed during reconciliation")
        already_reconciled, from_version, conflicts = _reconcile_candidate_metadata_locked(
            metadata_path=metadata_path,
            project_id=project_id,
            expected_source_project=expected_source_project,
            expected_branch=expected_branch,
            expected_head_sha=expected_head_sha,
            expected_registry_root=expected_registry_root,
        )
        return CandidateReconciliationReceipt(
            project_id=project_id,
            source_project=proof.source_project,
            branch=proof.branch,
            head=proof.head_sha,
            already_reconciled=already_reconciled,
            reconciled_from_metadata_version=from_version,
            conflicting_metadata_keys=conflicts,
        )


def _verify_archived_legacy_prepared_cleanup(
    *,
    tombstone_path: Path,
    tombstone_id: str,
    project_id: str,
    source_project: str,
    expected_sha256: str,
    required: dict[str, Any],
) -> dict[str, Any]:
    """Prove a completed journal-only archival without modifying any source data.

    Caller holds the source lineage and registry locks and has already verified
    the exact legacy root and registered git-source identity.
    """
    original = {**required, "preserved_ref": None}
    canonical = (json.dumps(original, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if hashlib.sha256(canonical).hexdigest() != expected_sha256:
        raise _fail("WORKSPACE_CONTENDED", "archived journal lease differs from expected identity")

    prefix = f"{tombstone_path.stem}.legacy-aborted-{expected_sha256[:12]}-"
    matched_name: str | None = None
    with _cleanup_journal_dir(tombstone_path, create=False) as journal_fd:
        if journal_fd is None:
            raise _fail("PROJECT_NOT_FOUND", "legacy cleanup journal archive is absent")
        try:
            with os.scandir(journal_fd) as entries:
                for examined, entry in enumerate(entries, start=1):
                    if examined > 5000:
                        raise _fail("WORKSPACE_CONTENDED", "legacy journal archive inventory is too large")
                    name = entry.name
                    if not name.startswith(prefix):
                        continue
                    suffix = name[len(prefix):]
                    if not re.fullmatch(r"[0-9a-f]{20}\.json", suffix):
                        continue
                    if matched_name is not None:
                        raise _fail("WORKSPACE_CONTENDED", "multiple matching legacy journal archives")
                    matched_name = name
        except OSError as exc:
            raise _fail("WORKSPACE_CONTENDED", "legacy journal archive inventory is unavailable") from exc
        if matched_name is None:
            raise _fail("PROJECT_NOT_FOUND", "matching legacy cleanup journal archive is absent")

        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        try:
            archive_fd = os.open(matched_name, flags, dir_fd=journal_fd)
        except OSError as exc:
            raise _fail("WORKSPACE_CONTENDED", "legacy journal archive is unsafe") from exc
        try:
            metadata = os.fstat(archive_fd)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_size != len(canonical)
            ):
                raise _fail("WORKSPACE_CONTENDED", "legacy journal archive identity is invalid")
            content = os.read(archive_fd, len(canonical) + 1)
            if content != canonical:
                raise _fail("WORKSPACE_CONTENDED", "legacy journal archive content differs")
        finally:
            os.close(archive_fd)
        try:
            current = os.stat(matched_name, dir_fd=journal_fd, follow_symlinks=False)
        except OSError as exc:
            raise _fail("WORKSPACE_CONTENDED", "legacy journal archive became unavailable") from exc
        if current.st_dev != metadata.st_dev or current.st_ino != metadata.st_ino:
            raise _fail("WORKSPACE_CONTENDED", "legacy journal archive inode changed")

    return {
        "project_id": project_id,
        "source_project": source_project,
        "tombstone_id": tombstone_id,
        "tombstone_sha256": expected_sha256,
        "outcome": "archived_verified",
        "active_journal_present": False,
        "archive_name": matched_name,
        "journal_removed": True,
        "registry_mutated": False,
        "legacy_files_mutated": False,
    }


def abort_legacy_prepared_cleanup(
    *,
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    expected_legacy_root: str,
    config_dir: Path,
    journal_root: Path,
    expected_tombstone_sha256: str | None = None,
    apply: bool = False,
    reason: str | None = None,
    reference_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Archive ONLY a stranded pre-CAS legacy cleanup journal, never source data.

    Inspection is read-only. An explicit hash lease, operator reason and audit
    guard are mandatory for the archival action. Other cleanup phases, managed
    candidates, changed registry identities and missing legacy roots fail closed.
    """
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _fail("INVALID_INPUT", "project_id has an invalid format")
    head = _validate_full_sha(expected_head_sha, field="expected_head_sha")
    branch = _validate_branch(expected_branch)
    if not isinstance(expected_source_project, str) or not expected_source_project.strip():
        raise _fail("INVALID_INPUT", "expected_source_project must be non-empty")
    source_project = expected_source_project.strip()
    if not isinstance(expected_legacy_root, str):
        raise _fail("INVALID_INPUT", "expected_legacy_root must be a safe relative path")
    root_parts = Path(expected_legacy_root).parts
    if (
        len(root_parts) < 2
        or root_parts[-2:] != (".candidates", project_id)
        or any(part in ("", ".", "..") for part in root_parts)
        or Path(expected_legacy_root).is_absolute()
        or "\\" in expected_legacy_root
    ):
        raise _fail("INVALID_INPUT", "expected_legacy_root must name one legacy .candidates project")
    if type(apply) is not bool:
        raise _fail("INVALID_INPUT", "apply must be boolean")
    if apply and (
        not isinstance(expected_tombstone_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_tombstone_sha256)
        or not isinstance(reason, str)
        or not (20 <= len(reason.strip()) <= 400)
        or not callable(reference_guard)
    ):
        raise _fail("INVALID_INPUT", "archival requires exact journal SHA, operator reason and audit guard")
    config_dir = config_dir.resolve()
    journal_root = journal_root.resolve()
    workspace_root = _workspace_root(config_dir)
    candidate_path = _candidate_clones_root(workspace_root) / project_id
    tombstone_path, tombstone_id = _cleanup_tombstone_path(journal_root, project_id)

    with _lineage_lock(workspace_root, source_project, branch):
        with project_registry_mutation_lock(journal_root):
            if candidate_path.exists() or candidate_path.is_symlink():
                raise _fail("WORKSPACE_CONTENDED", "managed candidate path exists; legacy abort refused")
            # Reject symlinked legacy paths, including any parent component.
            current = workspace_root
            for part in root_parts:
                current = current / part
                try:
                    metadata = current.lstat()
                except OSError as exc:
                    raise _fail("WORKSPACE_CONTENDED", "legacy source root unavailable") from exc
                if not stat.S_ISDIR(metadata.st_mode):
                    raise _fail("WORKSPACE_CONTENDED", "legacy source path is not a physical directory")
            seen = 0
            for store in _registry_store_paths(config_dir):
                if not store.exists():
                    continue
                try:
                    data = yaml.safe_load(store.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, yaml.YAMLError) as exc:
                    raise _fail("WORKSPACE_CONTENDED", "legacy registry cannot be verified") from exc
                if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
                    raise _fail("WORKSPACE_CONTENDED", "legacy registry is malformed")
                entry = data["projects"].get(project_id)
                if entry is not None:
                    seen += 1
                    if (
                        not isinstance(entry, dict)
                        or entry.get("root") != expected_legacy_root
                        or entry.get("type") != "git-source"
                        or entry.get("root_selector", "default") != "default"
                    ):
                        raise _fail("WORKSPACE_CONTENDED", "legacy registry identity differs from lease")
            if seen != 1:
                raise _fail("WORKSPACE_CONTENDED", "legacy registry entry must exist in exactly one store")

            required = {
                "version": 1,
                "project_id": project_id,
                "source_project": source_project,
                "branch": branch,
                "head": head,
                "registry_root": f".mcp-candidate-clones/{project_id}",
                "phase": "prepared",
            }
            tombstone = _read_cleanup_tombstone(tombstone_path)
            if tombstone is None:
                if not apply and expected_tombstone_sha256 is not None:
                    if not isinstance(expected_tombstone_sha256, str) or not re.fullmatch(
                        r"[0-9a-f]{64}", expected_tombstone_sha256,
                    ):
                        raise _fail("INVALID_INPUT", "expected_tombstone_sha256 must be a full SHA-256")
                    return _verify_archived_legacy_prepared_cleanup(
                        tombstone_path=tombstone_path,
                        tombstone_id=tombstone_id,
                        project_id=project_id,
                        source_project=source_project,
                        expected_sha256=expected_tombstone_sha256,
                        required=required,
                    )
                raise _fail("PROJECT_NOT_FOUND", "legacy cleanup journal is absent")
            if (
                set(tombstone) != set(required) | {"preserved_ref"}
                or tombstone.get("preserved_ref") is not None
                or any(tombstone.get(k) != v for k, v in required.items())
            ):
                raise _fail("WORKSPACE_CONTENDED", "legacy journal is not a pre-CAS prepared transaction")
            # The journal writer persists sorted, indented JSON with a trailing LF.
            canonical = (json.dumps(tombstone, indent=2, sort_keys=True) + "\n").encode("utf-8")
            digest = hashlib.sha256(canonical).hexdigest()
            receipt: dict[str, Any] = {
                "project_id": project_id,
                "source_project": source_project,
                "tombstone_id": tombstone_id,
                "tombstone_sha256": digest,
                "outcome": "eligible",
                "journal_removed": False,
                "registry_mutated": False,
                "legacy_files_mutated": False,
            }
            if not apply:
                return receipt
            if digest != expected_tombstone_sha256:
                raise _fail("WORKSPACE_CONTENDED", "legacy journal fingerprint changed")
            assert reference_guard is not None
            reference_guard()
            with _cleanup_journal_dir(tombstone_path, create=False) as journal_fd:
                if journal_fd is None:
                    raise _fail("WORKSPACE_CONTENDED", "legacy journal disappeared")
                flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                try:
                    fd = os.open(tombstone_path.name, flags, dir_fd=journal_fd)
                except OSError as exc:
                    raise _fail("WORKSPACE_CONTENDED", "legacy journal cannot be leased") from exc
                try:
                    meta = os.fstat(fd)
                    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size != len(canonical):
                        raise _fail("WORKSPACE_CONTENDED", "legacy journal inode changed")
                    raw = os.read(fd, len(canonical) + 1)
                    if raw != canonical:
                        raise _fail("WORKSPACE_CONTENDED", "legacy journal contents changed")
                finally:
                    os.close(fd)
                last = os.stat(tombstone_path.name, dir_fd=journal_fd, follow_symlinks=False)
                if last.st_dev != meta.st_dev or last.st_ino != meta.st_ino:
                    raise _fail("WORKSPACE_CONTENDED", "legacy journal inode changed")
                # A unique audit archive, same directory and filesystem: no delete
                # of the legacy Git source, its registry entry, or journal evidence.
                archived_name = f"{tombstone_path.stem}.legacy-aborted-{digest[:12]}-{secrets.token_hex(10)}.json"
                try:
                    os.rename(tombstone_path.name, archived_name, src_dir_fd=journal_fd, dst_dir_fd=journal_fd)
                    os.fsync(journal_fd)
                except OSError as exc:
                    raise _fail("TOOL_EXECUTION_FAILED", "legacy journal archival failed", retryable=True) from exc
            receipt["outcome"] = "archived"
            receipt["journal_removed"] = True
            receipt["archive_name"] = archived_name
            return receipt


def candidate_cleanup(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    preserved_ref: str | None,
    *,
    config_dir: Path,
    journal_root: Path,
    reference_guard: Callable[[], None],
    delivery_guard: Callable[[], None] | None = None,
    abandon_unmodified: bool = False,
    equivalent_merge: dict[str, str] | None = None,
    tree_equivalent: dict[str, str] | None = None,
    retired_preservation_observer: Callable[[dict[str, str]], None] | None = None,
) -> CandidateCleanupReceipt:
    """Remove one exactly identified, safely preserved or delivered candidate clone.

    The injected ``reference_guard`` is REQUIRED and fail-closed: there is no
    permissive default, so this core cannot be called unguarded. It is invoked
    before the registry unregister and again immediately before the destructive
    filesystem removal; it must raise whenever an active/open reference (open
    PR, external task-job-delivery refs, etc.) still needs the clone.

    Cleanup holds the same source-project+branch lineage lock used by
    ``prepare_candidate_clone`` across remote identity checks, the registry CAS
    unregister, and the filesystem delete.
    """
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _fail("INVALID_INPUT", "project_id has an invalid format")
    if not isinstance(expected_head_sha, str) or not re.fullmatch(
        r"[0-9a-fA-F]{40}", expected_head_sha.strip()
    ):
        raise _fail("INVALID_INPUT", "expected_head_sha must be a full commit SHA")
    expected_head_sha = expected_head_sha.strip().lower()
    expected_branch = _validate_branch(expected_branch)
    if not isinstance(expected_source_project, str) or not expected_source_project.strip():
        raise _fail("INVALID_INPUT", "expected_source_project must be non-empty")
    expected_source_project = expected_source_project.strip()
    validated_preserved_ref = _validate_ref(preserved_ref)
    if validated_preserved_ref is not None and not validated_preserved_ref.startswith("archive/candidate-"):
        raise _fail(
            "INVALID_INPUT",
            "preserved_ref must be an explicit archive/candidate-* remote branch",
        )
    preserved_ref = validated_preserved_ref
    if type(abandon_unmodified) is not bool:
        raise _fail("INVALID_INPUT", "abandon_unmodified must be boolean")
    equivalent_merge = validate_equivalent_merge(equivalent_merge)
    if equivalent_merge is not None and (abandon_unmodified or preserved_ref is not None or delivery_guard is not None):
        raise _fail("INVALID_INPUT", "equivalent_merge cannot be combined with other cleanup modes")
    tree_equivalent = validate_tree_equivalent(tree_equivalent)
    if tree_equivalent is not None and (
        abandon_unmodified or equivalent_merge is not None
        or preserved_ref is not None or delivery_guard is not None
    ):
        raise _fail("INVALID_INPUT", "tree_equivalent cannot be combined with other cleanup modes")
    discard = abandon_unmodified or equivalent_merge is not None or tree_equivalent is not None
    if abandon_unmodified and (preserved_ref is not None or delivery_guard is not None):
        raise _fail("INVALID_INPUT", "unmodified abandonment cannot use preservation or delivery evidence")
    if preserved_ref is None and not discard and not callable(delivery_guard):
        raise _fail(
            "INVALID_INPUT",
            "preserved_ref or a fail-closed delivery_guard is required",
        )
    if preserved_ref is not None and delivery_guard is not None:
        raise _fail("INVALID_INPUT", "delivery_guard cannot be combined with preserved_ref")
    if not callable(reference_guard):
        raise _fail("INVALID_INPUT", "reference_guard must be callable and is required")

    config_dir = config_dir.resolve()
    journal_root = journal_root.resolve()
    workspace_root = _workspace_root(config_dir)
    source_root = _source_root(config_dir, expected_source_project, workspace_root=workspace_root)
    candidates_root = _candidate_clones_root(workspace_root)
    candidate_root = candidates_root / project_id
    expected_registry_root = f".mcp-candidate-clones/{project_id}"
    tombstone_path, tombstone_id = _cleanup_tombstone_path(journal_root, project_id)
    expected_identity = {
        "version": 1,
        "project_id": project_id,
        "source_project": expected_source_project,
        "branch": expected_branch,
        "head": expected_head_sha,
        "preserved_ref": preserved_ref,
        "registry_root": expected_registry_root,
    }
    if abandon_unmodified:
        expected_identity["abandon_unmodified"] = True
    if equivalent_merge is not None:
        expected_identity["equivalent_merge"] = equivalent_merge
    if tree_equivalent is not None:
        expected_identity["tree_equivalent"] = tree_equivalent

    with _lineage_lock(workspace_root, expected_source_project, expected_branch):
        with project_registry_mutation_lock(journal_root):
            # Bind a first-use lock marker only to an exact registered or
            # already journaled candidate. Untrusted IDs cannot create roots.
            registered = _registry_has_candidate(
                config_dir, project_id, expected_root=expected_registry_root,
            )
            candidate_present = candidate_root.exists() or candidate_root.is_symlink()
            allow_marker = False
            if candidate_present:
                root_dev, root_ino = _validate_candidate_root(candidate_root, candidates_root)
                if registered:
                    allow_marker = True
                else:
                    pending = _read_cleanup_tombstone(tombstone_path)
                    allow_marker = (
                        pending is not None
                        and pending.get("phase") in {"prepared", "registry_removed"}
                        and pending.get("root_dev") == root_dev
                        and pending.get("root_ino") == root_ino
                        and all(pending.get(key) == value for key, value in expected_identity.items())
                    )
            # Use the same persistent inode as all verifier execution paths.
            with terminal_verifier_lease(
                candidate_root, create_if_missing=allow_marker,
            ) as verifier_lease:
                if verifier_lease.state == "busy":
                    raise _fail(
                        "WORKSPACE_CONTENDED",
                        "candidate verifier still owns its environment",
                        retryable=True,
                        details={"failure_class": "verifier_busy"},
                    )
                if candidate_present and allow_marker and verifier_lease.state == "deferred_unsafe":
                    raise _fail(
                        "WORKSPACE_CONTENDED",
                        "candidate verifier lease is unavailable",
                        retryable=True,
                        details={"failure_class": "verifier_lease_unavailable"},
                    )
                receipt = _cleanup_candidate_locked(
                    project_id=project_id,
                    expected_head_sha=expected_head_sha,
                    expected_branch=expected_branch,
                    expected_source_project=expected_source_project,
                    preserved_ref=preserved_ref,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    source_root=source_root,
                    candidates_root=candidates_root,
                    candidate_root=candidate_root,
                    expected_registry_root=expected_registry_root,
                    expected_identity=expected_identity,
                    tombstone_path=tombstone_path,
                    tombstone_id=tombstone_id,
                    reference_guard=reference_guard,
                    delivery_guard=delivery_guard,
                    abandon_unmodified=abandon_unmodified,
                    equivalent_merge=equivalent_merge,
                    tree_equivalent=tree_equivalent,
                    retired_preservation_observer=retired_preservation_observer,
                )
                receipt = replace(
                    receipt, equivalent_merge=equivalent_merge, tree_equivalent=tree_equivalent,
                )
                # The completed source tombstone is also the durable pending
                # reclaim record. Publish that state before touching caches.
                # Legacy completed tombstones without this field are pending,
                # never proof that cache removal happened.
                pending_saved = _record_verifier_cleanup(
                    tombstone_path, expected_identity, {"state": "pending", "removed_trees": 0},
                )
                if not pending_saved:
                    return replace(
                        receipt, verifier_cache_cleanup={"state": "deferred_journal", "removed_trees": 0},
                        verifier_cache_receipt_persisted=False,
                    )
                # A missing root at admission may have appeared while the
                # source transaction ran. Reobserve under lineage/registry locks.
                if verifier_lease.state == "absent":
                    with terminal_verifier_lease(
                        candidate_root, create_if_missing=False,
                    ) as late_lease:
                        cache_receipt = late_lease.reclaim(candidate_root)
                else:
                    cache_receipt = verifier_lease.reclaim(candidate_root)
                persisted = _record_verifier_cleanup(tombstone_path, expected_identity, cache_receipt)
                return replace(
                    receipt, verifier_cache_cleanup=cache_receipt,
                    verifier_cache_receipt_persisted=persisted,
                )


def _record_verifier_cleanup(
    path: Path, expected_identity: dict[str, Any], outcome: dict[str, int | str],
) -> bool:
    """Persist cache progress under the existing lineage/registry/lease locks.

    Never weaken or replace source delivery evidence. A failed outcome write
    leaves pending (or an unobservable journal), requiring guarded reconciliation.
    No cache outcome, including reclaimed, is authority for a future deletion.
    """
    try:
        record = _read_cleanup_tombstone(path)
        if (
            record is None or record.get("phase") != "complete"
            or any(record.get(key) != value for key, value in expected_identity.items())
        ):
            return False
        if record.get("verifier_cache_cleanup") != outcome:
            _write_cleanup_tombstone(path, {**record, "verifier_cache_cleanup": outcome})
        return True
    except (CandidateCloneError, OSError):
        # The source transaction is complete. Never invite replay as though
        # source removal failed merely because cache bookkeeping failed.
        return False


def _cleanup_candidate_locked(
    *,
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    preserved_ref: str | None,
    config_dir: Path,
    journal_root: Path,
    source_root: Path,
    candidates_root: Path,
    candidate_root: Path,
    expected_registry_root: str,
    expected_identity: dict[str, Any],
    tombstone_path: Path,
    tombstone_id: str,
    reference_guard: Callable[[], None],
    delivery_guard: Callable[[], None] | None,
    abandon_unmodified: bool,
    equivalent_merge: dict[str, str] | None,
    tree_equivalent: dict[str, str] | None,
    retired_preservation_observer: Callable[[dict[str, str]], None] | None,
) -> CandidateCleanupReceipt:
    discard = abandon_unmodified or equivalent_merge is not None or tree_equivalent is not None

    def check_references() -> None:
        _require_no_managed_task_evidence(project_id)
        _enforce_reference_guard(reference_guard)
        # Reobserve after the potentially slow remote guard, including the
        # final removal boundary and completed-tombstone cache retry.
        _require_no_managed_task_evidence(project_id)

    tombstone = _read_cleanup_tombstone(tombstone_path)
    previous_completed: dict[str, Any] | None = None
    if tombstone is not None:
        phase_value = tombstone.get("phase")
        if phase_value not in {"prepared", "registry_removed", "complete"}:
            raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone phase is invalid")
        if phase_value == "complete" and (candidate_root.exists() or candidate_root.is_symlink()):
            current_directory = _validate_candidate_root(candidate_root, candidates_root)
            old_directory = (tombstone.get("root_dev"), tombstone.get("root_ino"))
            if current_directory != old_directory:
                # A completed lease belongs to the deleted directory, not a
                # subsequently restored clone at the same registered path.
                for key in ("version", "project_id", "source_project", "branch", "registry_root"):
                    if tombstone.get(key) != expected_identity[key]:
                        raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone identity mismatch")
                if (
                    type(old_directory[0]) is not int
                    or type(old_directory[1]) is not int
                    or old_directory[0] < 0
                    or old_directory[1] <= 0
                ):
                    raise _fail("WORKSPACE_CONTENDED", "completed cleanup directory identity is invalid")
                try:
                    registered = get_registry(config_dir / "projects.yaml").project_info(project_id)
                    registered_root = Path(registered["root"]).resolve(strict=True)
                    if registered.get("type") != "candidate-clone" or registered_root != candidate_root.resolve():
                        raise ValueError("candidate registry identity mismatch")
                except Exception as exc:
                    raise _fail(
                        "WORKSPACE_CONTENDED",
                        "recreated candidate must have an exact current registry identity",
                    ) from exc
                previous_completed = tombstone
                tombstone = None
        if tombstone is not None:
            if tombstone.get("equivalent_merge") != equivalent_merge:
                raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone identity mismatch")
            if tombstone.get("tree_equivalent") != tree_equivalent:
                raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone identity mismatch")
            for key, value in expected_identity.items():
                if tombstone.get(key) != value:
                    raise _fail("WORKSPACE_CONTENDED", "candidate cleanup tombstone identity mismatch")

    # This call runs under the existing registry mutation lock. Check the
    # exact registered type/root *before* any prepared tombstone is written,
    # including when the managed candidate directory does not exist.
    initial_registry_present = _registry_has_candidate(
        config_dir, project_id, expected_root=expected_registry_root,
    )

    retired_preservation = None
    if preserved_ref is not None:
        # Never use default-history substitution for an actual source
        # transaction, an unregistered surviving directory, or a new journal.
        if (
            retired_preservation_observer is not None
            and tombstone is not None and tombstone.get("phase") == "complete"
            and not initial_registry_present
            and not (candidate_root.exists() or candidate_root.is_symlink())
            and _probe_remote_ref(source_root, preserved_ref).status is RemoteRefStatus.ABSENT
        ):
            retired_preservation = _prove_retired_preservation(
                source_root, preserved_ref, expected_head_sha,
            )
            retired_preservation_observer(dict(retired_preservation))
        else:
            _require_preserved_head(
                source_root,
                preserved_ref,
                expected_head_sha,
                context="before existence check",
            )
    elif equivalent_merge is not None:
        _require_equivalent_merge_remote(source_root, equivalent_merge)
    elif tree_equivalent is not None:
        _require_tree_equivalent_remote(source_root, tree_equivalent)
    elif not discard:
        _enforce_delivery_guard(delivery_guard)
    if preserved_ref is not None or discard:
        _require_delivery_branch_absent(
            source_root,
            expected_branch,
            context="before existence check",
        )

    candidate_exists = candidate_root.exists() or candidate_root.is_symlink()
    phase = str(tombstone.get("phase")) if tombstone is not None else None
    if retired_preservation is not None and candidate_exists:
        raise _fail("WORKSPACE_CONTENDED", "candidate reappeared during retired preservation proof")
    if not candidate_exists:
        if (equivalent_merge is not None or tree_equivalent is not None) and tombstone is None:
            raise _fail("WORKSPACE_CONTENDED", "equivalent merge cleanup requires the original candidate or exact journal")
        registry_present = _registry_has_candidate(config_dir, project_id)
        if phase == "complete" and not registry_present:
            # A completed source transaction does not authorize a new cache
            # mutation. Refresh the reference and required audit guard before
            # retrying terminal verifier reclaim under the same locks.
            check_references()
            if retired_preservation is not None:
                assert preserved_ref is not None
                if _prove_retired_preservation(
                    source_root, preserved_ref, expected_head_sha,
                ) != retired_preservation:
                    raise _fail("WORKSPACE_CONTENDED", "retired preservation replay state changed")
                _require_delivery_branch_absent(
                    source_root, expected_branch, context="retired preservation replay",
                )
                _require_no_managed_task_evidence(project_id)
                if (
                    _registry_has_candidate(config_dir, project_id, expected_root=expected_registry_root)
                    or candidate_root.exists() or candidate_root.is_symlink()
                ):
                    raise _fail("WORKSPACE_CONTENDED", "retired preservation replay state changed")
            return CandidateCleanupReceipt(
                project_id=project_id,
                source_project=expected_source_project,
                branch=expected_branch,
                head=expected_head_sha,
                preserved_ref=preserved_ref,
                registry_removed=False,
                directory_removed=False,
                already_cleaned=True,
                tombstone_id=tombstone_id,
                retired_preservation=retired_preservation,
            )
        if retired_preservation is not None:
            raise _fail("WORKSPACE_CONTENDED", "retired preservation requires an absent registry entry")
        if tombstone is None and not registry_present:
            raise _fail("PROJECT_NOT_FOUND", "candidate clone does not exist")
        check_references()
        if tombstone is None:
            tombstone = {
                **expected_identity,
                "phase": "prepared",
            }
            _write_cleanup_tombstone(tombstone_path, tombstone)
        unregister_result = _unregister_candidate(
            config_dir=config_dir,
            journal_root=journal_root,
            project_id=project_id,
            root=expected_registry_root,
        )
        completed = dict(expected_identity)
        completed["phase"] = "complete"
        completed["verifier_cache_cleanup"] = {"state": "pending", "removed_trees": 0}
        _write_cleanup_tombstone(tombstone_path, completed)
        return CandidateCleanupReceipt(
            project_id=project_id,
            source_project=expected_source_project,
            branch=expected_branch,
            head=expected_head_sha,
            preserved_ref=preserved_ref,
            registry_removed=not unregister_result.already_absent,
            directory_removed=False,
            already_cleaned=unregister_result.already_absent,
            tombstone_id=tombstone_id,
        )

    root_dev, root_ino = _validate_candidate_root(candidate_root, candidates_root)
    if tombstone is not None:
        if tombstone.get("root_dev") != root_dev or tombstone.get("root_ino") != root_ino:
            raise _fail("WORKSPACE_CONTENDED", "candidate directory identity changed during cleanup")

    partial_cleanup_tail = _is_resumable_partial_cleanup_tail(
        candidate_root,
        config_dir=config_dir,
        project_id=project_id,
        phase=phase,
    )
    if not partial_cleanup_tail:
        _verify_candidate_clean(
            candidate_root,
            project_id=project_id,
            source_project=expected_source_project,
            branch=expected_branch,
            head_sha=expected_head_sha,
            expected_registry_root=expected_registry_root,
            allow_partial_unmodified_cleanup=(
                discard and phase == "registry_removed"
                and not _registry_has_candidate(config_dir, project_id)
            ),
        )
        _require_no_inbound_candidate_dependencies(candidates_root, candidate_root)
        if abandon_unmodified:
            _require_unmodified_abandonment(candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch)
        elif equivalent_merge is not None:
            _require_equivalent_merge(
                candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch, proof=equivalent_merge,
            )
        elif tree_equivalent is not None:
            _require_tree_equivalent(
                candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch, proof=tree_equivalent,
            )
    elif equivalent_merge is not None:
        from examples.mcp_server.candidate_orphan_finalize import _verify_subset

        _verify_subset(candidate_root, source_root, equivalent_merge["base_sha"])
    elif tree_equivalent is not None:
        from examples.mcp_server.candidate_orphan_finalize import _verify_subset

        _verify_subset(candidate_root, source_root, tree_equivalent["base_sha"])

    # An ignored root-owned build artifact can make shutil.rmtree fail AFTER
    # unregistering and deleting Git objects. Refuse before either mutation.
    _require_cleanup_tree_removable(candidate_root, expected_dev=root_dev)
    check_references()
    if tombstone is None:
        tombstone = {
            **expected_identity,
            "phase": "prepared",
            "root_dev": root_dev,
            "root_ino": root_ino,
        }
        if previous_completed is not None:
            # Preserve the completed transaction before publishing a new lease.
            # Both writes are durable; interruption between them is retry-safe.
            digest = hashlib.sha256(
                json.dumps(previous_completed, sort_keys=True).encode("utf-8")
            ).hexdigest()
            history = tombstone_path.with_name(f"{tombstone_path.stem}.completed-{digest}.json")
            existing_history = _read_cleanup_tombstone(history)
            if existing_history is None:
                _write_cleanup_tombstone(history, previous_completed)
            elif existing_history != previous_completed:
                raise _fail("WORKSPACE_CONTENDED", "completed cleanup history identity mismatch")
            tombstone["previous_completed_tombstone"] = history.name
        _write_cleanup_tombstone(tombstone_path, tombstone)

    unregister_result = _unregister_candidate(
        config_dir=config_dir,
        journal_root=journal_root,
        project_id=project_id,
        root=expected_registry_root,
    )
    tombstone = dict(tombstone)
    tombstone["phase"] = "registry_removed"
    _write_cleanup_tombstone(tombstone_path, tombstone)

    if candidate_root.exists() or candidate_root.is_symlink():
        current_dev, current_ino = _validate_candidate_root(candidate_root, candidates_root)
        if current_dev != root_dev or current_ino != root_ino:
            raise _fail("WORKSPACE_CONTENDED", "candidate directory identity changed during cleanup")
        if preserved_ref is not None:
            _require_preserved_head(
                source_root,
                preserved_ref,
                expected_head_sha,
                context="before filesystem removal",
            )
        elif equivalent_merge is not None:
            _require_equivalent_merge_remote(source_root, equivalent_merge)
        elif tree_equivalent is not None:
            _require_tree_equivalent_remote(source_root, tree_equivalent)
        elif not discard:
            _enforce_delivery_guard(delivery_guard)
        if preserved_ref is not None or discard:
            _require_delivery_branch_absent(
                source_root,
                expected_branch,
                context="before filesystem removal",
            )
        partial_cleanup_tail = _is_resumable_partial_cleanup_tail(
            candidate_root,
            config_dir=config_dir,
            project_id=project_id,
            phase=phase,
        )
        if not partial_cleanup_tail:
            _verify_candidate_clean(
                candidate_root,
                project_id=project_id,
                source_project=expected_source_project,
                branch=expected_branch,
                head_sha=expected_head_sha,
                expected_registry_root=expected_registry_root,
                allow_partial_unmodified_cleanup=(
                    discard and phase == "registry_removed"
                    and not _registry_has_candidate(config_dir, project_id)
                ),
            )
        check_references()
        if not partial_cleanup_tail:
            _require_no_inbound_candidate_dependencies(candidates_root, candidate_root)
            if abandon_unmodified:
                _require_unmodified_abandonment(candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch)
            elif equivalent_merge is not None:
                _require_equivalent_merge(
                    candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch, proof=equivalent_merge,
                )
            elif tree_equivalent is not None:
                _require_tree_equivalent(
                    candidate_root, expected_head_sha=expected_head_sha, expected_branch=expected_branch, proof=tree_equivalent,
                )
        elif equivalent_merge is not None:
            from examples.mcp_server.candidate_orphan_finalize import _verify_subset

            _verify_subset(candidate_root, source_root, equivalent_merge["base_sha"])
        elif tree_equivalent is not None:
            from examples.mcp_server.candidate_orphan_finalize import _verify_subset

            _verify_subset(candidate_root, source_root, tree_equivalent["base_sha"])
        # Recheck after unregister in case ownership or permissions changed.
        _require_cleanup_tree_removable(candidate_root, expected_dev=root_dev)
        try:
            shutil.rmtree(candidate_root)
        except OSError as exc:
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate directory removal did not complete",
                retryable=True,
            ) from exc
        if candidate_root.exists() or candidate_root.is_symlink():
            raise _fail(
                "TOOL_EXECUTION_FAILED",
                "candidate directory removal could not be verified",
                retryable=True,
            )
        directory_removed = True
    else:
        directory_removed = False

    tombstone["phase"] = "complete"
    tombstone["verifier_cache_cleanup"] = {"state": "pending", "removed_trees": 0}
    _write_cleanup_tombstone(tombstone_path, tombstone)
    return CandidateCleanupReceipt(
        project_id=project_id,
        source_project=expected_source_project,
        branch=expected_branch,
        head=expected_head_sha,
        preserved_ref=preserved_ref,
        registry_removed=not unregister_result.already_absent,
        directory_removed=directory_removed,
        already_cleaned=False,
        tombstone_id=tombstone_id,
    )


__all__ = [
    "CandidateAdoptionReceipt",
    "CandidateCleanupReceipt",
    "CandidateCloneError",
    "CandidateCloneReceipt",
    "IdentityProof",
    "adopt_candidate_lineage",
    "candidate_cleanup",
    "candidate_store_inventory",
    "prepare_candidate_clone",
]
