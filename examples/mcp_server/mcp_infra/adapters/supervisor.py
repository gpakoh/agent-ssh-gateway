"""Admin-only supervisor integration MCP adapter.

The underlying persistence primitive lives in ``supervisor_integration``.
This adapter deliberately does *not* expose project_root or journal_root to
callers: the project root comes from the workspace registry and journals live
under a server-controlled persistent directory.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from tool_results import tool_error, tool_success

from app.workspace.maintenance import CandidateMaintenanceContended
from examples.mcp_server.agent_sources import (
    ManagedSourceBundleError,
    _resolve_trusted_remote,
    cleanup_remote_resolution_scope,
)
from examples.mcp_server.candidate_clone import (
    CandidateCloneError,
    validate_equivalent_merge,
    validate_tree_equivalent,
)
from examples.mcp_server.candidate_clone import _validate_branch as _validate_candidate_branch
from examples.mcp_server.candidate_clone import (
    abort_legacy_prepared_cleanup as _abort_legacy_prepared_cleanup,
)
from examples.mcp_server.candidate_clone import adopt_candidate_lineage as _adopt_candidate_lineage
from examples.mcp_server.candidate_clone import candidate_cleanup as _candidate_cleanup
from examples.mcp_server.candidate_clone import (
    prepare_candidate_clone as _prepare_candidate_clone,
)
from examples.mcp_server.candidate_clone import (
    reconcile_candidate_lineage as _reconcile_candidate_lineage,
)
from examples.mcp_server.candidate_clone import (
    summarize_candidate_lineage_for_reconcile as _summarize_candidate_lineage_for_reconcile,
)
from examples.mcp_server.candidate_file_discard import (
    discard_untracked_candidate_file as _discard_untracked_candidate_file,
)
from examples.mcp_server.candidate_file_discard import (
    discard_untracked_candidate_files as _discard_untracked_candidate_files,
)
from examples.mcp_server.candidate_file_discard import (
    preserve_active_delivery_plan as _preserve_active_delivery_plan,
)
from examples.mcp_server.candidate_file_discard import validate_batch_delivery_pr
from examples.mcp_server.candidate_orphan_finalize import (
    candidate_orphan_finalize as _candidate_orphan_finalize,
)
from examples.mcp_server.candidate_registry_reconcile import reconcile_runtime_candidate_registry
from examples.mcp_server.control_plane_git import _parse_gitea_remote
from examples.mcp_server.fleet_runtime import get_fleet_runtime
from examples.mcp_server.legacy_candidate_handoff import (
    archive_terminal_legacy_handoff as _archive_terminal_legacy_handoff,
)
from examples.mcp_server.mcp_audit import AuditWriteError, McpAuditEvent
from examples.mcp_server.mcp_infra._server_ref import server_attr
from examples.mcp_server.mcp_infra.tool_registry import (
    _validate_project,
    instrumented,
    register_tool,
    run_tool,
    run_tool_async,
)
from examples.mcp_server.project_git_metadata_repair import (
    ProjectGitMetadataRepairError,
    repair_project_git_metadata,
)
from examples.mcp_server.project_registry_control import (
    ProjectRegistrationError,
    register_project,
    unregister_project_exact,
)
from examples.mcp_server.supervisor_integration import (
    HashMismatchError,
    JournalPendingError,
    PathEscapeError,
    RollbackFailedError,
    SupervisorIntegrationError,
    SymlinkRejectedError,
    TargetMissingError,
    UnsupportedTargetError,
    integrate_file,
    recover_pending,
)
from examples.mcp_server.verifier_retention import inventory_verifier_retention

logger = logging.getLogger(__name__)

_DEFAULT_JOURNAL_ROOT = Path("/app/data/supervisor-integration")


class _ProjectResolutionError(Exception):
    pass


def _get_workspace_registry():
    # Import lazily so tests can replace this helper without importing the
    # whole MCP server and so the same cached registry implementation as the
    # workspace adapter is used in production.
    from examples.mcp_server.mcp_infra.adapters import workspace

    return workspace._get_workspace_registry()


def _resolve_project(project: str) -> tuple[str, Path]:
    project = _validate_project(project)
    try:
        info = _get_workspace_registry().project_info(project)
        raw_root = info.get("root")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise ValueError("registry project root missing")
        root = Path(raw_root).resolve()
        if not root.is_dir():
            raise ValueError("registry project root is not a directory")
    except Exception as exc:
        raise _ProjectResolutionError(project) from exc
    return project, root


def _journal_base() -> Path:
    configured = os.environ.get("MCP_SUPERVISOR_JOURNAL_ROOT", "").strip()
    raw = Path(configured) if configured else _DEFAULT_JOURNAL_ROOT
    if not raw.is_absolute():
        raise ValueError("MCP_SUPERVISOR_JOURNAL_ROOT must be an absolute path")
    return raw.resolve()


def _journal_root_for_project(project: str, project_root: Path) -> Path:
    base = _journal_base()
    project_root = project_root.resolve()
    # A server misconfiguration must not put crash-recovery secrets/backups
    # inside the checkout being modified.
    try:
        base.relative_to(project_root)
    except ValueError:
        pass
    else:
        raise ValueError("Supervisor journal root must be outside the project checkout")

    digest = hashlib.sha256(f"{project}\0{project_root}".encode()).hexdigest()
    return base / digest


def _supervisor_io_error(tool: str, exc: BaseException, message: str) -> dict[str, Any]:
    """Classify supervisor adapter I/O failures without leaking host paths."""
    if isinstance(exc, PermissionError):
        return tool_error(
            tool=tool,
            code="PERMISSION_DENIED",
            message=message,
            retryable=False,
            hint="Use a writeable candidate clone or fix the server-side file permissions before retrying.",
        )
    if isinstance(exc, OSError) and exc.errno == errno.EROFS:
        return tool_error(
            tool=tool,
            code="WORKSPACE_READONLY",
            message=message,
            retryable=False,
            hint="Use a writeable candidate clone or change the workspace mount before retrying.",
        )
    logger.warning("Supervisor adapter I/O failure", exc_info=exc)
    return tool_error(
        tool=tool,
        code="TOOL_EXECUTION_FAILED",
        message=message,
        retryable=False,
    )


def _integration_error(tool: str, exc: SupervisorIntegrationError) -> dict[str, Any]:
    if isinstance(exc, TargetMissingError):
        return tool_error(
            tool=tool,
            code="FILE_NOT_FOUND",
            message="Supervisor integration target does not exist.",
            retryable=False,
        )
    if isinstance(exc, HashMismatchError):
        return tool_error(
            tool=tool,
            code="CHECK_FAILED",
            message="Supervisor integration precondition hash did not match.",
            retryable=False,
        )
    if isinstance(exc, JournalPendingError):
        return tool_error(
            tool=tool,
            code="CHECK_FAILED",
            message="A pending supervisor recovery journal must be reconciled first.",
            retryable=False,
        )
    if isinstance(exc, PathEscapeError | SymlinkRejectedError | UnsupportedTargetError):
        return tool_error(
            tool=tool,
            code="POLICY_DENIED",
            message="Supervisor integration rejected the target as unsafe.",
            retryable=False,
        )
    if isinstance(exc, RollbackFailedError):
        logger.error("Supervisor integration rollback failed", exc_info=exc)
        return tool_error(
            tool=tool,
            code="INTERNAL_ERROR",
            message="Supervisor integration rollback failed; manual recovery is required.",
            retryable=False,
        )
    logger.warning("Supervisor integration failed", exc_info=exc)
    return tool_error(
        tool=tool,
        code="TOOL_EXECUTION_FAILED",
        message="Supervisor integration failed.",
        retryable=False,
    )


def _resolve_registry_config_dir() -> Path:
    """Resolve the server-owned directory containing projects.yaml."""
    from app.workspace.registry import resolve_registry_root

    config_dir = resolve_registry_root().resolve()
    if not (config_dir / "projects.yaml").is_file():
        raise ValueError("workspace registry is unavailable")
    return config_dir


# In-process preparation jobs for ``prepare_candidate_clone(async_submit=True)``.
# Mirrors the ``{"job_id", "status": "running", "outcome": "started"}`` shape
# returned by the gateway-backed async tools (e.g. ``_run_uv_tool``), but
# runs locally because candidate preparation is a server-side filesystem
# operation, not a gateway command. Keyed by a stable dedup key so a
# re-submit of the same (project, branch, base_ref) returns the existing
# job instead of starting a duplicate clone; the core's lineage lock and
# registry check remain the second line of defence.
#
# Deliberately not durable: the maps live only in this process, so a
# restart drops every tracked job — in-flight jobs lose their cancel
# event and ``candidate_preparation_status``/``_cancel`` report
# ``JOB_NOT_FOUND`` for pre-restart ids. This is safe because the
# filesystem effects are the durable source of truth: a clone that
# reached ``registering`` is registered and recoverable via
# ``prepare_candidate_clone`` (same project/branch/base), while a clone
# interrupted before registration leaves only an inode-pinned staging
# directory that the next preparation for the lineage reclaims or
# rejects fail-closed under the lineage lock. Job ids are therefore
# process-local handles, not durable identifiers.
_PREPARATION_JOBS: dict[str, dict[str, Any]] = {}
# Archive of every preparation job by ``job_id`` so terminal jobs stay
# queryable via ``candidate_preparation_status`` after they are evicted
# from the dedup map. ``_PREPARATION_JOBS`` only holds jobs that may still
# dedup a resubmit: ``running`` and ``completed``. Terminal
# ``cancelled``/``failed``/``cancelled_after_registration`` jobs are evicted
# lazily on submit so a resubmit starts a fresh job; the lineage check
# reads the dedup map but never evicts. The archive grows without bound
# for the process lifetime (follow-up: cap/prune terminal entries).
_PREPARATION_JOB_ARCHIVE: dict[str, dict[str, Any]] = {}
_PREPARATION_JOBS_LOCK = threading.Lock()
_PREPARATION_DEDUP_STATUSES = frozenset({"running", "completed"})
# Statuses whose job may hold a durable candidate in the registry, so a
# submit for the same (project, branch) with a different ``base_ref``
# must fail immediately with ``CANCELLED``-free conflict instead of
# failing asynchronously in the worker with ``CANDIDATE_LINEAGE_EXISTS``.
# Only ``cancelled`` (before registration) and ``failed`` leave no
# durable candidate and may be resubmitted with a different ``base_ref``.
# ``cancelled_after_registration`` keeps the registered candidate, so it
# blocks lineage just like ``completed``.
_LINEAGE_BLOCKING_STATUSES = frozenset({"running", "completed", "cancelled_after_registration"})


def _preparation_job_key(project: str, branch: str, base_ref: str | None) -> str:
    digest = hashlib.sha256(f"{project}\0{branch}\0{base_ref or ''}".encode()).hexdigest()[:16]
    return f"{project}\0{branch}\0{base_ref or ''}\0{digest}"


def _reset_candidate_preparation_jobs() -> None:
    """Test-only helper: drop all tracked preparation jobs."""
    with _PREPARATION_JOBS_LOCK:
        _PREPARATION_JOBS.clear()
        _PREPARATION_JOB_ARCHIVE.clear()


def _evict_terminal_preparation_jobs_locked() -> None:
    """Drop terminal jobs from the dedup map (caller holds the lock).

    Terminal jobs remain queryable via ``_PREPARATION_JOB_ARCHIVE`` so
    ``candidate_preparation_status`` keeps reporting their real outcome,
    but a resubmit of the same key must not dedup onto them.
    """
    for key in [
        key
        for key, job in _PREPARATION_JOBS.items()
        if job["status"] not in _PREPARATION_DEDUP_STATUSES
    ]:
        _PREPARATION_JOB_ARCHIVE[_PREPARATION_JOBS[key]["job_id"]] = _PREPARATION_JOBS[key]
        del _PREPARATION_JOBS[key]


def _join_alive_worker_threads_locked(deadline: float, *, project: str, branch: str) -> None:
    """Bounded wait for evicted worker threads (caller holds the lock).

    A terminal job's worker may still be unwinding cleanup after the
    status flipped to ``cancelled``/``failed``; starting a new worker
    for the same lineage while the old one still holds the core lineage
    lock would burn the core's 30s lock timeout and fail with
    ``CANDIDATE_LOCK_TIMEOUT``. Wait (without holding the lock, so the
    worker can settle its terminal state) until each alive thread of
    this lineage dies or the deadline passes; the new worker's own
    lock wait then covers any remaining gap. Only this lineage is
    joined so unrelated stuck workers never delay other submits.
    """
    while True:
        alive = [
            job["thread"]
            for job in _PREPARATION_JOB_ARCHIVE.values()
            if job["project"] == project
            and job["branch"] == branch
            and isinstance(job.get("thread"), threading.Thread)
            and job["thread"].is_alive()
        ]
        if not alive:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        _PREPARATION_JOBS_LOCK.release()
        try:
            for thread in alive:
                thread.join(timeout=min(remaining, 0.5))
        finally:
            _PREPARATION_JOBS_LOCK.acquire()


def _preparation_job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    # ``outcome`` is only set on a freshly started submit ("started");
    # status polls return the snapshot without it, so the field is
    # submit-only by design and must not be read from status results.
    snapshot = {
        "job_id": job["job_id"],
        "status": job["status"],
        "project": job["project"],
        "branch": job["branch"],
        "base_ref": job["base_ref"],
        "phase": job["phase"],
        "phases": list(job.get("phases", [])),
    }
    if job.get("result") is not None:
        snapshot["result"] = job["result"]
    if job.get("error") is not None:
        snapshot["error"] = job["error"]
    if "project_id" in job:
        snapshot["project_id"] = job["project_id"]
    if "cancelled_before_registration" in job:
        snapshot["cancelled_before_registration"] = job["cancelled_before_registration"]
    return snapshot


def _run_candidate_preparation_job(job: dict[str, Any]) -> None:
    cancel_event = job["cancel_event"]
    with _PREPARATION_JOBS_LOCK:
        job["status"] = "running"
        job["phase"] = "resolving"
        job["phases"] = ["resolving"]

    def _on_phase(phase: str) -> None:
        with _PREPARATION_JOBS_LOCK:
            if phase not in job["phases"]:
                job["phases"].append(phase)
            job["phase"] = phase

    try:
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
        receipt = _prepare_candidate_clone(
            job["project"],
            job["branch"],
            job["base_ref"],
            config_dir=config_dir,
            journal_root=journal_root,
            on_phase=_on_phase,
            cancel_event=cancel_event,
        )
    except CandidateCloneError as exc:
        with _PREPARATION_JOBS_LOCK:
            if cancel_event.is_set() and job["status"] in {
                "cancelled",
                "cancelled_after_registration",
            }:
                # Cancellation already settled the job; do not overwrite
                # the cancellation outcome with the worker's error.
                return
            # The core never raises CANCELLED_AFTER_REGISTRATION: at the
            # ``registering`` phase it returns the receipt instead, and
            # the adapter maps a late cancel to that status below.
            if exc.code == "CANCELLED":
                job["status"] = "cancelled"
                job["cancelled_before_registration"] = True
                job["project_id"] = None
                job["error"] = {
                    "code": exc.code,
                    "message": exc.message,
                    "retryable": exc.retryable,
                    "details": exc.details,
                }
            else:
                job["status"] = "failed"
                job["error"] = {
                    "code": exc.code,
                    "message": exc.message,
                    "retryable": exc.retryable,
                    "details": exc.details,
                }
        return
    except Exception as exc:  # pragma: no cover - defensive terminal state
        with _PREPARATION_JOBS_LOCK:
            if cancel_event.is_set() and job["status"] in {
                "cancelled",
                "cancelled_after_registration",
            }:
                return
            job["status"] = "failed"
            job["error"] = {
                "code": "TOOL_EXECUTION_FAILED",
                "message": str(exc),
                "retryable": True,
                "details": None,
            }
        return
    except BaseException as exc:  # pragma: no cover - defensive terminal state
        # KeyboardInterrupt/SystemExit in the worker must still settle
        # the job; otherwise it stays "running" forever and dedups every
        # resubmit. The core catches these around cleanup only, so this
        # is a last-resort guard, not the primary path.
        with _PREPARATION_JOBS_LOCK:
            if job["status"] in {"completed", "cancelled", "cancelled_after_registration"}:
                return
            job["status"] = "failed"
            job["error"] = {
                "code": "TOOL_EXECUTION_FAILED",
                "message": str(exc),
                "retryable": True,
                "details": None,
            }
        return

    _reset_project_registry_caches()
    result = receipt.as_dict()
    with _PREPARATION_JOBS_LOCK:
        if job["status"] == "cancelled_after_registration":
            # Cancellation arrived while the receipt was being built;
            # keep the candidate and surface its receipt.
            job["result"] = result
            job["project_id"] = result["project_id"]
            return
        if cancel_event.is_set():
            # Cancelled at/after registration: keep the candidate, but
            # report the cancellation rather than a plain completion.
            job["status"] = "cancelled_after_registration"
            job["cancelled_before_registration"] = False
            job["result"] = result
            job["project_id"] = result["project_id"]
            return
        job["status"] = "completed"
        job["result"] = result
        job["project_id"] = result["project_id"]


def _lineage_conflict_for_locked(
    project: str, branch: str, base_ref: str | None
) -> dict[str, Any] | None:
    """Return the lineage-conflicting job (caller holds the lock).

    Only statuses in ``_LINEAGE_BLOCKING_STATUSES`` block: ``completed``
    and ``cancelled_after_registration`` hold a durable candidate, so a
    different ``base_ref`` must conflict immediately instead of failing
    asynchronously with ``CANDIDATE_LINEAGE_EXISTS``. ``cancelled`` and
    ``failed`` leave no durable candidate and may be resubmitted.
    """
    for job in _PREPARATION_JOBS.values():
        if (
            job["project"] == project
            and job["branch"] == branch
            and job["status"] in _LINEAGE_BLOCKING_STATUSES
            and job["base_ref"] != base_ref
        ):
            return job
    return None


def _submit_candidate_preparation_job(
    project: str, branch: str, base_ref: str | None
) -> dict[str, Any] | None:
    """Submit (or dedup-return) one async preparation job.

    Returns ``None`` when the lineage check finds a blocking job with a
    different ``base_ref``; the caller turns that into
    ``CANDIDATE_PREPARATION_CONFLICT``. The lineage check runs under
    the same lock acquisition as eviction/dedup/insert, so a concurrent
    submit cannot slip a same-lineage job between check and insert.

    Only ``running`` and ``completed`` jobs dedup a resubmit of the same
    (project, branch, base_ref) key. Terminal ``cancelled``/``failed``/
    ``cancelled_after_registration`` jobs are evicted so a resubmit starts
    a fresh job with a new ``job_id`` and fresh cancel event/thread.
    Before starting the new worker, any evicted worker thread still
    alive is joined with a bounded wait (the core's lineage-lock
    timeout) so the new worker does not contend for a lock the old
    worker still holds.
    """
    key = _preparation_job_key(project, branch, base_ref)
    with _PREPARATION_JOBS_LOCK:
        # Lineage check before eviction: ``cancelled_after_registration``
        # is evicted below but still blocks lineage (durable candidate),
        # so it must be visible to the check.
        if _lineage_conflict_for_locked(project, branch, base_ref) is not None:
            return None
        _evict_terminal_preparation_jobs_locked()
        existing = _PREPARATION_JOBS.get(key)
        if existing is not None:
            return existing
        job: dict[str, Any] = {
            "job_id": f"candidate-prep-{uuid.uuid4().hex[:16]}",
            "status": "running",
            "project": project,
            "branch": branch,
            "base_ref": base_ref,
            "phase": "resolving",
            "phases": ["resolving"],
            "cancel_event": threading.Event(),
            "result": None,
            "error": None,
            "project_id": None,
            "thread": None,
        }
        _PREPARATION_JOBS[key] = job
        _PREPARATION_JOB_ARCHIVE[job["job_id"]] = job
        # Bounded wait for evicted workers still unwinding; the lock is
        # released inside the helper so they can settle their state.
        _join_alive_worker_threads_locked(time.monotonic() + 30.0, project=project, branch=branch)
        thread = threading.Thread(
            target=_run_candidate_preparation_job,
            args=(job,),
            name=f"candidate-prep-{job['job_id']}",
            daemon=True,
        )
        job["thread"] = thread
        try:
            thread.start()
        except BaseException:
            # Roll back the half-registered job under the lock so a
            # failed start never dedups or blocks future submits.
            if _PREPARATION_JOBS.get(key) is job:
                del _PREPARATION_JOBS[key]
            _PREPARATION_JOB_ARCHIVE.pop(job["job_id"], None)
            raise
    return job


def _find_candidate_preparation_job(job_id: str) -> dict[str, Any] | None:
    with _PREPARATION_JOBS_LOCK:
        return _PREPARATION_JOB_ARCHIVE.get(job_id)


def _reset_project_registry_caches() -> bool:
    """Reset both registry singletons; report partial failure explicitly."""
    ok = True
    try:
        from app.workspace.registry import reset_registry

        reset_registry()
    except Exception:
        logger.exception("App workspace registry cache reset failed")
        ok = False
    try:
        from examples.mcp_server.mcp_infra.adapters.workspace import (
            reset_workspace_registry_cache,
        )

        reset_workspace_registry_cache()
    except Exception:
        logger.exception("MCP workspace registry cache reset failed")
        ok = False
    return ok


def recover_registry_journals_at_startup() -> list[dict[str, Any]]:
    """Best-effort crash recovery for the workspace-registry namespace.

    ``integrate_file`` persists a journal before mutating a registry file;
    a process killed mid-write leaves a pending journal that blocks all
    later registry writes until ``supervisor_recover_integrations`` is
    called manually.  ``recover_pending`` is idempotent (per-target flock,
    journal revalidation under the lock, fail-closed retention of unsafe
    or malformed journals) and scoped to the exact journal namespace of
    the registry config directory, so running it once at startup is safe
    and never touches other projects' journals.  Any failure here is
    logged and swallowed: startup must not fail because a previous crash
    left a journal that needs manual intervention.
    """
    try:
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
        results = recover_pending(config_dir, journal_root)
    except Exception:
        logger.exception("Startup registry journal recovery failed; continuing")
        return []
    for item in results:
        logger.warning(
            "Startup registry journal recovery: %s status=%s retained=%s",
            item.relative_path,
            item.status,
            item.journal_retained,
        )
    return [
        {
            "path": item.relative_path,
            "status": item.status,
            "journal_retained": item.journal_retained,
        }
        for item in results
    ]


def _registration_visibility(
    result_project_id: str,
    result_root: str,
) -> dict[str, Any]:
    """Check whether the newly persisted project is visible to live tools."""
    try:
        info = _get_workspace_registry().project_info(result_project_id)
    except Exception:
        return {
            "usable": False,
            "visibility_error": "PROJECT_NOT_VISIBLE_AFTER_REGISTRATION",
        }

    visible: dict[str, Any] = {
        "project_id": result_project_id,
        # Use the registry-relative root already validated/persisted by the
        # control plane.  The workspace registry returns an absolute host path;
        # do not echo that through ChatGPT-facing tooling.
        "root": result_root,
    }
    if isinstance(info.get("parent"), str) and info["parent"]:
        visible["parent"] = info["parent"]
    return {"usable": True, "visible_project": visible}


def _register_project_impl(
    project_id: str,
    root: str,
    project_type: str,
    description: str,
    tags: list[str] | None,
    parent: str | None,
    persist_to_source: bool,
    root_selector: str,
) -> dict[str, Any]:
    tool = "supervisor_register_project"
    try:
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
        result = register_project(
            config_dir=config_dir,
            journal_root=journal_root,
            project_id=project_id,
            root=root,
            root_selector=root_selector,
            project_type=project_type,
            description=description,
            tags=tags,
            parent=parent,
            persist_to_source=persist_to_source,
        )
    except ProjectRegistrationError as exc:
        return tool_error(
            tool=tool,
            code=exc.code,
            message=exc.message,
            retryable=False,
        )
    except SupervisorIntegrationError as exc:
        return _integration_error(tool, exc)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Workspace registry control plane is misconfigured.",
            retryable=False,
        )
    except (OSError, UnicodeError) as exc:
        return _supervisor_io_error(
            tool,
            exc,
            "Project registration could not be persisted.",
        )

    cache_reset = _reset_project_registry_caches()
    payload: dict[str, Any] = {
        "project_id": result.project_id,
        "root": result.root,
        "root_selector": result.root_selector,
        "type": result.project_type,
        "description": result.description,
        "tags": result.tags,
        "parent": result.parent,
        "registry_hash": result.registry_hash,
        "storage": result.storage,
        "source_registry_mutated": result.storage == "source_registry",
        "cache_reset": cache_reset,
    }
    payload.update(_registration_visibility(result.project_id, result.root))
    return tool_success(tool=tool, result=payload)


def supervisor_register_project(
    project_id: str,
    root: str,
    project_type: str = "unknown",
    description: str = "",
    tags: list[str] | None = None,
    parent: str | None = None,
    persist_to_source: bool = False,
    root_selector: str = "default",
) -> dict[str, Any]:
    """Register one existing directory without dirtying source by default."""
    return run_tool(
        tool="supervisor_register_project",
        title="Supervisor register project",
        fn=lambda: _register_project_impl(
            project_id,
            root,
            project_type,
            description,
            tags,
            parent,
            persist_to_source,
            root_selector,
        ),
        success_text="Project registration completed.",
    )


def _reconcile_candidate_registry_impl(
    apply: bool,
    expected_runtime_sha256: str | None,
    expected_stale_count: int | None,
) -> dict[str, Any]:
    tool = "supervisor_reconcile_candidate_registry"
    try:
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Workspace registry control plane is misconfigured.",
            retryable=False,
        )

    correlation_id = uuid.uuid4().hex
    if apply:
        try:
            server_attr("get_audit_logger")().append_required(
                McpAuditEvent(
                    event_type="mcp.candidate_registry_reconcile_intent",
                    tool=tool,
                    action="reconcile_runtime_candidate_registry",
                    decision="allow",
                    reason="bounded metadata-only stale candidate registry cleanup",
                    metadata={
                        "correlation_id": correlation_id,
                        "expected_runtime_sha256": expected_runtime_sha256,
                        "expected_stale_count": expected_stale_count,
                        "workspace_bytes_mutated": False,
                        "source_registry_mutated": False,
                    },
                )
            )
        except AuditWriteError:
            return tool_error(
                tool=tool,
                code="AUDIT_UNAVAILABLE",
                message="Audit log unavailable; runtime registry cleanup refused.",
                retryable=True,
            )
    try:
        result = reconcile_runtime_candidate_registry(
            config_dir=config_dir,
            journal_root=journal_root,
            apply=apply,
            expected_runtime_sha256=expected_runtime_sha256,
            expected_stale_count=expected_stale_count,
        )
    except ProjectRegistrationError as exc:
        return tool_error(tool=tool, code=exc.code, message=exc.message, retryable=False)
    except SupervisorIntegrationError as exc:
        return _integration_error(tool, exc)
    except (OSError, UnicodeError) as exc:
        return _supervisor_io_error(tool, exc, "Runtime registry reconciliation failed.")

    result["cache_reset"] = _reset_project_registry_caches() if apply else False
    result["correlation_id"] = correlation_id
    if apply:
        try:
            server_attr("get_audit_logger")().append(
                McpAuditEvent(
                    event_type="mcp.candidate_registry_reconcile_success",
                    tool=tool,
                    action="reconcile_runtime_candidate_registry",
                    decision="allow",
                    reason="runtime candidate metadata reconciliation completed",
                    metadata=result,
                )
            )
        except Exception:
            pass
    return tool_success(tool=tool, result=result)


def supervisor_reconcile_candidate_registry(
    apply: bool = False,
    expected_runtime_sha256: str | None = None,
    expected_stale_count: int | None = None,
) -> dict[str, Any]:
    """Preview stale runtime candidate entries; apply only with exact preview leases."""
    return run_tool(
        tool="supervisor_reconcile_candidate_registry",
        title="Supervisor reconcile runtime candidate registry",
        fn=lambda: _reconcile_candidate_registry_impl(
            apply, expected_runtime_sha256, expected_stale_count
        ),
        success_text="Runtime candidate registry reconciliation completed.",
    )


def _unregister_project_impl(
    project_id: str,
    expected_root: str,
    expected_type: str,
    expected_root_selector: str,
) -> dict[str, Any]:
    tool = "supervisor_unregister_project"
    try:
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Workspace registry control plane is misconfigured.",
            retryable=False,
        )

    correlation_id = uuid.uuid4().hex
    try:
        server_attr("get_audit_logger")().append_required(
            McpAuditEvent(
                event_type="mcp.project_unregistration_intent",
                tool=tool,
                action="unregister_project",
                decision="allow",
                reason="guarded metadata-only project unregistration",
                metadata={
                    "project_id": project_id,
                    "expected_root": expected_root,
                    "expected_type": expected_type,
                    "expected_root_selector": expected_root_selector,
                    "correlation_id": correlation_id,
                    "workspace_bytes_mutated": False,
                },
            )
        )
    except AuditWriteError:
        return tool_error(
            tool=tool,
            code="AUDIT_UNAVAILABLE",
            message="Audit log unavailable; project unregistration refused.",
            retryable=True,
        )

    try:
        result = unregister_project_exact(
            config_dir=config_dir,
            journal_root=journal_root,
            project_id=project_id,
            expected_root=expected_root,
            expected_type=expected_type,
            expected_root_selector=expected_root_selector,
        )
    except ProjectRegistrationError as exc:
        return tool_error(
            tool=tool,
            code=exc.code,
            message=exc.message,
            retryable=False,
        )
    except SupervisorIntegrationError as exc:
        return _integration_error(tool, exc)
    except (OSError, UnicodeError) as exc:
        return _supervisor_io_error(
            tool,
            exc,
            "Project unregistration could not be persisted.",
        )

    cache_reset = _reset_project_registry_caches()
    payload = {
        "project_id": result.project_id,
        "root": result.root,
        "type": result.project_type,
        "registry_hash": result.registry_hash,
        "storage": result.storage,
        "already_absent": result.already_absent,
        "workspace_bytes_mutated": False,
        "cache_reset": cache_reset,
        "correlation_id": correlation_id,
    }
    try:
        server_attr("get_audit_logger")().append(
            McpAuditEvent(
                event_type="mcp.project_unregistration_success",
                tool=tool,
                action="unregister_project",
                decision="allow",
                reason="metadata-only project unregistration completed",
                metadata=payload,
            )
        )
    except Exception:
        pass
    return tool_success(tool=tool, result=payload)


def supervisor_unregister_project(
    project_id: str,
    expected_root: str,
    expected_type: str,
    expected_root_selector: str = "default",
) -> dict[str, Any]:
    """CAS-unregister one exact project entry without deleting workspace bytes."""
    return run_tool(
        tool="supervisor_unregister_project",
        title="Supervisor unregister project",
        fn=lambda: _unregister_project_impl(
            project_id,
            expected_root,
            expected_type,
            expected_root_selector,
        ),
        success_text="Project unregistration completed.",
    )


def prepare_candidate_clone(
    project: str,
    branch: str,
    base_ref: str | None = None,
    *,
    async_submit: bool = False,
) -> dict[str, Any]:
    """Create/recover a durable writeable candidate clone and register it.

    With ``async_submit=True`` the preparation runs on a background thread
    and this call returns immediately with ``{"job_id", "status":
    "running", "outcome": "started"}``; poll
    ``candidate_preparation_status`` for phase progress and
    ``candidate_preparation_cancel`` to request cancellation. Re-submitting
    the same (project, branch, base_ref) returns the existing job while it
    is running or completed; after a terminal cancellation or failure a
    new job is started. Job ids are process-local: a restart drops all
    tracked jobs and pre-restart ids report ``JOB_NOT_FOUND``; resubmit
    to recover (see the comment above ``_PREPARATION_JOBS``).
    """

    def _fn() -> dict[str, Any]:
        if async_submit:
            # Validate the branch up front so a bad request fails fast
            # instead of producing a doomed background job.
            try:
                _validate_candidate_branch(branch)
            except CandidateCloneError as exc:
                return tool_error(
                    tool="prepare_candidate_clone",
                    code=exc.code,
                    message=exc.message,
                    retryable=exc.retryable,
                    details=exc.details,
                )
            # The lineage check runs inside _submit under the same lock
            # as eviction/dedup/insert; a concurrent submit cannot slip
            # a same-lineage job between check and insert. The core
            # lineage lock remains the second line of defence.
            job = _submit_candidate_preparation_job(project, branch, base_ref)
            if job is None:
                # Lineage conflict: re-read the blocking job under the
                # lock for the error details.
                with _PREPARATION_JOBS_LOCK:
                    conflict = _lineage_conflict_for_locked(project, branch, base_ref)
                details: dict[str, Any] = {}
                if conflict is not None:
                    details = {
                        "job_id": conflict["job_id"],
                        "status": conflict["status"],
                    }
                return tool_error(
                    tool="prepare_candidate_clone",
                    code="CANDIDATE_PREPARATION_CONFLICT",
                    message=(
                        "a candidate preparation for this project and branch "
                        "already exists with a different base_ref"
                    ),
                    retryable=False,
                    details=details,
                )
            with _PREPARATION_JOBS_LOCK:
                snapshot = _preparation_job_snapshot(job)
            if snapshot["status"] != "running":
                return snapshot
            snapshot["outcome"] = "started"
            return snapshot
        config_dir = _resolve_registry_config_dir()
        journal_root = _journal_root_for_project("workspace-registry", config_dir)
        try:
            receipt = _prepare_candidate_clone(
                project,
                branch,
                base_ref,
                config_dir=config_dir,
                journal_root=journal_root,
            )
        except CandidateCloneError as exc:
            return tool_error(
                tool="prepare_candidate_clone",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )
        cache_reset = _reset_project_registry_caches()
        result = receipt.as_dict()
        result["cache_reset"] = cache_reset
        return result

    return run_tool(
        tool="prepare_candidate_clone",
        title="Prepare candidate clone",
        fn=_fn,
        success_text="Prepared candidate clone.",
    )


def candidate_preparation_status(job_id: str) -> dict[str, Any]:
    """Return phase progress and terminal result for one preparation job.

    Job ids are process-local: ids issued before a process restart are
    not tracked and report ``JOB_NOT_FOUND``.
    """

    def _fn() -> dict[str, Any]:
        job = _find_candidate_preparation_job(job_id)
        if job is None:
            return tool_error(
                tool="candidate_preparation_status",
                code="JOB_NOT_FOUND",
                message=f"candidate preparation job {job_id!r} is not tracked",
                retryable=False,
                details={"job_id": job_id},
            )
        return _preparation_job_snapshot(job)

    return run_tool(
        tool="candidate_preparation_status",
        title="Candidate preparation status",
        fn=_fn,
        success_text="Candidate preparation status.",
    )


def candidate_preparation_cancel(job_id: str) -> dict[str, Any]:
    """Request cancellation of one preparation job.

    Cancellation before the registration phase leaves no registry entry
    and cleans up any partial clone. Cancellation at or after registration
    keeps the registered candidate and reports
    ``cancelled_after_registration``. Cancelling a finished job is a
    no-op returning its terminal status.
    """

    def _fn() -> dict[str, Any]:
        job = _find_candidate_preparation_job(job_id)
        if job is None:
            return tool_error(
                tool="candidate_preparation_cancel",
                code="JOB_NOT_FOUND",
                message=f"candidate preparation job {job_id!r} is not tracked",
                retryable=False,
                details={"job_id": job_id},
            )
        with _PREPARATION_JOBS_LOCK:
            if job["status"] in {"completed", "failed", "cancelled"}:
                return _preparation_job_snapshot(job)
            if job["status"] == "cancelled_after_registration":
                return _preparation_job_snapshot(job)
            job["cancel_event"].set()
            if job.get("phase") == "registering":
                job["status"] = "cancelled_after_registration"
                job["cancelled_before_registration"] = False
            else:
                job["status"] = "cancelled"
                job["cancelled_before_registration"] = True
                job["project_id"] = None
            return _preparation_job_snapshot(job)

    return run_tool(
        tool="candidate_preparation_cancel",
        title="Cancel candidate preparation",
        fn=_fn,
        success_text="Candidate preparation cancellation requested.",
    )


async def _assert_no_open_candidate_pr_reference(
    *,
    token: str,
    owner: str,
    repo: str,
    expected_branch: str,
    expected_head_sha: str,
) -> None:
    """Fail closed when an open same-repo PR still references the candidate."""
    try:
        from examples.mcp_server.mcp_infra.adapters.remote import (
            _same_gitea_repo_from_pr_head,
            _server_gitea_client,
        )

        async with _server_gitea_client()(token) as client:
            for page in range(1, 21):
                raw = await client.list_pull_requests(
                    owner,
                    repo,
                    state="open",
                    limit=50,
                    page=page,
                )
                if not isinstance(raw, list) or any(
                    not isinstance(pr, dict) for pr in raw
                ):
                    raise CandidateCloneError(
                        "CHECK_FAILED",
                        "open pull request reference state is malformed",
                        retryable=True,
                        details={"reference_check": "gitea_open_pull_requests"},
                    )
                for pr in raw:
                    head = pr.get("head")
                    if not isinstance(head, dict):
                        continue
                    head_ref = str(head.get("ref") or "").strip()
                    head_sha = str(head.get("sha") or "").strip().lower()
                    # A Git commit may be shared by many independent branches.
                    # Cleanup removes this candidate workspace/ref, not every
                    # other branch pointing to the same immutable object. An
                    # clearly different *named* PR branch is independent.
                    # Gitea synthetic refs/pull/N/head and absent refs do not
                    # prove branch identity, so their SHA must stay fenced.
                    if head_ref != expected_branch:
                        if head_ref and not head_ref.startswith("refs/pull/"):
                            continue
                        if head_sha != expected_head_sha:
                            continue
                    same_repo = _same_gitea_repo_from_pr_head(
                        head,
                        owner=owner,
                        repo=repo,
                    )
                    if same_repo is False:
                        continue
                    if same_repo is None:
                        raise CandidateCloneError(
                            "WORKSPACE_CONTENDED",
                            "matching open pull request repository identity is unproven",
                            retryable=True,
                            details={
                                "reference_check": "gitea_open_pull_requests",
                                "pull_number": pr.get("number"),
                            },
                        )
                    reference_type = "head_sha"
                    if head_ref == expected_branch:
                        reference_type = (
                            "branch_and_head"
                            if head_sha == expected_head_sha
                            else "branch"
                        )
                    raise CandidateCloneError(
                        "WORKSPACE_CONTENDED",
                        "open pull request still references candidate cleanup target",
                        retryable=True,
                        details={
                            "reference_check": "gitea_open_pull_requests",
                            "pull_number": pr.get("number"),
                            "reference_type": reference_type,
                        },
                    )
                if len(raw) < 50:
                    return
            raise CandidateCloneError(
                "CHECK_FAILED",
                "open pull request reference scan exceeded safety bound",
                retryable=True,
                details={
                    "reference_check": "gitea_open_pull_requests",
                    "max_records": 1000,
                },
            )
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise CandidateCloneError(
            "CHECK_FAILED",
            "open pull request reference state could not be verified",
            retryable=True,
            details={
                "reference_check": "gitea_open_pull_requests",
                "error_class": type(exc).__name__,
            },
        ) from exc


def _candidate_pr_delivery_ref_matches(
    head_ref: str,
    pull_number: Any,
    *,
    expected_branch: str,
) -> bool:
    """Return whether a closed PR head ref proves it heads ``expected_branch``.

    True only for the original branch name or for Gitea's synthetic post-delete
    head ref ``refs/pull/<n>/head`` where ``<n>`` is exactly this PR's own
    number. Synthetic refs for another PR number, ``refs/pull/<n>/merge``,
    padded numbers, and any other head ref all return False so the caller keeps
    its fail-closed rejection.
    """
    if head_ref == expected_branch:
        return True
    if type(pull_number) is not int or pull_number < 1:
        return False
    prefix = "refs/pull/"
    suffix = "/head"
    if not head_ref.startswith(prefix) or not head_ref.endswith(suffix):
        return False
    digits = head_ref[len(prefix) : len(head_ref) - len(suffix)]
    return digits == str(pull_number)


async def _require_merged_candidate_pr_delivery(
    *,
    token: str,
    owner: str,
    repo: str,
    expected_branch: str,
    expected_head_sha: str,
) -> dict[str, Any]:
    """Require one closed merged same-repository PR for the exact candidate head.

    The head ref must be ``expected_branch`` or the exact synthetic Gitea pull
    request head ref ``refs/pull/<this PR number>/head`` that Gitea serves after
    the source branch is deleted. The synthetic form is only accepted when the
    PR number embedded in the ref is this PR's own number, the head SHA matches
    exactly, the PR is really merged, and the head repository is proven to be
    this same repository; anything else keeps the fail-closed rejection.
    """
    try:
        from examples.mcp_server.mcp_infra.adapters.remote import (
            _same_gitea_repo_from_pr_head,
            _server_gitea_client,
        )

        matching_unmerged: list[int] = []
        async with _server_gitea_client()(token) as client:
            for page in range(1, 21):
                raw = await client.list_pull_requests(
                    owner,
                    repo,
                    state="closed",
                    limit=50,
                    page=page,
                )
                if not isinstance(raw, list) or any(not isinstance(pr, dict) for pr in raw):
                    raise CandidateCloneError(
                        "CHECK_FAILED",
                        "closed pull request delivery state is malformed",
                        retryable=True,
                        details={"reference_check": "gitea_merged_pull_request"},
                    )
                for pr in raw:
                    head = pr.get("head")
                    if not isinstance(head, dict):
                        continue
                    head_ref = str(head.get("ref") or "").strip()
                    head_sha = str(head.get("sha") or "").strip().lower()
                    if not _candidate_pr_delivery_ref_matches(
                        head_ref,
                        pr.get("number"),
                        expected_branch=expected_branch,
                    ):
                        continue
                    if head_sha != expected_head_sha:
                        continue
                    same_repo = _same_gitea_repo_from_pr_head(head, owner=owner, repo=repo)
                    if same_repo is False:
                        continue
                    if same_repo is None:
                        raise CandidateCloneError(
                            "CHECK_FAILED",
                            "matching merged pull request repository identity is unproven",
                            retryable=True,
                            details={
                                "reference_check": "gitea_merged_pull_request",
                                "pull_number": pr.get("number"),
                            },
                        )
                    if pr.get("merged") is True:
                        return {
                            "pull_number": pr.get("number"),
                            "merge_commit_sha": pr.get("merge_commit_sha"),
                        }
                    number = pr.get("number")
                    if isinstance(number, int):
                        matching_unmerged.append(number)
                if len(raw) < 50:
                    break
            details: dict[str, Any] = {"reference_check": "gitea_merged_pull_request"}
            if matching_unmerged:
                details["closed_unmerged_pull_numbers"] = matching_unmerged[:20]
            raise CandidateCloneError(
                "CHECK_FAILED",
                "candidate head is not proven delivered by a merged same-repository pull request",
                retryable=False,
                details=details,
            )
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise CandidateCloneError(
            "CHECK_FAILED",
            "merged pull request delivery state could not be verified",
            retryable=True,
            details={
                "reference_check": "gitea_merged_pull_request",
                "error_class": type(exc).__name__,
            },
        ) from exc


async def _require_candidate_pr_supersession(
    *,
    token: str,
    owner: str,
    repo: str,
    expected_branch: str,
    expected_head_sha: str,
    supersession: tuple[int, int, str],
) -> dict[str, Any]:
    """Verify the revisions named by an operator's explicit replacement decision."""
    from examples.mcp_server.mcp_infra.adapters.remote import (
        _same_gitea_repo_from_pr_head,
        _server_gitea_client,
        _valid_commit_sha,
    )

    obsolete_number, replacement_number, replacement_sha = supersession

    def pr_head(pr: Any, number: int) -> dict[str, Any]:
        head = pr.get("head") if isinstance(pr, dict) else None
        if (
            not isinstance(head, dict)
            or type(pr.get("number")) is not int
            or pr["number"] != number
            or pr.get("state") != "closed"
            or _same_gitea_repo_from_pr_head(head, owner=owner, repo=repo) is not True
            or _valid_commit_sha(head.get("sha")) is None
        ):
            raise CandidateCloneError(
                "CHECK_FAILED", "supersession requires exact closed same-repository pull requests"
            )
        return head

    async def require_ancestor(client: Any, ancestor: str, descendant: str) -> None:
        if ancestor == descendant:
            return
        forward = await client.compare_commits(owner, repo, base=ancestor, head=descendant)
        reverse = await client.compare_commits(owner, repo, base=descendant, head=ancestor)
        ahead = forward.get("total_commits") if isinstance(forward, dict) else None
        behind = reverse.get("total_commits") if isinstance(reverse, dict) else None
        if type(ahead) is not int or ahead < 1 or type(behind) is not int or behind != 0:
            raise CandidateCloneError("CHECK_FAILED", "supersession ancestry is not proven")

    try:
        async with _server_gitea_client()(token) as client:
            obsolete = await client.get_pull_request(owner, repo, obsolete_number)
            obsolete_head = pr_head(obsolete, obsolete_number)
            ref = obsolete_head.get("ref")
            if (
                type(obsolete.get("merged")) is not bool
                or not isinstance(ref, str)
                or not _candidate_pr_delivery_ref_matches(
                    ref, obsolete_number, expected_branch=expected_branch
                )
                or (
                    ref != expected_branch
                    and obsolete_head.get("label") not in
                    (expected_branch, f"{owner}:{expected_branch}")
                )
            ):
                raise CandidateCloneError(
                    "CHECK_FAILED", "superseded pull request does not match the candidate branch"
                )
            obsolete_sha = obsolete_head["sha"].lower()
            await require_ancestor(client, obsolete_sha, expected_head_sha)

            replacement = await client.get_pull_request(owner, repo, replacement_number)
            replacement_head = pr_head(replacement, replacement_number)
            metadata = await client.get_repo(owner, repo)
            default = metadata.get("default_branch") if isinstance(metadata, dict) else None
            base = replacement.get("base")
            if (
                not isinstance(default, str)
                or not default
                or not isinstance(base, dict)
                or base.get("ref") != default
                or replacement.get("merged") is not True
                or _valid_commit_sha(replacement.get("merge_commit_sha")) != replacement_sha
            ):
                raise CandidateCloneError(
                    "CHECK_FAILED", "replacement merge is not proven on the default branch"
                )
            branch = await client.get_branch(owner, repo, default)
            commit = branch.get("commit") if isinstance(branch, dict) else None
            current = _valid_commit_sha(commit.get("id")) if isinstance(commit, dict) else None
            if current is None:
                raise CandidateCloneError("CHECK_FAILED", "current default branch head is unavailable")
            await require_ancestor(client, replacement_sha, current)
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise CandidateCloneError(
            "CHECK_FAILED", "pull request supersession could not be verified", retryable=True
        ) from exc
    return {
        "pull_number": replacement_number,
        "merge_commit_sha": replacement_sha,
        "superseded_head_sha": obsolete_sha,
        "superseding_head_sha": replacement_head["sha"].lower(),
        "delivery_default_branch": default,
    }


