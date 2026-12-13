"""Trusted task-candidate materialization for agent Git delivery.

Agent workspaces are evidence producers, never Git delivery authorities.  A
candidate is materialized by the control plane from the immutable BASE_HEAD
and the supervisor-owned implementation diff only after the machine-readable
supervisor verdict is fully green.  The resulting commit remains in a
persistent, task-scoped staging repository under a control-plane-only candidate
root and is bound to an atomic receipt before any push can occur.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from examples.mcp_client_remote.fleet.shared import validate_repo_owner_or_name
from examples.mcp_server.agent_paths import project_state_key, task_dir
from examples.mcp_server.agent_sources import (
    ManagedSourceBundleError,
    ensure_managed_source_bundle,
    managed_source_admission,
)
from examples.mcp_server.agent_tasks import (
    gateway_terminal_evidence_unproven,
    validate_required_checks,
    validate_scope_contract,
    validate_task_id,
)
from examples.mcp_server.registered_source_clone import (
    RegisteredSourceCloneError,
    clone_registered_commit_via_bundle,
)

RECEIPT_VERSION = 1
CONTRACT_VERSION = 1
ATTEMPT_BINDING_VERSION = 1
VERIFIER_RECEIPT_SCHEMA_VERSION = 1
RECEIPT_FILENAME = "candidate-receipt.json"
CONTRACT_FILENAME = "delivery-contract.json"
ATTEMPT_BINDING_FILENAME = "attempt-binding.json"
TERMINAL_OBSERVATION_FILENAME = "terminal-observation.json"
STAGING_DIRNAME = "candidate-staging"
_CANDIDATE_ROOT_ENV = "MCP_TASK_CANDIDATE_ROOT"

_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ATTEMPT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_PROTECTED_BRANCHES = frozenset({"main", "master"})
_GATEWAY_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_GATEWAY_ACTIVE_STATUSES = frozenset({"pending", "processing", "running", "cancelling"})
_RUNNER_TERMINAL_STATUSES = frozenset(
    {
        "needs-review",
        "needs-review-warning",
        "blocked",
        "rate-limited",
        "resource-exhausted",
        "startup-timeout",
        "run-timeout",
        "failed",
        "completed",
        "cancelled",
    }
)


class CandidateError(RuntimeError):
    """A sanitized task-candidate failure safe to expose through MCP."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "POLICY_DENIED",
        retryable: bool = False,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.hint = hint
        self.details = details