async def _require_delivered_bundle_pr(
    *, token: str, owner: str, repo: str, expected_branch: str, expected_head_sha: str,
) -> None:
    """Prove exact delivered bundle history against the current trusted default."""
    from examples.mcp_server.mcp_infra.adapters.remote import (
        _same_gitea_repo_from_pr_head,
        _server_gitea_client,
        _valid_commit_sha,
    )

    evidence = await _require_merged_candidate_pr_delivery(
        token=token, owner=owner, repo=repo,
        expected_branch=expected_branch, expected_head_sha=expected_head_sha,
    )
    number = evidence.get("pull_number")
    merge = _valid_commit_sha(evidence.get("merge_commit_sha"))
    if type(number) is not int or number <= 0 or merge is None:
        raise CandidateCloneError("CHECK_FAILED", "bundle delivery receipt is incomplete")
    try:
        async with _server_gitea_client()(token) as client:
            pr = await client.get_pull_request(owner, repo, number)
            metadata = await client.get_repo(owner, repo)
            default = metadata.get("default_branch") if isinstance(metadata, dict) else None
            head = pr.get("head") if isinstance(pr, dict) else None
            base = pr.get("base") if isinstance(pr, dict) else None
            if (
                not isinstance(head, dict) or not isinstance(base, dict)
                or pr.get("number") != number or pr.get("state") != "closed"
                or pr.get("merged") is not True
                or _valid_commit_sha(pr.get("merge_commit_sha")) != merge
                or _valid_commit_sha(head.get("sha")) != expected_head_sha
                or _same_gitea_repo_from_pr_head(head, owner=owner, repo=repo) is not True
                or not _candidate_pr_delivery_ref_matches(
                    head.get("ref", ""), number, expected_branch=expected_branch,
                )
                or (head.get("ref") != expected_branch and head.get("label") not in
                    (expected_branch, f"{owner}:{expected_branch}"))
                or default not in {"main", "master"} or base.get("ref") != default
            ):
                raise CandidateCloneError("CHECK_FAILED", "bundle PR identity or default delivery is unproven")

            async def default_head() -> str:
                branch = await client.get_branch(owner, repo, default)
                commit = branch.get("commit") if isinstance(branch, dict) else None
                current = _valid_commit_sha(commit.get("id")) if isinstance(commit, dict) else None
                if current is None:
                    raise CandidateCloneError("CHECK_FAILED", "bundle default head is unavailable")
                return current

            current = await default_head()
            for ancestor in {expected_head_sha, merge}:
                if ancestor == current:
                    continue
                forward = await client.compare_commits(owner, repo, base=ancestor, head=current)
                reverse = await client.compare_commits(owner, repo, base=current, head=ancestor)
                ahead = forward.get("total_commits") if isinstance(forward, dict) else None
                behind = reverse.get("total_commits") if isinstance(reverse, dict) else None
                if type(ahead) is not int or ahead < 1 or type(behind) is not int or behind != 0:
                    raise CandidateCloneError("CHECK_FAILED", "bundle delivery ancestry is unproven")
            if await default_head() != current:
                raise CandidateCloneError("CHECK_FAILED", "bundle default head changed", retryable=True)
    except CandidateCloneError:
        raise
    except Exception as exc:
        raise CandidateCloneError(
            "CHECK_FAILED", "bundle delivery could not be verified", retryable=True,
        ) from exc


async def candidate_adopt(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
) -> dict[str, Any]:
    """Adopt one proven same-repository legacy candidate into managed lineage metadata."""

    async def _run() -> dict[str, Any]:
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_adopt",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
                retryable=False,
            )
        except ValueError:
            return tool_error(
                tool="candidate_adopt",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
                retryable=False,
            )

        def _reference_guard() -> None:
            # Adoption is metadata-only: an open feature PR is valid preservation
            # evidence, not a destructive-reference blocker. Core adoption still
            # rejects dirty worktrees, active local task evidence, identity drift,
            # and any existing cleanup tombstone before writing metadata.
            return None

        def _bundle_delivery_guard() -> None:
            try:
                _username, clone_url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(clone_url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED", "trusted bundle source identity is unproven", retryable=True,
                ) from exc
            asyncio.run(_require_delivered_bundle_pr(
                token=token, owner=owner, repo=repo,
                expected_branch=expected_branch, expected_head_sha=expected_head_sha,
            ))

        try:
            receipt = await asyncio.to_thread(
                _adopt_candidate_lineage,
                project_id,
                expected_head_sha,
                expected_branch,
                source_project,
                config_dir=config_dir,
                journal_root=journal_root,
                reference_guard=_reference_guard,
                bundle_delivery_guard=_bundle_delivery_guard,
            )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_adopt",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        return tool_success(
            tool="candidate_adopt",
            result=receipt.as_dict(),
            success_text="Adopted candidate lineage.",
        )

    return await run_tool_async(
        tool="candidate_adopt",
        title="Candidate adopt",
        fn=_run,
        success_text="Adopted candidate lineage.",
    )