def implementation_diff_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_sha1(value: Any, *, label: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _SHA1_RE.fullmatch(normalized):
        raise CandidateError(f"{label} must be a full 40-character lowercase Git SHA-1")
    return normalized


def _validate_sha256(value: Any, *, label: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise CandidateError(f"{label} must be a full 64-character lowercase SHA-256")
    return normalized


def _validate_branch(value: str) -> str:
    branch = value.strip()
    if (
        not branch
        or branch in _PROTECTED_BRANCHES
        or not _BRANCH_RE.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.endswith("/")
        or branch.startswith("-")
    ):
        raise CandidateError(f"invalid or protected destination branch: {branch!r}")
    return branch


def _task_state_root(project_root: str | Path, project: str, task_id: str) -> Path:
    validate_task_id(task_id)
    raw = Path(task_dir(project, task_id))
    if raw.is_absolute():
        state_root_raw = os.environ.get("MCP_AGENT_STATE_ROOT", "").strip()
        if not state_root_raw:
            raise CandidateError("absolute task state requires MCP_AGENT_STATE_ROOT")
        state_root = Path(state_root_raw)
        if not state_root.is_absolute() or state_root == Path("/"):
            raise CandidateError("MCP_AGENT_STATE_ROOT must be an absolute non-root path")
        task_path = raw
        trust_anchor = state_root
    else:
        trust_anchor = Path(project_root)
        task_path = trust_anchor / raw

    _assert_no_symlink_chain(trust_anchor, task_path)
    return task_path


def _assert_no_symlink_chain(anchor: Path, target: Path) -> None:
    """Fail closed if anchor/target ancestry contains a symlink or escapes."""
    anchor = anchor.absolute()
    target = target.absolute()
    try:
        relative = target.relative_to(anchor)
    except ValueError as exc:
        raise CandidateError("task candidate path escapes trusted state root") from exc

    current = anchor
    paths = [current]
    for part in relative.parts:
        current = current / part
        paths.append(current)
    for path in paths:
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CandidateError("cannot verify task candidate path ancestry") from exc
        if stat.S_ISLNK(mode):
            raise CandidateError("task candidate path ancestry contains a symlink")


def _read_regular(path: Path, *, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CandidateError(f"required candidate artifact is unavailable: {path.name}") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise CandidateError(f"candidate artifact is not a regular file: {path.name}")
        if metadata.st_size > max_bytes:
            raise CandidateError(f"candidate artifact is too large: {path.name}")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise CandidateError(f"candidate artifact is too large: {path.name}")
        return data
    finally:
        os.close(fd)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(_read_regular(path).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CandidateError(f"candidate artifact is not valid JSON: {path.name}") from exc
    if not isinstance(parsed, dict):
        raise CandidateError(f"candidate artifact must be a JSON object: {path.name}")
    return parsed


def _try_read_regular(path: Path, *, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
    try:
        return _read_regular(path, max_bytes=max_bytes)
    except CandidateError:
        return None


def _try_read_json(path: Path) -> dict[str, Any] | None:
    try:
        return _read_json(path)
    except CandidateError:
        return None


def _parse_agent_status_token(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.lower().startswith("status:"):
            return None
        parts = stripped.split(":", 1)[1].strip().split()
        return parts[0].lower() if parts else None
    return None


def _runner_terminal_verdict(task_path: Path) -> dict[str, Any] | None:
    """Return wrapper-owned terminal evidence when gateway job_result is ambiguous.

    This is not a replacement for isolated candidate verification. It only
    proves the generated runner reached its final heartbeat/status write, so
    materialization can proceed when the HTTP job-result plane is ambiguous.
    Scope, diff digest and required checks remain revalidated from scratch.
    """
    heartbeat = _try_read_json(task_path / "agent-heartbeat.json")
    if not heartbeat:
        return None
    if heartbeat.get("state") != "finished" or heartbeat.get("phase") != "final":
        return None
    exit_code = heartbeat.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return None

    status_raw = _try_read_regular(task_path / "agent-status.md", max_bytes=4096)
    if status_raw is None:
        return None
    try:
        status = _parse_agent_status_token(status_raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    if status not in _RUNNER_TERMINAL_STATUSES:
        return None
    return {
        "source": "runner_heartbeat",
        "status": status,
        "exit_code": exit_code,
        "heartbeat_state": "finished",
        "heartbeat_phase": "final",
    }


def _compile_scope_glob(pattern: str) -> re.Pattern[str]:
    normalized = pattern.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    parts = PurePosixPath(normalized).parts if normalized else ()
    if not normalized or normalized.startswith("/") or ".." in parts:
        raise CandidateError(f"invalid scope pattern: {pattern!r}")
    out = ["^"]
    index = 0
    while index < len(normalized):
        if normalized[index : index + 3] == "**/":
            out.append("(?:.*/)?")
            index += 3
        elif normalized[index : index + 2] == "**":
            out.append(".*")
            index += 2
        elif normalized[index] == "*":
            out.append("[^/]*")
            index += 1
        elif normalized[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(normalized[index]))
            index += 1
    out.append("$")
    return re.compile("".join(out))


def _json_string_list(value: Any, *, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise CandidateError(f"trusted delivery contract {label} must be an array of strings")
    return list(value)


def _validated_contract_lists(
    allowed_files: list[str], forbidden_files: list[str], required_checks: list[str]
) -> tuple[list[str], list[str], list[str]]:
    validate_scope_contract(allowed_files, forbidden_files)
    validate_required_checks(required_checks)
    allowed = [item.strip() for item in allowed_files]
    forbidden = [item.strip() for item in forbidden_files]
    checks = [item.strip() for item in required_checks]
    if any(not item for item in allowed + forbidden + checks):
        raise CandidateError("delivery contract entries must be non-empty strings")
    for pattern in allowed + forbidden:
        _compile_scope_glob(pattern)
    return allowed, forbidden, checks


def _load_evidence(project_root: str | Path, project: str, task_id: str) -> dict[str, Any]:
    td = _task_state_root(project_root, project, task_id)
    contract, binding = _load_trusted_task_state(project, task_id)
    base_head = _validate_sha1(
        _read_regular(td / "base-head.txt", max_bytes=256).decode("ascii").strip(),
        label="base_head",
    )
    if base_head != contract["base_ref"]:
        raise CandidateError("executor BASE_HEAD does not match immutable delivery contract")
    diff = _read_regular(td / "implementation-diff.patch")
    return {
        "task_dir": td,
        "base_head": base_head,
        "implementation_diff": diff,
        "implementation_diff_sha256": implementation_diff_sha256(diff),
        "attempt_id": binding["attempt_id"],
        "fingerprint": binding["fingerprint"],
        "job_id": binding["job_id"],
        "allowed_files": contract["allowed_files"],
        "forbidden_files": contract["forbidden_files"],
        "required_checks": contract["required_checks"],
        "delivery_contract_sha256": _delivery_contract_sha256(contract),
        "runner_terminal_verdict": _runner_terminal_verdict(td),
    }


@contextmanager
def _managed_source_bundle(project: str, base_head: str) -> Iterator[Path | None]:
    """Hold source admission until the consumer finishes its private clone."""
    with ExitStack() as stack:
        try:
            stack.enter_context(managed_source_admission(project, create=True))
            publication = ensure_managed_source_bundle(project, base_head)
        except (ManagedSourceBundleError, ValueError) as exc:
            raise CandidateError(
                "managed source bundle for candidate base_head is unavailable",
                code="SOURCE_UNAVAILABLE",
                retryable=True,
                hint="Confirm the trusted remote contains the exact base commit and maintenance is idle.",
            ) from exc
        yield Path(publication.path) if publication is not None else None


def _redact_git_stderr(stderr: str, cwd: Path) -> str:
    """Return bounded Git stderr safe for operator diagnostics.

    Git failures need phase-level context, but stderr can contain host paths.
    Keep enough text to diagnose the Git class while stripping common absolute
    filesystem paths and the exact working directory.
    """
    text = stderr.strip().replace(str(cwd), "[CWD]")
    text = re.sub(r"(?<!['\"\w])/(?:media|root|app|home|tmp|var|etc|opt|usr|mnt|data)\S*", "[PATH]", text)
    return text[:1024]


def _candidate_git_error(
    *,
    subcommand: str,
    cwd: Path,
    returncode: int | None,
    stderr: str = "",
    did_timeout: bool = False,
) -> CandidateError:
    details: dict[str, Any] = {
        "phase": subcommand,
        "command_class": f"git {subcommand}",
    }
    if returncode is not None:
        details["returncode"] = returncode
    redacted_stderr = _redact_git_stderr(stderr, cwd)
    if redacted_stderr:
        details["stderr_tail"] = redacted_stderr
    if did_timeout:
        details["timeout_seconds"] = 60
    return CandidateError(
        f"candidate Git {subcommand} operation {'timed out' if did_timeout else 'failed'}",
        code="GIT_OPERATION_FAILED",
        retryable=did_timeout,
        hint="Inspect error.details.phase, command_class, returncode, and stderr_tail before retrying materialization.",
        details=details,
    )


def _run_git(cwd: Path, args: list[str], *, env: dict[str, str] | None = None) -> str:
    subcommand = args[0] if args else "git"
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise _candidate_git_error(
            subcommand=subcommand,
            cwd=cwd,
            returncode=None,
            stderr=str(exc.stderr or ""),
            did_timeout=True,
        ) from exc
    except OSError as exc:
        raise _candidate_git_error(
            subcommand=subcommand,
            cwd=cwd,
            returncode=None,
            stderr=str(exc),
        ) from exc
    if result.returncode != 0:
        raise _candidate_git_error(
            subcommand=subcommand,
            cwd=cwd,
            returncode=result.returncode,
            stderr=result.stderr or "",
        )
    return result.stdout.strip()


def _candidate_root() -> Path:
    raw = os.environ.get(_CANDIDATE_ROOT_ENV, "").strip()
    if not raw:
        raise CandidateError(f"{_CANDIDATE_ROOT_ENV} is required for trusted candidate delivery")
    root = Path(raw)
    if not root.is_absolute() or root == Path("/"):
        raise CandidateError(f"{_CANDIDATE_ROOT_ENV} must be an absolute non-root path")
    if ".." in root.parts:
        raise CandidateError(f"{_CANDIDATE_ROOT_ENV} must not contain '..'")
    anchor = Path(root.anchor)
    _assert_no_symlink_chain(anchor, root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CandidateError(f"{_CANDIDATE_ROOT_ENV} is unavailable") from exc
    _assert_no_symlink_chain(anchor, root)
    resolved = root.resolve()
    if resolved != root:
        raise CandidateError(f"{_CANDIDATE_ROOT_ENV} must not traverse symlinks")
    return root


@contextmanager
def _candidate_root_lock() -> Iterator[None]:
    root = _candidate_root()
    lock_path = root / ".materialize.lock"
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise CandidateError("trusted candidate materialization lock is unavailable") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise CandidateError("trusted candidate materialization lock is invalid")
        fcntl.flock(fd, fcntl.LOCK_EX)
        _assert_no_symlink_chain(Path(root.anchor), root)
        yield
    except OSError as exc:
        raise CandidateError("trusted candidate materialization lock failed") from exc
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _candidate_task_dir(project: str, task_id: str) -> Path:
    validate_task_id(task_id)
    root = _candidate_root()
    project_key = hashlib.sha256(project.encode("utf-8")).hexdigest()[:24]
    task_key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:24]
    task_root = root / f"project-{project_key}" / f"task-{task_key}"
    _assert_no_symlink_chain(root, task_root)
    return task_root


def _candidate_record_dir(project: str, task_id: str, attempt_id: str) -> Path:
    task_root = _candidate_task_dir(project, task_id)
    attempt_key = hashlib.sha256(attempt_id.encode("utf-8")).hexdigest()[:24]
    record = task_root / f"attempt-{attempt_key}"
    _assert_no_symlink_chain(_candidate_root(), record)
    return record


def _contract_semantics(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: payload.get(key)
        for key in (
            "version",
            "project",
            "task_id",
            "base_ref",
            "allowed_files",
            "forbidden_files",
            "required_checks",
        )
    }


def _delivery_contract_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        _contract_semantics(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _canonical_verifier_receipt_sha256(evidence: dict[str, Any]) -> str:
    """Return the deterministic canonical JSON SHA-256 of verifier evidence.

    Canonicalization is fixed (sorted keys, compact separators, ASCII-escaped
    Unicode) so the digest of stored evidence is reproducible across writers
    and readers regardless of the on-disk serialization.
    """
    encoded = json.dumps(
        evidence,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _self_consistent_verifier_receipt(
    evidence: Any, *, candidate_head: str
) -> list[dict[str, Any]]:
    """Return the evidence checks when they are internally trustworthy.

    Validates the structural invariants that do not depend on the delivery
    contract: head binding, verifier image consistency, bounded check count,
    strict check order, zero exit codes, command hashes and provenance.  Any
    missing or malformed field fails closed.  Image/check provenance was
    already validated by candidate_verifier; this re-check never downgrades it.
    """
    if not isinstance(evidence, dict):
        raise CandidateError("candidate receipt is missing trusted verifier evidence")
    expected_sha = evidence.get("expected_sha")
    if not isinstance(expected_sha, str) or expected_sha.lower() != candidate_head:
        raise CandidateError("verifier evidence expected_sha does not match candidate head")
    verifier_image = evidence.get("verifier_image")
    if not isinstance(verifier_image, str) or not verifier_image:
        raise CandidateError("verifier evidence is missing verifier_image")
    checks = evidence.get("checks")
    if not isinstance(checks, list):
        raise CandidateError("verifier evidence checks must be an array")
    check_count = evidence.get("check_count")
    if not isinstance(check_count, int) or isinstance(check_count, bool):
        raise CandidateError("verifier evidence check_count is invalid")
    if check_count != len(checks):
        raise CandidateError("verifier evidence check_count does not match its checks")
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            raise CandidateError("verifier evidence check entry is invalid")
        if check.get("check_index") != index:
            raise CandidateError(
                "verifier evidence checks are missing, duplicated, or out of order"
            )
        command = check.get("command")
        if not isinstance(command, str) or not command:
            raise CandidateError("verifier evidence check command is invalid")
        command_sha = check.get("command_sha256")
        if (
            not isinstance(command_sha, str)
            or not _SHA256_RE.fullmatch(command_sha)
            or command_sha != hashlib.sha256(command.encode("utf-8")).hexdigest()
        ):
            raise CandidateError("verifier evidence check command hash does not match")
        exit_code = check.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code != 0:
            raise CandidateError("verifier evidence contains a failed required check")
        if check.get("verifier_image") != verifier_image:
            raise CandidateError("verifier evidence check image does not match")
        if not isinstance(check.get("primary_tool"), dict):
            raise CandidateError("verifier evidence check provenance is missing")
    return checks


def _validated_verifier_receipt(
    verifier_receipt: Any,
    *,
    candidate_head: str,
    required_checks: list[str],
) -> dict[str, Any]:
    """Validate bounded verifier evidence against head and required checks.

    Called before evidence is persisted at materialization and again when a
    stored receipt is revalidated for push.  A missing or non-dict receipt is
    a hard failure: there is no trusted delivery without verifier evidence.
    """
    if not isinstance(verifier_receipt, dict):
        raise CandidateError("isolated candidate verifier receipt is required")
    checks = _self_consistent_verifier_receipt(
        verifier_receipt, candidate_head=candidate_head
    )
    if len(checks) != len(required_checks):
        raise CandidateError("verifier evidence check count does not match required checks")
    for check, command in zip(checks, required_checks, strict=True):
        if check.get("command") != command:
            raise CandidateError(
                "verifier evidence check command does not match required checks"
            )
    return verifier_receipt


def _revalidate_stored_verifier_receipt(
    receipt: dict[str, Any],
    *,
    required_checks: list[str],
) -> dict[str, Any]:
    """Revalidate stored verifier evidence, its digest and head binding.

    Missing, legacy or tampered evidence fails closed; stored receipts are
    never silently upgraded to a newer schema version.
    """
    version = receipt.get("verifier_receipt_schema_version")
    if version != VERIFIER_RECEIPT_SCHEMA_VERSION:
        raise CandidateError(
            "candidate receipt is missing trusted verifier evidence",
            hint="Re-materialize the candidate; legacy receipts cannot be upgraded in place.",
        )
    digest = receipt.get("verifier_receipt_sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise CandidateError("candidate receipt verifier evidence digest is invalid")
    candidate_head = receipt.get("candidate_head_sha")
    if not isinstance(candidate_head, str) or not _SHA1_RE.fullmatch(candidate_head):
        raise CandidateError("candidate receipt candidate_head_sha is invalid")
    evidence = receipt.get("verifier_receipt")
    validated = _validated_verifier_receipt(
        evidence,
        candidate_head=candidate_head,
        required_checks=required_checks,
    )
    if _canonical_verifier_receipt_sha256(validated) != digest:
        raise CandidateError("candidate receipt verifier evidence digest does not match")
    return validated


def verifier_receipt_is_trusted(receipt: dict[str, Any]) -> bool:
    """Derive whether a validated receipt carries digest-bound verifier evidence.

    Only meaningful on a receipt returned by :func:`validate_task_candidate_for_push`,
    which revalidates this evidence against the immutable delivery contract
    before any push can be authorized.  This helper never reads a stored
    ``checks_verified`` bool: it recomputes the canonical digest and the
    structural evidence checks from scratch.
    """
    if not isinstance(receipt, dict):
        return False
    if receipt.get("verifier_receipt_schema_version") != VERIFIER_RECEIPT_SCHEMA_VERSION:
        return False
    digest = receipt.get("verifier_receipt_sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return False
    candidate_head = receipt.get("candidate_head_sha")
    if not isinstance(candidate_head, str) or not _SHA1_RE.fullmatch(candidate_head):
        return False
    evidence = receipt.get("verifier_receipt")
    try:
        _self_consistent_verifier_receipt(evidence, candidate_head=candidate_head)
    except CandidateError:
        return False
    return isinstance(evidence, dict) and _canonical_verifier_receipt_sha256(evidence) == digest


def record_task_delivery_contract(
    *,
    project: str,
    task_id: str,
    base_ref: str,
    allowed_files: list[str],
    forbidden_files: list[str],
    required_checks: list[str],
) -> dict[str, Any]:
    """Persist the immutable delivery contract before an executor can run."""
    base = _validate_sha1(base_ref, label="base_ref")
    allowed, forbidden, checks = _validated_contract_lists(
        allowed_files, forbidden_files, required_checks
    )
    desired = {
        "version": CONTRACT_VERSION,
        "project": project,
        "task_id": task_id,
        "base_ref": base,
        "allowed_files": allowed,
        "forbidden_files": forbidden,
        "required_checks": checks,
        "created_at": datetime.now(UTC).isoformat(),
    }
    try:
        with managed_source_admission(project, create=True), _candidate_root_lock():
            path = _candidate_task_dir(project, task_id) / CONTRACT_FILENAME
            if path.exists() or path.is_symlink():
                existing = _read_json(path)
                if _contract_semantics(existing) != _contract_semantics(desired):
                    raise CandidateError("task delivery contract is immutable")
                return existing
            _atomic_write_json(path, desired)
    except ManagedSourceBundleError as exc:
        raise CandidateError(str(exc), code="SOURCE_UNAVAILABLE", retryable=True) from exc
    return desired


def resolve_task_attempt_identity(
    *, project: str, task_id: str, fingerprint: str
) -> tuple[str, str | None]:
    """Create/read the control-plane-owned attempt identity before submission."""
    normalized_fingerprint = fingerprint.strip()
    if not normalized_fingerprint:
        raise CandidateError("trusted attempt identity requires fingerprint")
    # Reserve execution identity under the same admission used by task
    # writers. An unbound preclaim must remain protected until reconciled;
    # post-dispatch job binding must still be able to record acceptance.
    with managed_source_admission(project, create=True), _candidate_root_lock():
        path = _candidate_task_dir(project, task_id) / ATTEMPT_BINDING_FILENAME
        if path.exists() or path.is_symlink():
            existing = _read_json(path)
            if (
                existing.get("version") != ATTEMPT_BINDING_VERSION
                or existing.get("project") != project
                or existing.get("task_id") != task_id
                or existing.get("fingerprint") != normalized_fingerprint
            ):
                raise CandidateError("task attempt identity is immutable")
            attempt_id = existing.get("attempt_id")
            job_id = existing.get("job_id")
            if not isinstance(attempt_id, str) or not attempt_id.strip():
                raise CandidateError("trusted attempt identity is missing attempt_id")
            if job_id is not None and (not isinstance(job_id, str) or not job_id.strip()):
                raise CandidateError("trusted attempt identity has invalid job_id")
            return attempt_id.strip(), job_id.strip() if isinstance(job_id, str) else None
        attempt_id = uuid.uuid4().hex
        payload = {
            "version": ATTEMPT_BINDING_VERSION,
            "project": project,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "fingerprint": normalized_fingerprint,
            "job_id": None,
            "created_at": datetime.now(UTC).isoformat(),
        }
        _atomic_write_json(path, payload)
        return attempt_id, None


def bind_task_attempt_job(
    *, project: str, task_id: str, attempt_id: str, fingerprint: str, job_id: str
) -> dict[str, Any]:
    """Bind the first accepted gateway job to the preclaimed trusted attempt."""
    values = {
        "attempt_id": attempt_id.strip(),
        "fingerprint": fingerprint.strip(),
        "job_id": job_id.strip(),
    }
    if any(not value for value in values.values()):
        raise CandidateError("trusted attempt job binding requires attempt_id, fingerprint, and job_id")
    with _candidate_root_lock():
        path = _candidate_task_dir(project, task_id) / ATTEMPT_BINDING_FILENAME
        existing = _read_json(path)
        if (
            existing.get("version") != ATTEMPT_BINDING_VERSION
            or existing.get("project") != project
            or existing.get("task_id") != task_id
            or existing.get("attempt_id") != values["attempt_id"]
            or existing.get("fingerprint") != values["fingerprint"]
        ):
            raise CandidateError("task attempt identity is immutable")
        current_job = existing.get("job_id")
        if current_job is not None:
            if current_job != values["job_id"]:
                raise CandidateError("task attempt job binding is immutable")
            return existing
        updated = dict(existing)
        updated["job_id"] = values["job_id"]
        updated["job_bound_at"] = datetime.now(UTC).isoformat()
        _atomic_write_json(path, updated)
        return updated


def _read_task_attempt_identity_unlocked(
    *, project: str, task_id: str
) -> tuple[str, str | None] | None:
    """Return the immutable pre-submit attempt identity and optional bound job."""
    path = _candidate_task_dir(project, task_id) / ATTEMPT_BINDING_FILENAME
    if not path.exists() and not path.is_symlink():
        return None
    binding = _read_json(path)
    if (
        binding.get("version") != ATTEMPT_BINDING_VERSION
        or binding.get("project") != project
        or binding.get("task_id") != task_id
    ):
        raise CandidateError("trusted attempt binding is invalid")
    attempt_id = binding.get("attempt_id")
    fingerprint = binding.get("fingerprint")
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID_RE.fullmatch(attempt_id.strip()):
        raise CandidateError("trusted attempt binding has invalid attempt_id")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise CandidateError("trusted attempt binding is missing fingerprint")
    job_id = binding.get("job_id")
    if job_id is not None and (not isinstance(job_id, str) or not job_id.strip()):
        raise CandidateError("trusted attempt binding has invalid job_id")
    return attempt_id.strip(), job_id.strip() if isinstance(job_id, str) else None


def record_task_archive_exit_observation(
    *, project: str, task_id: str, job_result: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Persist factual remote exit before managed task archival.

    Caller holds exclusive project source admission across the observation
    and archive rename. The preclaim is control-plane-owned, not the
    worker's attempt-state.json. No missing/expired job, terminal status
    text, cancellation ACK or locally interrupted SSH channel qualifies.
    This is NOT a lifetime fence for detached descendants or a deletion
    lease. Keep the small receipt after the Gateway job result expires.
    """
    validate_task_id(task_id)
    with _candidate_root_lock():
        identity = _read_task_attempt_identity_unlocked(project=project, task_id=task_id)
        if identity is None:
            raise CandidateError(
                "managed task archival requires an exact trusted bound attempt",
                code="CHECK_FAILED",
            )
        attempt_id, job_id = identity
        if job_id is None:
            raise CandidateError(
                "managed task archival requires an exact trusted bound attempt",
                code="CHECK_FAILED",
            )
        binding = _read_json(_candidate_task_dir(project, task_id) / ATTEMPT_BINDING_FILENAME)
        try:
            result = job_result(job_id)
        except Exception as exc:
            raise CandidateError(
                "managed task archival requires an available authoritative job result",
                code="CHECK_FAILED", retryable=True,
            ) from exc
        if not isinstance(result, dict) or result.get("job_id") != job_id:
            raise CandidateError("managed task archival job identity mismatch", code="CHECK_FAILED")
        status = result.get("status")
        exit_code = result.get("exit_code")
        created = result.get("created_at")
        completed = result.get("completed_at")
        progress = result.get("progress")
        if (
            type(exit_code) is not int or not 0 <= exit_code <= 255
            or status != ("completed" if exit_code == 0 else "failed")
            or not isinstance(created, (int, float)) or isinstance(created, bool)
            or not isinstance(completed, (int, float)) or isinstance(completed, bool)
            or not 0 < created <= completed <= 2**53
            or ("progress" in result and not isinstance(progress, dict))
            or (isinstance(progress, dict) and (
                progress.get("locally_interrupted", False) is not False
                or progress.get("cancellation_outcome") == "ambiguous"
                or progress.get("remote_exit_evidence_unproven", False) is not False
            ))
        ):
            raise CandidateError(
                "managed task archival requires a factual nonnegative remote exit",
                code="WORKSPACE_CONTENDED", retryable=True,
            )
        payload = {
            "version": 1,
            "project": project,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "job_id": job_id,
            "binding_sha256": hashlib.sha256(
                json.dumps(binding, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
            "evidence": "gateway_job_result_remote_exit",
            "status": status,
            "exit_code": exit_code,
            "created_at": created,
            "completed_at": completed,
            "worker_termination_proven": False,
            "deletion_authorized": False,
        }
        receipt = _candidate_task_dir(project, task_id) / TERMINAL_OBSERVATION_FILENAME
        if receipt.exists() or receipt.is_symlink():
            if _read_json(receipt) != payload:
                raise CandidateError("managed task archival terminal observation differs", code="CHECK_FAILED")
        else:
            _atomic_write_json(receipt, payload)
        # Do not expose the full job result, stdout/stderr, command, or
        # credential-bearing fields, even when called by an administrator.
        return {
            "attempt_id": attempt_id,
            "job_id": job_id,
            "status": status,
            "exit_code": exit_code,
            "persisted": True,
            "worker_termination_proven": False,
            "deletion_authorized": False,
        }


def _read_task_attempt_job_id_unlocked(*, project: str, task_id: str) -> str | None:
    identity = _read_task_attempt_identity_unlocked(project=project, task_id=task_id)
    return identity[1] if identity is not None else None


def read_task_attempt_job_id(*, project: str, task_id: str) -> str | None:
    """Return the trusted gateway job bound to one task, if any.

    This is a recovery-only read of control-plane-owned attempt identity.  A
    missing binding or a binding that has not yet accepted a gateway job is
    unresolved and returns ``None``.  Malformed/mismatched trusted state fails
    closed via :class:`CandidateError`; callers deciding fleet capacity must
    never infer liveness from file age or worker-authored task artifacts.
    """
    validate_task_id(task_id)
    with _candidate_root_lock():
        return _read_task_attempt_job_id_unlocked(project=project, task_id=task_id)


def read_task_attempt_identity_by_state_key(
    *, project_key: str, task_id: str
) -> tuple[str, str | None] | None:
    """Resolve the trusted pre-submit attempt identity from a fleet state key.

    The attempt id is persisted before Gateway dispatch, while ``job_id`` is
    filled only after the submit ACK. Returning both values lets crash recovery
    reconstruct the exact attempt-scoped Gateway idempotency key without
    guessing UUIDs, scanning Redis namespaces, or relying on lease age.
    """
    validate_task_id(task_id)
    if not isinstance(project_key, str) or not project_key.strip():
        return None
    normalized_key = project_key.strip()
    task_dir_name = f"task-{hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:24]}"

    with _candidate_root_lock():
        root = _candidate_root()
        try:
            entries = list(os.scandir(root))
        except OSError as exc:
            raise CandidateError("trusted attempt binding index is unavailable") from exc

        matched_projects: set[str] = set()
        for entry in entries:
            if re.fullmatch(r"project-[0-9a-f]{24}", entry.name) is None:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError as exc:
                raise CandidateError("trusted attempt binding project root is unavailable") from exc

            task_root = Path(entry.path) / task_dir_name
            try:
                task_mode = os.lstat(task_root).st_mode
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CandidateError("trusted attempt binding task root is unavailable") from exc
            if not stat.S_ISDIR(task_mode):
                raise CandidateError("trusted attempt binding task root is invalid")

            binding_path = task_root / ATTEMPT_BINDING_FILENAME
            if not binding_path.exists() and not binding_path.is_symlink():
                continue
            binding = _read_json(binding_path)
            raw_project = binding.get("project")
            if not isinstance(raw_project, str) or not raw_project.strip():
                raise CandidateError("trusted attempt binding is missing project")
            raw_project = raw_project.strip()
            expected_project_dir = (
                f"project-{hashlib.sha256(raw_project.encode('utf-8')).hexdigest()[:24]}"
            )
            if entry.name != expected_project_dir:
                raise CandidateError("trusted attempt binding project directory mismatch")
            if project_state_key(raw_project) != normalized_key:
                continue
            matched_projects.add(raw_project)

        if not matched_projects:
            return None
        if len(matched_projects) != 1:
            raise CandidateError("trusted attempt binding project key is ambiguous")
        project = next(iter(matched_projects))
        return _read_task_attempt_identity_unlocked(project=project, task_id=task_id)


def read_task_attempt_job_id_by_state_key(*, project_key: str, task_id: str) -> str | None:
    """Resolve a trusted bound job without requiring a live workspace registry entry."""
    identity = read_task_attempt_identity_by_state_key(
        project_key=project_key,
        task_id=task_id,
    )
    return identity[1] if identity is not None else None


def _load_trusted_task_state(project: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    task_root = _candidate_task_dir(project, task_id)
    contract = _read_json(task_root / CONTRACT_FILENAME)
    binding = _read_json(task_root / ATTEMPT_BINDING_FILENAME)
    if (
        contract.get("version") != CONTRACT_VERSION
        or contract.get("project") != project
        or contract.get("task_id") != task_id
    ):
        raise CandidateError("trusted delivery contract binding is invalid")
    contract["base_ref"] = _validate_sha1(contract.get("base_ref"), label="contract base_ref")
    allowed, forbidden, checks = _validated_contract_lists(
        _json_string_list(contract.get("allowed_files"), label="allowed_files"),
        _json_string_list(contract.get("forbidden_files"), label="forbidden_files"),
        _json_string_list(contract.get("required_checks"), label="required_checks"),
    )
    contract["allowed_files"] = allowed
    contract["forbidden_files"] = forbidden
    contract["required_checks"] = checks
    if (
        binding.get("version") != ATTEMPT_BINDING_VERSION
        or binding.get("project") != project
        or binding.get("task_id") != task_id
    ):
        raise CandidateError("trusted attempt binding is invalid")
    for key in ("attempt_id", "fingerprint", "job_id"):
        if not isinstance(binding.get(key), str) or not binding[key].strip():
            raise CandidateError(f"trusted attempt binding is missing {key}")
        binding[key] = binding[key].strip()
    return contract, binding


def _staging_repo(record_dir: Path) -> Path:
    return record_dir / STAGING_DIRNAME / "repo"


def _remove_candidate_tree(path: Path) -> None:
    """Remove a candidate directory without following attacker-controlled symlinks."""
    root = _candidate_root().absolute()
    target = path.absolute()
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise CandidateError("candidate cleanup path escapes trusted state root") from exc
    if not relative.parts:
        raise CandidateError("candidate cleanup cannot remove trusted state root")

    nofollow = getattr(os, "O_NOFOLLOW", None)
    odirectory = getattr(os, "O_DIRECTORY", None)
    if (
        nofollow is None
        or odirectory is None
        or not getattr(shutil.rmtree, "avoids_symlink_attacks", False)
    ):
        raise CandidateError("secure candidate cleanup is unavailable")

    flags = os.O_RDONLY | nofollow | odirectory | getattr(os, "O_CLOEXEC", 0)
    opened: list[int] = []
    try:
        current_fd = os.open(root, flags)
        opened.append(current_fd)
        for part in relative.parts[:-1]:
            current_fd = os.open(part, flags, dir_fd=current_fd)
            opened.append(current_fd)

        leaf = relative.parts[-1]
        metadata = os.stat(leaf, dir_fd=current_fd, follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
            raise CandidateError("orphan candidate staging is not a trusted directory")
        shutil.rmtree(leaf, dir_fd=current_fd)
    except CandidateError:
        raise
    except OSError as exc:
        raise CandidateError("orphan candidate staging cannot be safely removed") from exc
    finally:
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_symlink_chain(_candidate_root(), path.parent)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _receipt_destination(owner: str, repo: str, branch: str) -> dict[str, str]:
    return {
        "owner": validate_repo_owner_or_name(owner, label="owner"),
        "repo": validate_repo_owner_or_name(repo, label="repo"),
        "branch": _validate_branch(branch),
    }


def _validate_receipt_shape(receipt: dict[str, Any]) -> None:
    if receipt.get("version") != RECEIPT_VERSION:
        raise CandidateError("candidate receipt version is invalid")
    for name in (
        "project",
        "task_id",
        "attempt_id",
        "fingerprint",
        "job_id",
        "base_head",
        "implementation_diff_sha256",
        "delivery_contract_sha256",
        "candidate_head_sha",
        "created_at",
    ):
        if not isinstance(receipt.get(name), str) or not receipt[name]:
            raise CandidateError(f"candidate receipt is missing {name}")
    _validate_sha1(receipt["base_head"], label="receipt base_head")
    _validate_sha1(receipt["candidate_head_sha"], label="receipt candidate_head_sha")
    if not _SHA256_RE.fullmatch(receipt["implementation_diff_sha256"]):
        raise CandidateError("candidate receipt diff digest is invalid")
    if not _SHA256_RE.fullmatch(receipt["delivery_contract_sha256"]):
        raise CandidateError("candidate receipt delivery contract digest is invalid")
    destination = receipt.get("destination")
    if not isinstance(destination, dict):
        raise CandidateError("candidate receipt destination is invalid")
    _receipt_destination(
        str(destination.get("owner") or ""),
        str(destination.get("repo") or ""),
        str(destination.get("branch") or ""),
    )
    if receipt.get("verifier_receipt_schema_version") != VERIFIER_RECEIPT_SCHEMA_VERSION:
        raise CandidateError(
            "candidate receipt is missing trusted verifier evidence",
            hint="Legacy receipts without verifier evidence cannot be pushed; re-materialize the candidate.",
        )
    verifier_digest = receipt.get("verifier_receipt_sha256")
    if not isinstance(verifier_digest, str) or not _SHA256_RE.fullmatch(verifier_digest):
        raise CandidateError("candidate receipt verifier evidence digest is invalid")
    if not isinstance(receipt.get("verifier_receipt"), dict):
        raise CandidateError("candidate receipt verifier evidence is invalid")


def _changed_candidate_paths(repo: Path, base_head: str, candidate_head: str) -> list[str]:
    try:
        result = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", base_head, candidate_head, "--"],
            cwd=repo,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CandidateError("candidate scope diff did not complete") from exc
    if result.returncode != 0:
        raise CandidateError("candidate scope diff failed")
    return [part.decode("utf-8", "surrogateescape") for part in result.stdout.split(b"\0") if part]


def _enforce_candidate_scope(
    repo: Path,
    *,
    base_head: str,
    candidate_head: str,
    allowed_files: list[str],
    forbidden_files: list[str],
) -> None:
    allowed = [_compile_scope_glob(pattern) for pattern in allowed_files]
    forbidden = [(pattern, _compile_scope_glob(pattern)) for pattern in forbidden_files]
    for path in _changed_candidate_paths(repo, base_head, candidate_head):
        if not any(regex.fullmatch(path) for regex in allowed):
            raise CandidateError(f"candidate changes file outside immutable allowed scope: {path}")
        for pattern, regex in forbidden:
            if regex.fullmatch(path):
                raise CandidateError(f"candidate changes forbidden file for pattern {pattern!r}")


def _make_verifier_readable(root: Path) -> None:
    """Make a temporary candidate tree readable by the isolated verifier UID."""
    try:
        for current, dirnames, filenames in os.walk(root):
            current_path = Path(current)
            if not current_path.is_symlink():
                current_path.chmod(current_path.stat().st_mode | 0o055)
            for dirname in dirnames:
                path = current_path / dirname
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o055)
            for filename in filenames:
                path = current_path / filename
                if path.is_symlink():
                    continue
                try:
                    path.chmod(path.stat().st_mode | 0o044)
                except FileNotFoundError:
                    # Git can create and remove ephemeral lock files (for
                    # example objects/maintenance.lock) between os.walk()
                    # listing the directory and this chmod pass. A vanished
                    # file cannot be exposed to the verifier, so skipping that
                    # specific race is safe; all other filesystem errors remain
                    # fail-closed via the outer OSError handler.
                    continue
    except OSError as exc:
        raise CandidateError("candidate staging cannot be exposed read-only to verifier") from exc


def _require_terminal_job(
    job_id: str,
    job_result: Callable[[str], dict[str, Any]] | None,
    *,
    runner_terminal_verdict: dict[str, Any] | None = None,
) -> tuple[str, int | None, dict[str, Any]]:
    """Require terminality without trusting worker success.

    The gateway job-result plane is preferred because it is authoritative.
    When it is unavailable or returns an ambiguous non-active state, a final
    runner heartbeat plus terminal agent-status can prove the generated runner
    finished. That fallback only establishes terminality; materialization still
    rebuilds from BASE_HEAD, checks the approved diff hash, enforces scope, and
    reruns required checks in an isolated verifier.
    """
    fallback = runner_terminal_verdict if isinstance(runner_terminal_verdict, dict) else None
    if job_result is None:
        if fallback is not None:
            return str(fallback["status"]), fallback.get("exit_code"), fallback
        raise CandidateError("authoritative job result verifier is required")
    try:
        result = job_result(job_id)
    except Exception as exc:
        if fallback is not None:
            return str(fallback["status"]), fallback.get("exit_code"), fallback
        raise CandidateError("authoritative agent job result is unavailable") from exc
    if not isinstance(result, dict):
        if fallback is not None:
            return str(fallback["status"]), fallback.get("exit_code"), fallback
        raise CandidateError("authoritative agent job result is invalid")
    if result.get("job_id") != job_id:
        # A missing or contradictory identity is not a transport outage.
        # Do not let a runner verdict override it.
        raise CandidateError("authoritative agent job identity mismatch")
    status = str(result.get("status") or "").strip().lower()
    if status in _GATEWAY_TERMINAL_STATUSES:
        if gateway_terminal_evidence_unproven(result):
            raise CandidateError("authoritative agent job terminal evidence is unproven")
        exit_code_raw = result.get("exit_code")
        if exit_code_raw is not None and (
            not isinstance(exit_code_raw, int) or isinstance(exit_code_raw, bool)
        ):
            raise CandidateError("authoritative agent job exit_code is invalid")
        return status, exit_code_raw, {"source": "gateway_job_result", "status": status}
    if status in _GATEWAY_ACTIVE_STATUSES:
        raise CandidateError(
            "agent job is not terminal",
            code="CANDIDATE_JOB_NOT_SUCCESSFUL",
            retryable=True,
            details={"job_id": job_id, "job_status": status},
        )
    if fallback is not None:
        return str(fallback["status"]), fallback.get("exit_code"), fallback
    raise CandidateError(
        "agent job terminality is ambiguous and no final runner verdict is available",
        code="CANDIDATE_JOB_NOT_SUCCESSFUL",
        retryable=True,
        details={"job_id": job_id, "job_status": status or None},
    )


def _materialize_task_candidate_unlocked(
    *,
    project_root: str | Path,
    project: str,
    task_id: str,
    destination_owner: str,
    destination_repo: str,
    destination_branch: str,
    expected_diff_sha256: str,
    job_result: Callable[[str], dict[str, Any]] | None,
    verify_candidate: Callable[[Path, str, list[str]], dict[str, Any]] | None,
) -> dict[str, Any]:
    """Materialize one persistent candidate and atomically bind its receipt."""
    root = Path(project_root).resolve()
    if not root.is_dir():
        raise CandidateError("registered project root is unavailable")
    evidence = _load_evidence(root, project, task_id)
    approved_diff = _validate_sha256(
        expected_diff_sha256, label="expected_diff_sha256"
    )
    if evidence["implementation_diff_sha256"] != approved_diff:
        raise CandidateError("implementation diff changed since architect approval")
    job_terminal_status, job_exit_code, terminal_evidence = _require_terminal_job(
        evidence["job_id"],
        job_result,
        runner_terminal_verdict=evidence.get("runner_terminal_verdict"),
    )
    destination = _receipt_destination(
        destination_owner, destination_repo, destination_branch
    )
    record_dir = _candidate_record_dir(project, task_id, evidence["attempt_id"])
    receipt_path = record_dir / RECEIPT_FILENAME
    staging = _staging_repo(record_dir)

    if receipt_path.exists():
        existing = _read_json(receipt_path)
        _validate_receipt_shape(existing)
        validate_task_candidate_for_push(
            project_root=root,
            project=project,
            task_id=task_id,
            destination_owner=destination["owner"],
            destination_repo=destination["repo"],
            destination_branch=destination["branch"],
            expected_sha=existing["candidate_head_sha"],
        )
        return existing
    if staging.is_symlink():
        raise CandidateError("orphan candidate staging exists without a trusted receipt")
    if staging.exists() and not staging.is_dir():
        raise CandidateError("orphan candidate staging exists without a trusted receipt")
    if staging.is_dir():
        _remove_candidate_tree(staging)

    staging.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_symlink_chain(_candidate_root(), staging.parent)
    tmp_parent = staging.parent
    tmp = Path(tempfile.mkdtemp(prefix=".materialize-", dir=tmp_parent))
    # The isolated verifier mounts candidate storage read-only under a
    # different executor UID. tempfile.mkdtemp() is 0700 by default, which
    # would make the otherwise read-only candidate unreachable. Expose only
    # path traversal/readability; the verifier mount itself remains :ro.
    os.chmod(tmp, 0o755)
    repo_tmp = tmp / "repo"
    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        with _managed_source_bundle(project, evidence["base_head"]) as bundle_path:
            if bundle_path is not None:
                _run_git(
                    tmp,
                    ["clone", "--no-checkout", str(bundle_path), str(repo_tmp)],
                    env=clean_env,
                )
            else:
                try:
                    clone_registered_commit_via_bundle(
                        source_root=root,
                        expected_sha=evidence["base_head"],
                        destination=repo_tmp,
                        base_env=clean_env,
                        timeout=60,
                    )
                except RegisteredSourceCloneError as exc:
                    raise CandidateError(
                        "candidate registered source could not be materialized through the trusted bundle bridge",
                        code="GIT_OPERATION_FAILED",
                        retryable=exc.retryable,
                        details={
                            "phase": "clone",
                            "materialization_phase": exc.phase,
                            "returncode": exc.exit_code,
                        },
                    ) from exc
        _run_git(
            repo_tmp,
            ["checkout", "--detach", "--quiet", evidence["base_head"]],
            env=clean_env,
        )
        commit_date = _run_git(
            repo_tmp,
            ["show", "-s", "--format=%cI", evidence["base_head"]],
            env=clean_env,
        )
        if not commit_date:
            raise CandidateError("candidate base commit date is unavailable")
        commit_env = dict(clean_env)
        commit_env.update(
            {
                "GIT_AUTHOR_NAME": "MCP Control Plane",
                "GIT_AUTHOR_EMAIL": "control-plane@gateway.invalid",
                "GIT_COMMITTER_NAME": "MCP Control Plane",
                "GIT_COMMITTER_EMAIL": "control-plane@gateway.invalid",
                "GIT_AUTHOR_DATE": commit_date,
                "GIT_COMMITTER_DATE": commit_date,
            }
        )
        patch_path = tmp / "implementation-diff.patch"
        patch_path.write_bytes(evidence["implementation_diff"])
        # Stage the reviewed patch against the exact checked-out BASE_HEAD.
        # A gitlink-only (mode 160000) patch has no normal worktree file:
        # git apply without --index followed by git add -A silently yields
        # an empty index diff and git commit fails. --index also rejects
        # patches whose preimage no longer matches the trusted base.
        _run_git(repo_tmp, ["apply", "--index", "--binary", str(patch_path)], env=clean_env)
        _run_git(repo_tmp, ["add", "-A", "--", "."], env=clean_env)
        _run_git(repo_tmp, ["commit", "--quiet", "--no-gpg-sign", "-m", f"task candidate {project}/{task_id}"], env=commit_env)
        candidate_head = _validate_sha1(
            _run_git(repo_tmp, ["rev-parse", "HEAD"], env=clean_env),
            label="candidate_head_sha",
        )
        _enforce_candidate_scope(
            repo_tmp,
            base_head=evidence["base_head"],
            candidate_head=candidate_head,
            allowed_files=evidence["allowed_files"],
            forbidden_files=evidence["forbidden_files"],
        )
        if verify_candidate is None:
            raise CandidateError("isolated candidate verifier is required")
        _make_verifier_readable(tmp)
        try:
            verifier_result = verify_candidate(
                repo_tmp, candidate_head, evidence["required_checks"]
            )
        except CandidateError:
            raise
        except Exception as exc:
            raise CandidateError("isolated candidate verification failed") from exc
        verifier_receipt = _validated_verifier_receipt(
            verifier_result,
            candidate_head=candidate_head,
            required_checks=evidence["required_checks"],
        )
        os.replace(repo_tmp, staging)
        receipt = {
            "version": RECEIPT_VERSION,
            "project": project,
            "task_id": task_id,
            "attempt_id": evidence["attempt_id"],
            "fingerprint": evidence["fingerprint"],
            "job_id": evidence["job_id"],
            "job_terminal_status": job_terminal_status,
            "job_exit_code": job_exit_code,
            "terminal_evidence": terminal_evidence,
            "base_head": evidence["base_head"],
            "implementation_diff_sha256": evidence["implementation_diff_sha256"],
            "delivery_contract_sha256": evidence["delivery_contract_sha256"],
            "candidate_head_sha": candidate_head,
            "verifier_receipt_schema_version": VERIFIER_RECEIPT_SCHEMA_VERSION,
            "verifier_receipt_sha256": _canonical_verifier_receipt_sha256(
                verifier_receipt
            ),
            "verifier_receipt": verifier_receipt,
            "destination": destination,
            "created_at": datetime.now(UTC).isoformat(),
        }
        _validate_receipt_shape(receipt)
        _atomic_write_json(receipt_path, receipt)
        return receipt
    finally:
        try:
            shutil.rmtree(tmp)
        except OSError:
            pass


def materialize_task_candidate(
    *,
    project_root: str | Path,
    project: str,
    task_id: str,
    destination_owner: str,
    destination_repo: str,
    destination_branch: str,
    expected_diff_sha256: str,
    job_result: Callable[[str], dict[str, Any]] | None = None,
    verify_candidate: Callable[[Path, str, list[str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize materialization and publish one receipt-bound candidate."""
    with _candidate_root_lock():
        return _materialize_task_candidate_unlocked(
            project_root=project_root,
            project=project,
            task_id=task_id,
            destination_owner=destination_owner,
            destination_repo=destination_repo,
            destination_branch=destination_branch,
            expected_diff_sha256=expected_diff_sha256,
            job_result=job_result,
            verify_candidate=verify_candidate,
        )


def validate_task_candidate_for_push(
    *,
    project_root: str | Path,
    project: str,
    task_id: str,
    destination_owner: str,
    destination_repo: str,
    destination_branch: str,
    expected_sha: str,
) -> tuple[dict[str, Any], Path]:
    """Validate current evidence against receipt and return its exact staging repo."""
    root = Path(project_root).resolve()
    evidence = _load_evidence(root, project, task_id)
    record_dir = _candidate_record_dir(project, task_id, evidence["attempt_id"])
    receipt = _read_json(record_dir / RECEIPT_FILENAME)
    _validate_receipt_shape(receipt)
    expected = _validate_sha1(expected_sha, label="expected_sha")
    destination = _receipt_destination(
        destination_owner, destination_repo, destination_branch
    )
    if receipt["project"] != project or receipt["task_id"] != task_id:
        raise CandidateError("candidate receipt project/task binding mismatch")
    if (
        receipt["attempt_id"] != evidence["attempt_id"]
        or receipt["fingerprint"] != evidence["fingerprint"]
        or receipt["job_id"] != evidence["job_id"]
    ):
        raise CandidateError("candidate receipt attempt binding mismatch")
    if receipt["base_head"] != evidence["base_head"]:
        raise CandidateError("candidate receipt BASE_HEAD changed")
    if receipt["implementation_diff_sha256"] != evidence["implementation_diff_sha256"]:
        raise CandidateError("implementation diff changed after candidate receipt")
    if receipt["delivery_contract_sha256"] != evidence["delivery_contract_sha256"]:
        raise CandidateError("delivery contract changed after candidate receipt")
    if receipt["destination"] != destination:
        raise CandidateError("candidate receipt destination binding mismatch")
    if receipt["candidate_head_sha"] != expected:
        raise CandidateError("expected_sha does not match trusted candidate receipt")
    _revalidate_stored_verifier_receipt(
        receipt,
        required_checks=evidence["required_checks"],
    )

    staging = _staging_repo(record_dir)
    _assert_no_symlink_chain(_candidate_root(), staging)
    if not staging.is_dir():
        raise CandidateError("trusted candidate staging repository is unavailable")
    resolved = _run_git(staging, ["rev-parse", "--verify", f"{expected}^{{commit}}"])
    if resolved.lower() != expected:
        raise CandidateError("trusted staging repository does not contain exact candidate")
    head = _run_git(staging, ["rev-parse", "HEAD"])
    if head.lower() != expected:
        raise CandidateError("trusted staging HEAD does not match candidate receipt")
    return receipt, staging