async def candidate_reconcile_lineage(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
) -> dict[str, Any]:
    """Reconcile stale mutable v1 candidate lineage after exact identity proof."""

    async def _run() -> dict[str, Any]:
        # Validate and canonicalize caller-controlled values before they can
        # enter the required audit record or filesystem lookup paths.
        if (
            not isinstance(project_id, str)
            or len(project_id) > 128
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", project_id) is None
        ):
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message="Candidate project id has an invalid format.",
                retryable=False,
            )
        if (
            not isinstance(expected_head_sha, str)
            or len(expected_head_sha) > 42
            or re.fullmatch(r"[0-9a-fA-F]{40}", expected_head_sha.strip()) is None
        ):
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message="Expected head must be a full commit SHA.",
                retryable=False,
            )
        validated_head_sha = expected_head_sha.strip().lower()
        if not isinstance(expected_branch, str) or len(expected_branch) > 161:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message="Expected branch must be a bounded string.",
                retryable=False,
            )
        try:
            validated_branch = _validate_candidate_branch(expected_branch)
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message=exc.message,
                retryable=False,
            )
        if (
            not isinstance(expected_source_project, str)
            or len(expected_source_project) > 130
            or not expected_source_project.strip()
            or len(expected_source_project.strip()) > 128
        ):
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message="Expected source project must be a bounded non-empty string.",
                retryable=False,
            )
        try:
            source_project, source_root = _resolve_project(expected_source_project.strip())
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
                retryable=False,
            )
        except ValueError:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
                retryable=False,
            )

        correlation_id = uuid.uuid4().hex
        try:
            prior_summary = await asyncio.to_thread(
                _summarize_candidate_lineage_for_reconcile,
                project_id,
                config_dir=config_dir,
                expected_source_project=source_project,
            )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        audit_metadata = {
            "project_id": project_id,
            "expected_head_sha": validated_head_sha,
            "expected_branch": validated_branch,
            "expected_source_project": source_project,
            "correlation_id": correlation_id,
            "prior_metadata_summary": prior_summary,
        }
        try:
            server_attr("get_audit_logger")().append_required(
                McpAuditEvent(
                    event_type="mcp.candidate_lineage_reconcile_intent",
                    tool="candidate_reconcile_lineage",
                    action="candidate_reconcile_lineage",
                    decision="allow",
                    reason="guarded candidate lineage reconciliation",
                    metadata=audit_metadata,
                )
            )
        except AuditWriteError:
            return tool_error(
                tool="candidate_reconcile_lineage",
                code="AUDIT_UNAVAILABLE",
                message="audit log unavailable; candidate lineage reconciliation refused",
                retryable=True,
            )

        def _reference_guard() -> None:
            # Metadata-only reconciliation: prove clean exact identity under lock,
            # but do not remove/move candidate files or Git refs.
            return None

        try:
            receipt = await asyncio.to_thread(
                _reconcile_candidate_lineage,
                project_id,
                validated_head_sha,
                validated_branch,
                source_project,
                config_dir=config_dir,
                journal_root=journal_root,
                reference_guard=_reference_guard,
            )
        except CandidateCloneError as exc:
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_lineage_reconcile_failure",
                        tool="candidate_reconcile_lineage",
                        action="candidate_reconcile_lineage",
                        decision="deny",
                        reason=exc.code,
                        metadata={**audit_metadata, "error_code": exc.code},
                    )
                )
            except Exception:
                pass
            return tool_error(
                tool="candidate_reconcile_lineage",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        result = receipt.as_dict()
        try:
            server_attr("get_audit_logger")().append(
                McpAuditEvent(
                    event_type="mcp.candidate_lineage_reconcile_success",
                    tool="candidate_reconcile_lineage",
                    action="candidate_reconcile_lineage",
                    decision="allow",
                    reason="guarded candidate lineage reconciliation completed",
                    metadata={**audit_metadata, "result": result},
                )
            )
        except Exception:
            pass
        return tool_success(
            tool="candidate_reconcile_lineage",
            result=result,
            success_text="Reconciled candidate lineage.",
        )

    return await run_tool_async(
        tool="candidate_reconcile_lineage",
        title="Candidate reconcile lineage",
        fn=_run,
        success_text="Reconciled candidate lineage.",
    )


def candidate_verifier_retention_inventory(
    source_project: str,
    max_rows: int = 50,
    after_project_id: str | None = None,
) -> dict[str, Any]:
    """Observe historical generated verifier roots for one registered source.

    Read-only, bounded non-atomic review queue. Does not grant deletion
    authority, attest delivery, lock quiescence or calculate freed bytes.
    Replay only through normal guarded candidate_cleanup with fresh proof.
    Pagination uses a lexicographic project ID cursor, not a mutation lease.
    """
    tool = "candidate_verifier_retention_inventory"

    def _run() -> dict[str, Any]:
        try:
            source, _root = _resolve_project(source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(tool=tool, code="PROJECT_NOT_FOUND", message="Source project unavailable.")
        except ValueError:
            return tool_error(tool=tool, code="INVALID_INPUT", message="Registry configuration unavailable.")
        try:
            result = inventory_verifier_retention(
                config_dir=config_dir, journal_root=journal_root, source_project=source,
                max_rows=max_rows, after_project_id=after_project_id,
            )
        except ValueError:
            return tool_error(tool=tool, code="INVALID_INPUT", message="Invalid inventory request.")
        return tool_success(tool=tool, result=result, success_text="Observed historical verifier roots.")

    return run_tool(tool=tool, title="Observe historical verifier roots", fn=_run,
                    success_text="Observed historical verifier roots.")


async def candidate_cleanup_abort_legacy_prepared(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    expected_legacy_root: str,
    expected_tombstone_sha256: str | None = None,
    apply: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    """Inspect or archive one pre-CAS legacy cleanup journal; never remove Git data."""

    async def _run() -> dict[str, Any]:
        try:
            source_project, _source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_cleanup_abort_legacy_prepared",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or unavailable.",
            )
        except ValueError:
            return tool_error(
                tool="candidate_cleanup_abort_legacy_prepared",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
            )

        audit_metadata = {
            "project_id": project_id,
            "expected_head_sha": expected_head_sha,
            "expected_branch": expected_branch,
            "expected_source_project": source_project,
            "expected_legacy_root": expected_legacy_root,
            "expected_tombstone_sha256": expected_tombstone_sha256,
            "reason": reason,
            "correlation_id": uuid.uuid4().hex,
        }

        def _required_audit_guard() -> None:
            try:
                server_attr("get_audit_logger")().append_required(
                    McpAuditEvent(
                        event_type="mcp.candidate_legacy_cleanup_abort_intent",
                        tool="candidate_cleanup_abort_legacy_prepared",
                        action="archive_prepared_legacy_tombstone",
                        decision="allow",
                        reason="operator-authorized journal-only recovery",
                        metadata=audit_metadata,
                    )
                )
            except AuditWriteError as exc:
                raise CandidateCloneError(
                    "AUDIT_UNAVAILABLE",
                    "mandatory audit unavailable; legacy cleanup recovery refused",
                    retryable=True,
                ) from exc

        try:
            result = await asyncio.to_thread(
                _abort_legacy_prepared_cleanup,
                project_id=project_id,
                expected_head_sha=expected_head_sha,
                expected_branch=expected_branch,
                expected_source_project=source_project,
                expected_legacy_root=expected_legacy_root,
                expected_tombstone_sha256=expected_tombstone_sha256,
                apply=apply,
                reason=reason,
                reference_guard=_required_audit_guard if apply else None,
                config_dir=config_dir,
                journal_root=journal_root,
            )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_cleanup_abort_legacy_prepared",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        if apply and result.get("outcome") == "archived":
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_legacy_cleanup_abort_success",
                        tool="candidate_cleanup_abort_legacy_prepared",
                        action="archive_prepared_legacy_tombstone",
                        decision="allow",
                        reason="journal-only legacy cleanup recovery completed",
                        metadata=audit_metadata,
                    )
                )
            except Exception:
                pass
        return tool_success(
            tool="candidate_cleanup_abort_legacy_prepared",
            result=result,
            success_text="Legacy cleanup journal inspected or archived.",
        )

    return await run_tool_async(
        tool="candidate_cleanup_abort_legacy_prepared",
        title="Legacy cleanup journal recovery",
        fn=_run,
        success_text="Legacy cleanup journal inspected or archived.",
    )


async def candidate_archive_terminal_legacy_handoff(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    preserved_ref: str,
    expected_plan_sha256: str,
    reason: str,
    acknowledge: bool = False,
    superseded_pull_number: int | None = None,
    superseding_pull_number: int | None = None,
    expected_superseding_merge_sha: str | None = None,
) -> dict[str, Any]:
    """Archive a proven terminal legacy handoff; does NOT delete a candidate.

    An exact historical plan fingerprint is required. Terminal proof combines
    a merged same-repository PR, no matching open PR, and zero fleet leases,
    with mandatory audit. For an explicitly reviewed replacement, supply
    both PR numbers and the exact replacement merge SHA. The reason is the
    operator's delivery attestation; the gateway verifies the PR identities
    and ancestry. Normal candidate_cleanup still owns deletion.
    """

    async def _run() -> dict[str, Any]:
        tool = "candidate_archive_terminal_legacy_handoff"
        if acknowledge is not True:
            return tool_error(
                tool=tool,
                code="POLICY_DENIED",
                message="Explicit acknowledge=true is required for historical task reconciliation.",
            )
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool=tool, code="PROJECT_NOT_FOUND", message="Source project unavailable."
            )
        except ValueError:
            return tool_error(
                tool=tool, code="INVALID_INPUT", message="Registry journal is misconfigured."
            )

        supplied = (superseded_pull_number, superseding_pull_number, expected_superseding_merge_sha)
        supersession = None
        if any(value is not None for value in supplied):
            if (
                type(superseded_pull_number) is not int
                or superseded_pull_number < 1
                or type(superseding_pull_number) is not int
                or superseding_pull_number < 1
                or superseded_pull_number == superseding_pull_number
                or not isinstance(expected_superseding_merge_sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", expected_superseding_merge_sha)
                or not re.fullmatch(r"[0-9a-f]{40}", expected_head_sha)
            ):
                return tool_error(
                    tool=tool,
                    code="INVALID_INPUT",
                    message="Supersession requires two distinct PR numbers and exact lowercase SHAs.",
                )
            supersession = (
                superseded_pull_number, superseding_pull_number, expected_superseding_merge_sha
            )

        correlation_id = uuid.uuid4().hex
        audit_written = False
        evidence: dict[str, Any] = {
            "project_id": project_id,
            "head": expected_head_sha,
            "branch": expected_branch,
            "source_project": source_project,
            "preserved_ref": preserved_ref,
            "plan_sha256": expected_plan_sha256,
            "reason": reason,
            "correlation_id": correlation_id,
        }

        async def _prove_terminal() -> None:
            try:
                _user, url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "trusted source Git identity is unavailable",
                    retryable=True,
                ) from exc
            identity = {
                "token": token,
                "owner": owner,
                "repo": repo,
                "expected_branch": expected_branch,
                "expected_head_sha": expected_head_sha,
            }
            if supersession is None:
                delivery = await _require_merged_candidate_pr_delivery(**identity)
            else:
                delivery = await _require_candidate_pr_supersession(
                    **identity, supersession=supersession
                )
                supersession_evidence = {
                    "delivery_attestation": "explicit_operator_supersession",
                    "superseded_pull_number": supersession[0],
                    "superseded_head_sha": delivery["superseded_head_sha"],
                    "superseding_head_sha": delivery["superseding_head_sha"],
                    "delivery_default_branch": delivery["delivery_default_branch"],
                }
                if audit_written and any(
                    evidence.get(key) != value for key, value in supersession_evidence.items()
                ):
                    raise CandidateCloneError(
                        "CHECK_FAILED", "supersession proof changed during archival"
                    )
                evidence.update(supersession_evidence)
            if (
                type(delivery.get("pull_number")) is not int
                or not isinstance(delivery.get("merge_commit_sha"), str)
                or not re.fullmatch(r"[0-9a-fA-F]{40}", delivery["merge_commit_sha"])
            ):
                raise CandidateCloneError(
                    "CHECK_FAILED", "merged delivery receipt has no exact merge identity"
                )
            await _assert_no_open_candidate_pr_reference(
                token=token,
                owner=owner,
                repo=repo,
                expected_branch=expected_branch,
                expected_head_sha=expected_head_sha,
            )
            fleet = await get_fleet_runtime()
            if fleet is None:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "fleet state unavailable; terminal proof denied",
                    retryable=True,
                )
            snapshot = await fleet.fleet_status(
                job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
            )
            counts = snapshot.get("counts")
            leases = snapshot.get("leases")
            if (
                not isinstance(counts, dict)
                or not counts
                or any(type(v) is not int or v != 0 for v in counts.values())
                or not isinstance(leases, list)
                or leases
            ):
                raise CandidateCloneError(
                    "WORKSPACE_CONTENDED",
                    "active or unverified fleet task/lease prevents legacy archival",
                    details={"reference_check": "fleet_terminal_state"},
                )
            evidence["delivery_pull_number"] = delivery["pull_number"]
            evidence["delivery_merge_commit_sha"] = delivery["merge_commit_sha"]

        # The process FleetRuntime is owned by the MCP event loop. Archival
        # itself runs in a worker thread to keep the loop responsive, but
        # terminal proofs MUST execute on the owning loop, not asyncio.run()
        # in a fresh thread-local loop.
        owner_loop = asyncio.get_running_loop()

        def _terminal_guard() -> None:
            nonlocal audit_written
            proof = asyncio.run_coroutine_threadsafe(_prove_terminal(), owner_loop)
            try:
                proof.result(timeout=60)
            except CandidateCloneError:
                proof.cancel()
                raise
            except Exception as exc:
                proof.cancel()
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "terminal task/delivery evidence cannot be verified",
                    retryable=True,
                    details={"error_class": type(exc).__name__},
                ) from exc
            if not audit_written:
                try:
                    server_attr("get_audit_logger")().append_required(
                        McpAuditEvent(
                            event_type="mcp.candidate_legacy_handoff_archive_intent",
                            tool=tool,
                            action="archive_terminal_legacy_handoff",
                            decision="allow",
                            reason="exact delivered legacy candidate terminal reconciliation",
                            metadata=evidence,
                        )
                    )
                except AuditWriteError as exc:
                    raise CandidateCloneError(
                        "AUDIT_UNAVAILABLE",
                        "mandatory handoff archive audit unavailable",
                        retryable=True,
                    ) from exc
                audit_written = True

        try:
            with cleanup_remote_resolution_scope():
                archive = await asyncio.to_thread(
                    _archive_terminal_legacy_handoff,
                    project_id,
                    expected_head_sha,
                    expected_branch,
                    source_project,
                    preserved_ref,
                    expected_plan_sha256,
                    reason,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    terminal_guard=_terminal_guard,
                    supersession=supersession,
                )
        except CandidateCloneError as exc:
            return tool_error(
                tool=tool,
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        try:
            server_attr("get_audit_logger")().append(
                McpAuditEvent(
                    event_type="mcp.candidate_legacy_handoff_archive_success",
                    tool=tool,
                    action="archive_terminal_legacy_handoff",
                    decision="allow",
                    reason="archived legacy plan and status before candidate cleanup",
                    metadata={**evidence, "archive_name": archive["archive_name"]},
                )
            )
        except Exception:
            pass
        return tool_success(tool=tool, result=archive)

    return await run_tool_async(
        tool="candidate_archive_terminal_legacy_handoff",
        title="Archive terminal legacy candidate handoff",
        fn=_run,
        success_text="Legacy handoff durably archived.",
    )


async def candidate_cleanup(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    preserved_ref: str | None = None,
    abandon_unmodified: bool = False,
    equivalent_merge: dict[str, str] | None = None,
    tree_equivalent: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Guarded cleanup of delivered or explicitly proven redundant candidates."""

    async def _run() -> dict[str, Any]:
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_cleanup",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
                retryable=False,
            )
        except ValueError:
            return tool_error(
                tool="candidate_cleanup",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
                retryable=False,
            )

        if type(abandon_unmodified) is not bool or (abandon_unmodified and preserved_ref is not None):
            return tool_error(
                tool="candidate_cleanup", code="INVALID_INPUT",
                message="abandon_unmodified must be boolean and cannot be combined with preserved_ref",
            )
        try:
            proof = validate_equivalent_merge(equivalent_merge)
        except CandidateCloneError as exc:
            return tool_error(tool="candidate_cleanup", code=exc.code, message=exc.message)
        if proof is not None and (abandon_unmodified or preserved_ref is not None):
            return tool_error(
                tool="candidate_cleanup", code="INVALID_INPUT",
                message="equivalent_merge cannot be combined with other cleanup modes",
            )
        try:
            tree_proof = validate_tree_equivalent(tree_equivalent)
        except CandidateCloneError as exc:
            return tool_error(tool="candidate_cleanup", code=exc.code, message=exc.message)
        if tree_proof is not None and (
            abandon_unmodified or proof is not None or preserved_ref is not None
        ):
            return tool_error(
                tool="candidate_cleanup", code="INVALID_INPUT",
                message="tree_equivalent cannot be combined with other cleanup modes",
            )
        audit_written = False
        correlation_id = uuid.uuid4().hex
        audit_metadata: dict[str, Any] = {
            "project_id": project_id,
            "expected_head_sha": expected_head_sha,
            "expected_branch": expected_branch,
            "expected_source_project": source_project,
            "preserved_ref": preserved_ref,
            "preservation_mode": (
                "equivalent_merge" if proof is not None
                else "tree_equivalent" if tree_proof is not None
                else "abandon_unmodified" if abandon_unmodified
                else "archive_ref" if preserved_ref is not None
                else "merged_pull_request"
            ),
            "correlation_id": correlation_id,
        }

        if proof is not None:
            audit_metadata["equivalent_merge"] = proof
        if tree_proof is not None:
            audit_metadata["tree_equivalent"] = tree_proof
        delivery_guard = None
        if preserved_ref is None and not abandon_unmodified and proof is None and tree_proof is None:

            def _delivery_guard() -> None:
                try:
                    _username, clone_url, token = _resolve_trusted_remote(source_root)
                    _host, owner, repo = _parse_gitea_remote(clone_url)
                except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                    raise CandidateCloneError(
                        "CHECK_FAILED",
                        "trusted candidate source remote identity could not be verified",
                        retryable=True,
                        details={"reference_check": "trusted_gitea_remote"},
                    ) from exc

                evidence = asyncio.run(
                    _require_merged_candidate_pr_delivery(
                        token=token,
                        owner=owner,
                        repo=repo,
                        expected_branch=expected_branch,
                        expected_head_sha=expected_head_sha,
                    )
                )
                audit_metadata["delivery_pull_number"] = evidence.get("pull_number")
                merge_commit_sha = evidence.get("merge_commit_sha")
                if merge_commit_sha:
                    audit_metadata["delivery_merge_commit_sha"] = merge_commit_sha

            delivery_guard = _delivery_guard

        owner_loop = asyncio.get_running_loop()

        async def _prove_idle_fleet() -> None:
            # Fleet leases do not yet carry a proven candidate identity.
            # Reuse the conservative idle proof of legacy archival rather
            # than guessing that an unrelated-looking task is safe.
            fleet = await get_fleet_runtime()
            if fleet is None:
                raise CandidateCloneError(
                    "CHECK_FAILED", "fleet state unavailable; equivalent merge cleanup refused",
                    retryable=True,
                )
            snapshot = await fleet.fleet_status(
                job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
            )
            counts, leases = snapshot.get("counts"), snapshot.get("leases")
            if (
                not isinstance(counts, dict) or not counts
                or any(type(v) is not int or v != 0 for v in counts.values())
                or not isinstance(leases, list) or leases
            ):
                raise CandidateCloneError(
                    "WORKSPACE_CONTENDED", "active or unverified fleet lease prevents equivalent merge cleanup",
                    details={"reference_check": "fleet_idle_state"},
                )

        def _reference_guard() -> None:
            nonlocal audit_written
            try:
                _username, clone_url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(clone_url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "trusted candidate source remote identity could not be verified",
                    retryable=True,
                    details={"reference_check": "trusted_gitea_remote"},
                ) from exc

            asyncio.run(
                _assert_no_open_candidate_pr_reference(
                    token=token,
                    owner=owner,
                    repo=repo,
                    expected_branch=expected_branch,
                    expected_head_sha=expected_head_sha,
                )
            )

            if proof is not None or tree_proof is not None:
                future = asyncio.run_coroutine_threadsafe(_prove_idle_fleet(), owner_loop)
                try:
                    future.result(timeout=60)
                except CandidateCloneError:
                    future.cancel()
                    raise
                except Exception as exc:
                    future.cancel()
                    raise CandidateCloneError(
                        "CHECK_FAILED", "discard fleet proof unavailable", retryable=True,
                    ) from exc
                audit_metadata["fleet_idle_verified"] = True

            if not audit_written:
                try:
                    server_attr("get_audit_logger")().append_required(
                        McpAuditEvent(
                            event_type="mcp.candidate_destructive_intent",
                            tool="candidate_cleanup",
                            action="candidate_cleanup",
                            decision="allow",
                            reason="guarded candidate cleanup",
                            metadata=audit_metadata,
                        )
                    )
                except AuditWriteError as exc:
                    raise CandidateCloneError(
                        "AUDIT_UNAVAILABLE",
                        "audit log unavailable; candidate cleanup refused",
                        retryable=True,
                    ) from exc
                audit_written = True

        def _observe_retired_preservation(evidence: dict[str, str]) -> None:
            # Core supplies fresh exact default ancestry evidence only for
            # completed source transactions; bind it to required intent audit.
            audit_metadata["retired_preservation"] = dict(evidence)

        try:
            with cleanup_remote_resolution_scope():
                receipt = await asyncio.to_thread(
                    _candidate_cleanup,
                    project_id,
                    expected_head_sha,
                    expected_branch,
                    source_project,
                    preserved_ref,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    reference_guard=_reference_guard,
                    delivery_guard=delivery_guard,
                    abandon_unmodified=abandon_unmodified,
                    equivalent_merge=proof,
                    tree_equivalent=tree_proof,
                    retired_preservation_observer=_observe_retired_preservation if preserved_ref else None,
                )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_cleanup",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        result = receipt.as_dict()
        cache_receipt = result.get("verifier_cache_cleanup")
        if cache_receipt is not None:
            audit_metadata["verifier_cache_cleanup"] = cache_receipt
        cache_persisted = result.get("verifier_cache_receipt_persisted")
        if cache_persisted is not None:
            audit_metadata["verifier_cache_receipt_persisted"] = cache_persisted

        if audit_written:
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_destructive_success",
                        tool="candidate_cleanup",
                        action="candidate_cleanup",
                        decision="allow",
                        reason="guarded candidate cleanup completed",
                        metadata=audit_metadata,
                    )
                )
            except Exception:
                pass

        cache_reset = _reset_project_registry_caches()
        result["cache_reset"] = cache_reset
        cache_state = cache_receipt.get("state") if isinstance(cache_receipt, dict) else None
        warnings = (
            ["Candidate delivery is complete; verifier cache reclamation or its durable receipt "
             "remains unverified. Reconcile the exact terminal candidate cleanup before retrying."]
            if cache_state in {"busy", "deferred_unsafe", "deferred_journal"} or cache_persisted is False else None
        )
        return tool_success(
            tool="candidate_cleanup",
            result=result,
            success_text="Cleaned candidate clone.",
            warnings=warnings,
        )

    return await run_tool_async(
        tool="candidate_cleanup",
        title="Candidate cleanup",
        fn=_run,
        success_text="Cleaned candidate clone.",
    )


async def candidate_discard_untracked_file(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    relative_path: str,
    expected_sha256: str,
    expected_size: int,
    delivery_pr: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Archive and remove exactly one untracked file from an idle managed clone.

    With delivery_pr, preserve one exact open same-repo PR. Required keys:
    acknowledge=true (external writers quiescent), pull_number, head_sha,
    base_sha and base_branch. All original file/lease/audit fences apply.
    Without delivery_pr, the ordinary open-PR prohibition is unchanged.
    """

    async def _run() -> dict[str, Any]:
        try:
            active_pr = validate_batch_delivery_pr(delivery_pr, expected_branch)
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_discard_untracked_file", code=exc.code,
                message=exc.message, retryable=exc.retryable, details=exc.details,
            )
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_discard_untracked_file",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
            )
        except ValueError:
            return tool_error(
                tool="candidate_discard_untracked_file",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
            )

        audit_metadata = {
            "project_id": project_id,
            "expected_head_sha": expected_head_sha,
            "expected_branch": expected_branch,
            "expected_source_project": source_project,
            "path_sha256": hashlib.sha256(str(relative_path).encode("utf-8")).hexdigest(),
            "expected_sha256": expected_sha256,
            "expected_size": expected_size,
            "correlation_id": uuid.uuid4().hex,
        }
        if active_pr is not None:
            audit_metadata["delivery_pr"] = active_pr
        audit_written = False
        owner_loop = asyncio.get_running_loop()

        async def _prove_no_references() -> None:
            try:
                _username, clone_url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(clone_url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "trusted candidate source remote identity could not be verified",
                    retryable=True,
                ) from exc

            if active_pr is None:
                await _assert_no_open_candidate_pr_reference(
                    token=token,
                    owner=owner,
                    repo=repo,
                    expected_branch=expected_branch,
                    expected_head_sha=expected_head_sha,
                )
            else:
                remote_identity = {"remote_host": _host, "remote_owner": owner, "remote_repo": repo}
                if audit_written and any(audit_metadata.get(k) != v for k, v in remote_identity.items()):
                    raise CandidateCloneError("CHECK_FAILED", "trusted source Git identity changed during single-file discard")
                audit_metadata.update(remote_identity)
                await _prove_active_delivery_pr(
                    token=token, owner=owner, repo=repo, branch=expected_branch,
                    local_head=expected_head_sha, pull_number=active_pr["pull_number"],
                    pull_head=active_pr["head_sha"], base_branch=active_pr["base_branch"],
                    base_sha=active_pr["base_sha"],
                )
                fleet = await get_fleet_runtime()
                if fleet is None:
                    raise CandidateCloneError("CHECK_FAILED", "fleet state unavailable; single-file preservation refused")
                snapshot = await fleet.fleet_status(
                    job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
                )
                counts, leases = snapshot.get("counts"), snapshot.get("leases")
                if (
                    not isinstance(counts, dict)
                    or not counts
                    or any(type(v) is not int or v != 0 for v in counts.values())
                    or not isinstance(leases, list)
                    or leases
                ):
                    raise CandidateCloneError(
                        "WORKSPACE_CONTENDED", "active or unverified fleet task/lease prevents single-file preservation",
                    )
            if relative_path == ".ai-bridge/current-plan.md":
                # A legacy plan alone does not prove a terminal task. Require
                # the same authoritative zero-fleet proof as terminal archival,
                # but do not require source delivery before pre-delivery cleanup.
                fleet = await get_fleet_runtime()
                if fleet is None:
                    raise CandidateCloneError(
                        "CHECK_FAILED", "fleet state unavailable; legacy plan archival refused",
                        retryable=True,
                    )
                snapshot = await fleet.fleet_status(
                    job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
                )
                counts, leases = snapshot.get("counts"), snapshot.get("leases")
                if (
                    not isinstance(counts, dict)
                    or not counts
                    or any(type(v) is not int or v != 0 for v in counts.values())
                    or not isinstance(leases, list)
                    or leases
                ):
                    raise CandidateCloneError(
                        "WORKSPACE_CONTENDED",
                        "active or unverified fleet task/lease prevents legacy plan archival",
                        details={"reference_check": "fleet_idle_state"},
                    )

        def _reference_guard() -> None:
            nonlocal audit_written
            proof = asyncio.run_coroutine_threadsafe(_prove_no_references(), owner_loop)
            try:
                proof.result(timeout=60)
            except CandidateCloneError:
                proof.cancel()
                raise
            except Exception as exc:
                proof.cancel()
                raise CandidateCloneError(
                    "CHECK_FAILED", "candidate references cannot be verified",
                    retryable=True,
                    details={"error_class": type(exc).__name__},
                ) from exc
            if not audit_written:
                try:
                    server_attr("get_audit_logger")().append_required(
                        McpAuditEvent(
                            event_type="mcp.candidate_file_destructive_intent",
                            tool="candidate_discard_untracked_file",
                            action="candidate_discard_untracked_file",
                            decision="allow",
                            reason="exact untracked file verified; archive mandatory",
                            metadata=audit_metadata,
                        )
                    )
                except AuditWriteError as exc:
                    raise CandidateCloneError(
                        "AUDIT_UNAVAILABLE",
                        "required candidate file discard audit unavailable",
                        retryable=True,
                    ) from exc
                audit_written = True

        try:
            with cleanup_remote_resolution_scope():
                receipt = await asyncio.to_thread(
                    _discard_untracked_candidate_file,
                    project_id,
                    source_project,
                    expected_branch,
                    expected_head_sha,
                    relative_path,
                    expected_sha256,
                    expected_size,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    reference_guard=_reference_guard,
                    **({"delivery_pr": active_pr} if active_pr is not None else {}),
                )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_discard_untracked_file",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        if audit_written:
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_file_destructive_success",
                        tool="candidate_discard_untracked_file",
                        action="candidate_discard_untracked_file",
                        decision="allow",
                        reason="single archived untracked file discarded",
                        metadata={**audit_metadata, "archive_id": receipt["archive_id"]},
                    )
                )
            except Exception:
                pass
        return tool_success(
            tool="candidate_discard_untracked_file",
            result=receipt,
            success_text="Archived and discarded one untracked candidate file.",
        )

    return await run_tool_async(
        tool="candidate_discard_untracked_file",
        title="Candidate single untracked file discard",
        fn=_run,
        success_text="Archived and discarded one untracked candidate file.",
    )


async def _prove_active_delivery_pr(
    *, token: str, owner: str, repo: str, branch: str, local_head: str,
    pull_number: int, pull_head: str, base_branch: str, base_sha: str,
) -> None:
    """Prove exactly one permitted open PR, never exempt a whole branch."""
    from examples.mcp_server.mcp_infra.adapters.remote import (
        _same_gitea_repo_from_pr_head,
        _server_gitea_client,
    )

    def reject() -> None:
        raise CandidateCloneError(
            "WORKSPACE_CONTENDED", "exact active delivery PR identity or references changed",
            details={"reference_check": "active_delivery_pr", "pull_number": pull_number},
        )

    def verify(pr: Any) -> None:
        if not isinstance(pr, dict):
            reject()
        if pr.get("number") != pull_number or pr.get("state") != "open" or pr.get("merged") is not False:
            reject()
        for key, ref, sha in (("head", branch, pull_head), ("base", base_branch, base_sha)):
            side = pr.get(key)
            if (
                not isinstance(side, dict)
                or side.get("ref") != ref or side.get("sha") != sha
                or _same_gitea_repo_from_pr_head(side, owner=owner, repo=repo) is not True
            ):
                reject()

    async with _server_gitea_client()(token) as client:
        verify(await client.get_pull_request(owner, repo, pull_number))
        seen = False
        for page in range(1, 21):
            rows = await client.list_pull_requests(owner, repo, state="open", limit=50, page=page)
            if not isinstance(rows, list) or len(rows) > 50:
                reject()
            for pr in rows:
                if not isinstance(pr, dict):
                    reject()
                if pr.get("number") == pull_number:
                    if seen:
                        reject()
                    verify(pr)
                    seen = True
                    continue
                head = pr.get("head")
                if not isinstance(head, dict):
                    reject()
                ref, sha = head.get("ref"), head.get("sha")
                if not isinstance(ref, str) or not isinstance(sha, str):
                    reject()
                if ref != branch and not (
                    (not ref or ref.startswith("refs/pull/")) and sha in {local_head, pull_head}
                ):
                    continue
                if _same_gitea_repo_from_pr_head(head, owner=owner, repo=repo) is not False:
                    reject()
            if len(rows) < 50:
                break
        else:
            reject()
        if not seen:
            reject()
        for ref, sha in ((branch, pull_head), (base_branch, base_sha)):
            info = await client.get_branch(owner, repo, ref)
            if not isinstance(info, dict) or info.get("name") != ref:
                reject()
            commit = info.get("commit")
            if not isinstance(commit, dict) or commit.get("id") != sha:
                reject()
        verify(await client.get_pull_request(owner, repo, pull_number))


async def candidate_preserve_delivery_plan(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    expected_index_sha256: str,
    expected_status_sha256: str,
    expected_sha256: str,
    expected_size: int,
    pull_number: int,
    expected_pull_head_sha: str,
    expected_pull_base_sha: str,
    expected_pull_base_branch: str,
    acknowledge: bool = False,
    receipt_only: bool = False,
) -> dict[str, Any]:
    """Archive a sole inactive legacy plan while preserving its exact open PR.

    Acknowledge=true attests external write planes are quiescent. Requires
    exact candidate/index/status/plan and same-repo PR head/base identities. The remote head and base must be local
    ancestors. No arbitrary path, PR/ref mutation, or candidate deletion.
    A partial/unknown receipt requires reconciliation, never blind retry.
    receipt_only=True reads exact historical archive evidence without dispatch,
    acknowledgement or remote proof. It never authorizes replay or delivery.
    """
    tool = "candidate_preserve_delivery_plan"

    async def _run() -> dict[str, Any]:
        if receipt_only is not True and acknowledge is not True:
            return tool_error(tool=tool, code="POLICY_DENIED",
                              message="Explicit acknowledge=true required for delivery plan preservation.")
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(tool=tool, code="PROJECT_NOT_FOUND", message="Source project unavailable.")
        except ValueError:
            return tool_error(tool=tool, code="INVALID_INPUT", message="Registry journal is misconfigured.")

        evidence = {
            "project_id": project_id, "source_project": source_project,
            "branch": expected_branch, "head": expected_head_sha,
            "index_sha256": expected_index_sha256, "status_sha256": expected_status_sha256,
            "plan_sha256": expected_sha256, "plan_size": expected_size,
            "pull_number": pull_number, "pull_head": expected_pull_head_sha,
            "pull_base": expected_pull_base_sha, "pull_base_branch": expected_pull_base_branch,
            "correlation_id": uuid.uuid4().hex,
        }
        owner_loop = asyncio.get_running_loop()
        audit_written = False

        async def prove() -> None:
            try:
                _user, url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError("CHECK_FAILED", "trusted source Git identity unavailable") from exc
            remote_identity = {"remote_host": _host, "remote_owner": owner, "remote_repo": repo}
            if audit_written and any(evidence.get(k) != v for k, v in remote_identity.items()):
                raise CandidateCloneError("CHECK_FAILED", "trusted source Git identity changed during preservation")
            evidence.update(remote_identity)
            await _prove_active_delivery_pr(
                token=token, owner=owner, repo=repo, branch=expected_branch, local_head=expected_head_sha,
                pull_number=pull_number, pull_head=expected_pull_head_sha,
                base_branch=expected_pull_base_branch, base_sha=expected_pull_base_sha,
            )
            fleet = await get_fleet_runtime()
            if fleet is None:
                raise CandidateCloneError("CHECK_FAILED", "fleet state unavailable; preservation refused")
            snapshot = await fleet.fleet_status(
                job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
            )
            counts, leases = snapshot.get("counts"), snapshot.get("leases")
            if (
                not isinstance(counts, dict) or not counts
                or any(type(v) is not int or v != 0 for v in counts.values())
                or not isinstance(leases, list) or leases
            ):
                raise CandidateCloneError(
                    "WORKSPACE_CONTENDED", "active or unverified fleet task/lease prevents preservation",
                )

        def guard() -> None:
            nonlocal audit_written
            if receipt_only is True:
                raise CandidateCloneError("POLICY_DENIED", "receipt observation cannot dispatch preservation")
            proof = asyncio.run_coroutine_threadsafe(prove(), owner_loop)
            try:
                proof.result(timeout=60)
            except CandidateCloneError:
                proof.cancel()
                raise
            except Exception as exc:
                proof.cancel()
                raise CandidateCloneError(
                    "CHECK_FAILED", "active delivery references cannot be verified",
                    retryable=True, details={"error_class": type(exc).__name__},
                ) from exc
            if not audit_written:
                try:
                    server_attr("get_audit_logger")().append_required(McpAuditEvent(
                        event_type="mcp.candidate_delivery_plan_preservation_intent",
                        tool=tool, action=tool, decision="allow",
                        reason="exact inactive legacy plan; preserve active delivery PR",
                        metadata=evidence,
                    ))
                except AuditWriteError as exc:
                    raise CandidateCloneError("AUDIT_UNAVAILABLE", "required preservation audit unavailable") from exc
                audit_written = True

        try:
            with cleanup_remote_resolution_scope():
                receipt = await asyncio.to_thread(
                    _preserve_active_delivery_plan,
                    project_id, source_project, expected_branch, expected_head_sha,
                    expected_index_sha256, expected_status_sha256, expected_sha256, expected_size,
                    pull_number, expected_pull_head_sha, expected_pull_base_sha, expected_pull_base_branch,
                    config_dir=config_dir, journal_root=journal_root, reference_guard=guard,
                    receipt_only=receipt_only,
                )
        except CandidateCloneError as exc:
            return tool_error(tool=tool, code=exc.code, message=exc.message,
                              retryable=exc.retryable, details=exc.details)
        if receipt_only is True:
            return tool_success(tool=tool, result=receipt, success_text="Observed historical preservation evidence.")
        try:
            server_attr("get_audit_logger")().append(McpAuditEvent(
                event_type="mcp.candidate_delivery_plan_preservation_success",
                tool=tool, action=tool, decision="allow", reason="legacy plan durably preserved",
                metadata={**evidence, "archive_id": receipt["archive_id"], "operation_id": receipt["operation_id"]},
            ))
        except Exception:
            pass
        return tool_success(tool=tool, result=receipt, success_text="Preserved legacy delivery plan.")

    return await run_tool_async(
        tool=tool, title="Observe delivery plan receipt" if receipt_only is True else "Preserve active delivery plan",
        fn=_run, success_text="Observed historical preservation evidence." if receipt_only is True
        else "Preserved legacy delivery plan.",
    )


async def candidate_discard_untracked_files(
    project_id: str,
    expected_head_sha: str,
    expected_branch: str,
    expected_source_project: str,
    expected_index_sha256: str,
    expected_status_sha256: str,
    files: list[dict[str, Any]],
    delivery_pr: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Archive and remove exactly 2..16 untracked files from an idle managed clone.

    With delivery_pr, preserve one exact open same-repo PR. Required keys:
    acknowledge=true (external writers quiescent), pull_number, head_sha,
    base_sha and base_branch. All original file/index/lease/audit fences apply.
    Without delivery_pr, the ordinary open-PR prohibition is unchanged.
    """

    async def _run() -> dict[str, Any]:
        try:
            active_pr = validate_batch_delivery_pr(delivery_pr, expected_branch)
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_discard_untracked_files", code=exc.code,
                message=exc.message, retryable=exc.retryable, details=exc.details,
            )
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_discard_untracked_files",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
            )
        except ValueError:
            return tool_error(
                tool="candidate_discard_untracked_files",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
            )

        audit_metadata = {
            "project_id": project_id,
            "expected_head_sha": expected_head_sha,
            "expected_branch": expected_branch,
            "expected_source_project": source_project,
            "expected_index_sha256": expected_index_sha256,
            "expected_status_sha256": expected_status_sha256,
            "file_count": len(files),
            "correlation_id": uuid.uuid4().hex,
        }
        if active_pr is not None:
            audit_metadata["delivery_pr"] = active_pr
        audit_written = False
        owner_loop = asyncio.get_running_loop()

        async def _prove_references() -> None:
            try:
                _username, clone_url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(clone_url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "trusted candidate source remote identity could not be verified",
                    retryable=True,
                ) from exc

            if active_pr is None:
                await _assert_no_open_candidate_pr_reference(
                    token=token,
                    owner=owner,
                    repo=repo,
                    expected_branch=expected_branch,
                    expected_head_sha=expected_head_sha,
                )
                return

            remote_identity = {"remote_host": _host, "remote_owner": owner, "remote_repo": repo}
            if audit_written and any(audit_metadata.get(k) != v for k, v in remote_identity.items()):
                raise CandidateCloneError("CHECK_FAILED", "trusted source Git identity changed during batch discard")
            audit_metadata.update(remote_identity)
            await _prove_active_delivery_pr(
                token=token, owner=owner, repo=repo, branch=expected_branch,
                local_head=expected_head_sha, pull_number=active_pr["pull_number"],
                pull_head=active_pr["head_sha"], base_branch=active_pr["base_branch"],
                base_sha=active_pr["base_sha"],
            )
            fleet = await get_fleet_runtime()
            if fleet is None:
                raise CandidateCloneError("CHECK_FAILED", "fleet state unavailable; batch preservation refused")
            snapshot = await fleet.fleet_status(
                job_status_fn=lambda job: server_attr("get_gateway_client")().job_status(job)
            )
            counts, leases = snapshot.get("counts"), snapshot.get("leases")
            if (
                not isinstance(counts, dict) or not counts
                or any(type(v) is not int or v != 0 for v in counts.values())
                or not isinstance(leases, list) or leases
            ):
                raise CandidateCloneError(
                    "WORKSPACE_CONTENDED", "active or unverified fleet task/lease prevents batch preservation",
                )

        def _reference_guard() -> None:
            nonlocal audit_written
            proof = asyncio.run_coroutine_threadsafe(_prove_references(), owner_loop)
            try:
                proof.result(timeout=60)
            except CandidateCloneError:
                proof.cancel()
                raise
            except Exception as exc:
                proof.cancel()
                raise CandidateCloneError(
                    "CHECK_FAILED", "candidate references cannot be verified",
                    retryable=True,
                    details={"error_class": type(exc).__name__},
                ) from exc
            if not audit_written:
                # The core validates the bounded batch before invoking this guard.
                audit_metadata["files"] = sorted(
                    ({
                        "path_sha256": hashlib.sha256(item["relative_path"].encode("ascii")).hexdigest(),
                        "expected_sha256": item["expected_sha256"],
                        "expected_size": item["expected_size"],
                    } for item in files),
                    key=lambda item: item["path_sha256"],
                )
                try:
                    server_attr("get_audit_logger")().append_required(
                        McpAuditEvent(
                            event_type="mcp.candidate_file_destructive_intent",
                            tool="candidate_discard_untracked_files",
                            action="candidate_discard_untracked_files",
                            decision="allow",
                            reason="exact untracked batch verified; archive-all mandatory",
                            metadata=audit_metadata,
                        )
                    )
                except AuditWriteError as exc:
                    raise CandidateCloneError(
                        "AUDIT_UNAVAILABLE",
                        "required candidate file discard audit unavailable",
                        retryable=True,
                    ) from exc
                audit_written = True

        try:
            with cleanup_remote_resolution_scope():
                receipt = await asyncio.to_thread(
                    _discard_untracked_candidate_files,
                    project_id,
                    source_project,
                    expected_branch,
                    expected_head_sha,
                    expected_index_sha256,
                    expected_status_sha256,
                    files,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    reference_guard=_reference_guard,
                    **({"delivery_pr": active_pr} if active_pr is not None else {}),
                )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_discard_untracked_files",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        if audit_written:
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_file_destructive_success",
                        tool="candidate_discard_untracked_files",
                        action="candidate_discard_untracked_files",
                        decision="allow",
                        reason="archived untracked batch discarded",
                        metadata={**audit_metadata, "operation_id": receipt["operation_id"]},
                    )
                )
            except Exception:
                pass
        return tool_success(
            tool="candidate_discard_untracked_files",
            result=receipt,
            success_text="Archived and discarded the exact untracked candidate file batch.",
        )

    return await run_tool_async(
        tool="candidate_discard_untracked_files",
        title="Candidate batch untracked file discard",
        fn=_run,
        success_text="Archived and discarded the exact untracked candidate file batch.",
    )


async def candidate_orphan_finalize(
    project_id: str,
    expected_base_sha: str,
    expected_branch: str,
    expected_source_project: str,
) -> dict[str, Any]:
    """Finalize one delivered candidate tail after registry and Git metadata loss."""

    async def _run() -> dict[str, Any]:
        try:
            source_project, source_root = _resolve_project(expected_source_project)
            config_dir = _resolve_registry_config_dir()
            journal_root = _journal_root_for_project("workspace-registry", config_dir)
        except _ProjectResolutionError:
            return tool_error(
                tool="candidate_orphan_finalize",
                code="PROJECT_NOT_FOUND",
                message="Source project is not registered or its root is unavailable.",
                retryable=False,
            )
        except ValueError:
            return tool_error(
                tool="candidate_orphan_finalize",
                code="INVALID_INPUT",
                message="Workspace registry control plane is misconfigured.",
                retryable=False,
            )

        audit_written = False
        correlation_id = uuid.uuid4().hex
        audit_metadata = {
            "project_id": project_id,
            "expected_base_sha": expected_base_sha,
            "expected_branch": expected_branch,
            "expected_source_project": source_project,
            "recovery_mode": "delivered_base_subset_without_git_metadata",
            "correlation_id": correlation_id,
        }

        def _reference_guard() -> None:
            nonlocal audit_written
            try:
                _username, clone_url, token = _resolve_trusted_remote(source_root)
                _host, owner, repo = _parse_gitea_remote(clone_url)
            except (ManagedSourceBundleError, RuntimeError, ValueError) as exc:
                raise CandidateCloneError(
                    "CHECK_FAILED",
                    "trusted candidate source remote identity could not be verified",
                    retryable=True,
                    details={"reference_check": "trusted_gitea_remote"},
                ) from exc

            asyncio.run(
                _assert_no_open_candidate_pr_reference(
                    token=token,
                    owner=owner,
                    repo=repo,
                    expected_branch=expected_branch,
                    expected_head_sha=expected_base_sha,
                )
            )
            if not audit_written:
                try:
                    server_attr("get_audit_logger")().append_required(
                        McpAuditEvent(
                            event_type="mcp.candidate_orphan_destructive_intent",
                            tool="candidate_orphan_finalize",
                            action="candidate_orphan_finalize",
                            decision="allow",
                            reason="guarded delivered candidate orphan finalization",
                            metadata=audit_metadata,
                        )
                    )
                except AuditWriteError as exc:
                    raise CandidateCloneError(
                        "AUDIT_UNAVAILABLE",
                        "audit log unavailable; candidate orphan finalization refused",
                        retryable=True,
                    ) from exc
                audit_written = True

        try:
            with cleanup_remote_resolution_scope():
                receipt = await asyncio.to_thread(
                    _candidate_orphan_finalize,
                    project_id,
                    expected_base_sha,
                    expected_branch,
                    source_project,
                    config_dir=config_dir,
                    journal_root=journal_root,
                    reference_guard=_reference_guard,
                )
        except CandidateCloneError as exc:
            return tool_error(
                tool="candidate_orphan_finalize",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )

        if audit_written:
            try:
                server_attr("get_audit_logger")().append(
                    McpAuditEvent(
                        event_type="mcp.candidate_orphan_destructive_success",
                        tool="candidate_orphan_finalize",
                        action="candidate_orphan_finalize",
                        decision="allow",
                        reason="guarded delivered candidate orphan finalization completed",
                        metadata=audit_metadata,
                    )
                )
            except Exception:
                pass

        cache_reset = _reset_project_registry_caches()
        result = receipt.as_dict()
        result["cache_reset"] = cache_reset
        return tool_success(
            tool="candidate_orphan_finalize",
            result=result,
            success_text="Finalized delivered candidate orphan.",
        )

    return await run_tool_async(
        tool="candidate_orphan_finalize",
        title="Candidate orphan finalize",
        fn=_run,
        success_text="Finalized delivered candidate orphan.",
    )


def _repair_project_git_metadata_impl(
    project: str,
    replacement_dir: str,
    expected_branch: str,
    expected_current_head: str,
    expected_replacement_head: str,
) -> dict[str, Any]:
    tool = "supervisor_repair_project_git_metadata"
    try:
        project, project_root = _resolve_project(project)
    except _ProjectResolutionError:
        return tool_error(
            tool=tool,
            code="PROJECT_NOT_FOUND",
            message="Project is not registered or its root is unavailable.",
            retryable=False,
        )
    try:
        journal_root = _journal_root_for_project(project, project_root)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Supervisor journal storage is misconfigured.",
            retryable=False,
        )

    correlation_id = uuid.uuid4().hex
    audit_metadata = {
        "project": project,
        "replacement_dir": replacement_dir,
        "expected_branch": expected_branch,
        "expected_current_head": expected_current_head,
        "expected_replacement_head": expected_replacement_head,
        "correlation_id": correlation_id,
    }
    try:
        server_attr("get_audit_logger")().append_required(
            McpAuditEvent(
                event_type="mcp.project_git_metadata_repair_intent",
                tool=tool,
                action="repair_project_git_metadata",
                decision="allow",
                reason="lease-guarded canonical Git metadata replacement",
                metadata=audit_metadata,
            )
        )
    except AuditWriteError:
        return tool_error(
            tool=tool,
            code="AUDIT_UNAVAILABLE",
            message="Audit log unavailable; Git metadata repair refused.",
            retryable=True,
        )

    try:
        receipt = repair_project_git_metadata(
            project_root=project_root,
            journal_root=journal_root,
            replacement_dir=replacement_dir,
            expected_branch=expected_branch,
            expected_current_head=expected_current_head,
            expected_replacement_head=expected_replacement_head,
        )
    except ProjectGitMetadataRepairError as exc:
        return tool_error(
            tool=tool,
            code=exc.code,
            message=exc.message,
            retryable=exc.retryable,
            details=exc.details,
        )
    except OSError as exc:
        return _supervisor_io_error(
            tool,
            exc,
            "Git metadata repair could not be completed.",
        )

    payload = receipt.as_dict()
    payload["project"] = project
    payload["correlation_id"] = correlation_id
    try:
        server_attr("get_audit_logger")().append(
            McpAuditEvent(
                event_type="mcp.project_git_metadata_repair_success",
                tool=tool,
                action="repair_project_git_metadata",
                decision="allow",
                reason="canonical Git metadata replacement completed",
                metadata={**audit_metadata, **payload},
            )
        )
    except Exception:
        pass
    return tool_success(
        tool=tool,
        result=payload,
        success_text="Project Git metadata repair completed.",
    )


def supervisor_repair_project_git_metadata(
    project: str,
    replacement_dir: str,
    expected_branch: str,
    expected_current_head: str,
    expected_replacement_head: str,
) -> dict[str, Any]:
    """Promote one exact .git.repair-* directory after lease validation.

    The displaced canonical metadata is preserved outside the worktree under a
    deterministic server-derived quarantine name.  No caller-selected rename
    destination or arbitrary filesystem path is accepted.
    """
    return run_tool(
        tool="supervisor_repair_project_git_metadata",
        title="Supervisor repair project Git metadata",
        fn=lambda: _repair_project_git_metadata_impl(
            project,
            replacement_dir,
            expected_branch,
            expected_current_head,
            expected_replacement_head,
        ),
        success_text="Project Git metadata repair completed.",
    )


def _integrate_impl(
    project: str,
    relative_path: str,
    expected_sha256: str,
    new_content: str,
) -> dict[str, Any]:
    tool = "supervisor_integrate_file"
    if not isinstance(new_content, str):
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="new_content must be UTF-8 text.",
            retryable=False,
        )
    try:
        project, project_root = _resolve_project(project)
    except _ProjectResolutionError:
        return tool_error(
            tool=tool,
            code="PROJECT_NOT_FOUND",
            message="Project is not registered or its root is unavailable.",
            retryable=False,
        )
    try:
        journal_root = _journal_root_for_project(project, project_root)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Supervisor journal storage is misconfigured.",
            retryable=False,
        )

    try:
        result = integrate_file(
            project_root,
            relative_path,
            expected_sha256,
            new_content,
            journal_root,
        )
    except CandidateMaintenanceContended as exc:
        return tool_error(
            tool=tool, code="WORKSPACE_CONTENDED", message=str(exc),
            retryable=True, source="gateway",
        )
    except SupervisorIntegrationError as exc:
        return _integration_error(tool, exc)
    except (OSError, UnicodeError) as exc:
        return _supervisor_io_error(
            tool,
            exc,
            "Supervisor integration could not persist the requested change.",
        )

    # Do not expose result.target_path: it is an absolute host path.
    return tool_success(
        tool=tool,
        result={
            "project": project,
            "path": result.relative_path,
            "original_hash": result.original_hash,
            "new_hash": result.new_hash,
        },
    )


def supervisor_integrate_file(
    project: str,
    relative_path: str,
    expected_sha256: str,
    new_content: str,
) -> dict[str, Any]:
    """Safely replace one existing project file using an expected SHA-256.

    This tool is registered only in ``mcp_client_write`` and requires
    ``mcp:admin``. It cannot create/delete files or choose storage roots.
    """
    return run_tool(
        tool="supervisor_integrate_file",
        title="Supervisor integrate file",
        fn=lambda: _integrate_impl(project, relative_path, expected_sha256, new_content),
        success_text="Supervisor file integration completed.",
    )


def _recover_impl(project: str) -> dict[str, Any]:
    tool = "supervisor_recover_integrations"
    try:
        project, project_root = _resolve_project(project)
    except _ProjectResolutionError:
        return tool_error(
            tool=tool,
            code="PROJECT_NOT_FOUND",
            message="Project is not registered or its root is unavailable.",
            retryable=False,
        )
    try:
        journal_root = _journal_root_for_project(project, project_root)
    except ValueError:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message="Supervisor journal storage is misconfigured.",
            retryable=False,
        )

    try:
        recovered = recover_pending(project_root, journal_root)
    except CandidateMaintenanceContended as exc:
        return tool_error(
            tool=tool, code="WORKSPACE_CONTENDED", message=str(exc),
            retryable=True, source="gateway",
        )
    except SupervisorIntegrationError as exc:
        logger.warning("Supervisor recovery sweep failed", exc_info=exc)
        return tool_error(
            tool=tool,
            code="TOOL_EXECUTION_FAILED",
            message="Supervisor recovery sweep failed.",
            retryable=False,
        )
    except OSError as exc:
        return _supervisor_io_error(tool, exc, "Supervisor recovery sweep failed.")

    rows: list[dict[str, Any]] = []
    for item in recovered:
        row: dict[str, Any] = {
            "path": item.relative_path,
            "status": item.status,
            "journal_retained": item.journal_retained,
        }
        # Raw item.error may contain absolute project/journal paths. Keep the
        # external contract deliberately generic while preserving status.
        if item.error:
            row["error"] = "Manual intervention is required for this recovery entry."
        rows.append(row)

    return tool_success(
        tool=tool,
        result={
            "project": project,
            "count": len(rows),
            "recoveries": rows,
        },
    )


def supervisor_recover_integrations(project: str) -> dict[str, Any]:
    """Reconcile pending supervisor integration journals for one project."""
    return run_tool(
        tool="supervisor_recover_integrations",
        title="Supervisor recover integrations",
        fn=lambda: _recover_impl(project),
        success_text="Supervisor integration recovery sweep completed.",
    )


def register_all() -> None:
    register_tool("supervisor_repair_project_git_metadata")(
        instrumented("supervisor_repair_project_git_metadata")(
            supervisor_repair_project_git_metadata
        )
    )
    register_tool("supervisor_integrate_file")(
        instrumented("supervisor_integrate_file")(supervisor_integrate_file)
    )
    register_tool("supervisor_recover_integrations")(
        instrumented("supervisor_recover_integrations")(supervisor_recover_integrations)
    )
    register_tool("supervisor_register_project")(
        instrumented("supervisor_register_project")(supervisor_register_project)
    )
    register_tool("supervisor_reconcile_candidate_registry")(
        instrumented("supervisor_reconcile_candidate_registry")(
            supervisor_reconcile_candidate_registry
        )
    )
    register_tool("supervisor_unregister_project")(
        instrumented("supervisor_unregister_project")(supervisor_unregister_project)
    )
    register_tool("prepare_candidate_clone")(
        instrumented("prepare_candidate_clone")(prepare_candidate_clone)
    )
    register_tool("candidate_preparation_status")(
        instrumented("candidate_preparation_status")(candidate_preparation_status)
    )
    register_tool("candidate_preparation_cancel")(
        instrumented("candidate_preparation_cancel")(candidate_preparation_cancel)
    )
    register_tool("candidate_adopt")(
        instrumented("candidate_adopt")(candidate_adopt)
    )
    register_tool("candidate_reconcile_lineage")(
        instrumented("candidate_reconcile_lineage")(candidate_reconcile_lineage)
    )
    register_tool("candidate_archive_terminal_legacy_handoff")(
        instrumented("candidate_archive_terminal_legacy_handoff")(
            candidate_archive_terminal_legacy_handoff
        )
    )
    register_tool("candidate_cleanup")(
        instrumented("candidate_cleanup")(candidate_cleanup)
    )
    register_tool("candidate_discard_untracked_file")(
        instrumented("candidate_discard_untracked_file")(candidate_discard_untracked_file)
    )
    register_tool("candidate_preserve_delivery_plan")(
        instrumented("candidate_preserve_delivery_plan")(candidate_preserve_delivery_plan)
    )
    register_tool("candidate_discard_untracked_files")(
        instrumented("candidate_discard_untracked_files")(candidate_discard_untracked_files)
    )
    register_tool("candidate_cleanup_abort_legacy_prepared")(
        instrumented("candidate_cleanup_abort_legacy_prepared")(
            candidate_cleanup_abort_legacy_prepared
        )
    )
    register_tool("candidate_verifier_retention_inventory")(
        instrumented("candidate_verifier_retention_inventory")(candidate_verifier_retention_inventory)
    )
    register_tool("candidate_orphan_finalize")(
        instrumented("candidate_orphan_finalize")(candidate_orphan_finalize)
    )


__all__ = [
    "register_all",
    "supervisor_repair_project_git_metadata",
    "supervisor_integrate_file",
    "supervisor_recover_integrations",
    "supervisor_register_project",
    "supervisor_reconcile_candidate_registry",
    "supervisor_unregister_project",
    "prepare_candidate_clone",
    "candidate_preparation_status",
    "candidate_preparation_cancel",
    "candidate_adopt",
    "candidate_reconcile_lineage",
    "candidate_archive_terminal_legacy_handoff",
    "candidate_cleanup",
    "candidate_discard_untracked_file",
    "candidate_preserve_delivery_plan",
    "candidate_discard_untracked_files",
    "candidate_cleanup_abort_legacy_prepared",
    "candidate_verifier_retention_inventory",
    "candidate_orphan_finalize",
]
