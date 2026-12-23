"""Gateway adapter: gateway _server_client() tools.

_server_client(), mcp, _mcp_started_at, _get_workspace_registry and get_audit_logger
are resolved through the server module at call time: tests patch
examples.mcp_server.server._server_client() and expect the patched _server_client() here
(test_mcp_job_wait, test_mcp_opencode).

Tools are registered explicitly via register_all() (called by server.py
after runtime.set_mcp) instead of import-time decorator side effects:
server.py may be importlib.reloaded, and the adapters are cached in
sys.modules, so import-time registration would miss the new FastMCP
instance.
"""

from __future__ import annotations

import ast
import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from command_policy import CommandPolicyError
from gateway_client import GatewayClientError
from mcp_client_tools import (
    MAX_GLOB_RESULTS,
    commit_head,
    current_branch,
    find_files,
    git_add,
    git_commit,
    git_create_branch,
    git_diff,
    git_diff_cached,
    git_diff_stat,
    git_fetch_ref,
    git_push,
    git_refresh_branch_to_head,
    git_set_gitlink,
    git_status,
    git_switch_existing_branch,
    git_sync_source_checkout,
    git_update_branch_by_merge,
    git_write_capabilities,
    info,
    list_files,
    list_tree,
    read_handoff,
    recent_commits,
    remotes,
    run_compileall,
    run_lint,
    run_mypy,
    run_pytest,
    run_ruff,
    run_tests,
    search_text,
    show_changes,
    show_file_diff,
    show_handoff_status,
    tree,
    working_directory,
    write_handoff_plan,
)
from self_test import run_self_test
from tool_results import (
    build_command_result,
    text_result,
    tool_error,
    tool_success,
    validate_pagination,
)
from write_modes import WriteModeError, WritePermissionError

from examples.mcp_server.fleet_runtime import get_fleet_runtime
from examples.mcp_server.latency_metrics import get_tracker
from examples.mcp_server.mcp_audit import McpAuditEvent
from examples.mcp_server.mcp_infra import gateway_errors
from examples.mcp_server.mcp_infra._server_ref import server_attr
from examples.mcp_server.mcp_infra.tool_registry import (
    _validate_project,
    compute_toolset_hash,
    instrumented,
    register_tool,
    run_tool,
    run_tool_async,
)
from examples.mcp_server.ssh_targets import TargetConfigError, execute_target, target_inventory

_classify_gateway_error = gateway_errors._classify_gateway_error
_gateway_error_message = gateway_errors._gateway_error_message
_gateway_error_hint = gateway_errors._gateway_error_hint
_gateway_error_details = gateway_errors._gateway_error_details



def _gateway_client_tool_error(tool: str, exc: GatewayClientError) -> dict[str, Any]:
    """Return a clean MCP tool_error for a structured gateway failure."""
    code, retryable = _classify_gateway_error(exc)
    details = _gateway_error_details(exc)
    return tool_error(
        tool=tool,
        code=code,
        message=_gateway_error_message(exc),
        retryable=retryable,
        hint=_gateway_error_hint(exc, code),
        details=details,
        source="gateway",
    )

def _server_client():
    return server_attr("get_gateway_client")()


def _server_read_file():
    return server_attr("read_file")


def _server_mcp():
    return server_attr("mcp")


def _server_mcp_started_at():
    return server_attr("_mcp_started_at")


def _server_workspace_registry():
    return server_attr("_get_workspace_registry")()


def _server_audit_logger():
    return server_attr("get_audit_logger")()


def _server_file():
    return server_attr("__file__")


def _run_gateway(
    tool: str,
    fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Execute a read-only gateway tool with canonical response envelope."""
    try:
        data = fn()
    except (GatewayClientError, CommandPolicyError, WritePermissionError, WriteModeError) as exc:
        if isinstance(exc, CommandPolicyError | WritePermissionError | WriteModeError):
            code = "POLICY_VIOLATION"
            retryable = False
            # Emit structured audit event
            try:
                audit_logger = _server_audit_logger()
                audit_logger.append(McpAuditEvent(
                    event_type="mcp.command_denied",
                    tool=tool,
                    action="gateway_call",
                    decision="deny",
                    reason=str(exc),
                    error_code=code,
                ))
            except Exception:
                pass  # audit failure must not change tool behavior
        else:
            code, retryable = _classify_gateway_error(exc)
        message = _gateway_error_message(exc) if isinstance(exc, GatewayClientError) else str(exc)
        hint = _gateway_error_hint(exc, code) if isinstance(exc, GatewayClientError) else None
        details = _gateway_error_details(exc) if isinstance(exc, GatewayClientError) else None
        return tool_error(
            tool=tool,
            code=code,
            message=message,
            retryable=retryable,
            hint=hint,
            details=details,
            source="gateway",
            read_only=True,
        )
    except ValueError as exc:
        return tool_error(
            tool=tool,
            code="INVALID_INPUT",
            message=str(exc),
            retryable=False,
            source="gateway",
            read_only=True,
        )
    return tool_success(
        tool=tool,
        result=data,
        source="gateway",
        read_only=True,
    )


def _split_lines(value: str | None) -> list[str] | None:
    """Split newline-separated string into list, or return None."""
    if value is None:
        return None
    return [line.strip() for line in value.split("\n") if line.strip()]


def _split_csv_or_lines(value: str | None) -> list[str] | None:
    """Split on newlines and/or commas, stripping whitespace and empty fragments.

    Backward-compatible: newline-separated input still works exactly as
    before. Comma-separated (``"a,b,c"``) and mixed formats are accepted for
    task-id string surfaces. ``None`` or empty input returns ``None``.
    """
    if value is None:
        return None
    items: list[str] = []
    for line in value.split("\n"):
        for part in line.split(","):
            stripped = part.strip()
            if stripped:
                items.append(stripped)
    return items or None


def _bounded_gateway_health_error(exc: GatewayClientError) -> dict[str, Any]:
    """Represent one failed Gateway health subcheck without collapsing MCP health."""
    code, retryable = _classify_gateway_error(exc)
    status = "unreachable" if code in {"REMOTE_UNAVAILABLE", "TIMEOUT"} else "degraded"
    message = {
        "REMOTE_UNAVAILABLE": "Gateway health endpoint is unreachable",
        "TIMEOUT": "Gateway health check timed out",
        "AUTH_ERROR": "Gateway health check authentication failed",
        "PERMISSION_DENIED": "Gateway health check permission denied",
        "INVALID_INPUT": "Gateway health check is misconfigured",
    }.get(code, "Gateway health check failed")
    # Transport unavailability says nothing about the caller's credentials.
    # In particular, an HTTP timeout is not evidence of an expired session.
    if code in {"REMOTE_UNAVAILABLE", "TIMEOUT"}:
        plane_state = "unavailable"
        plane_failure = (
            "transport_timeout" if code == "TIMEOUT" else "transport_unavailable"
        )
        plane_retry = 5
    else:
        plane_state = "unknown"
        plane_failure = (
            "auth_failure" if code in {"AUTH_ERROR", "PERMISSION_DENIED"} else "gateway_error"
        )
        plane_retry = None
    return {
        "status": status,
        "ready": False,
        "command_plane": {
            "state": plane_state,
            "retry_after_s": plane_retry,
            "failure_class": plane_failure,
            "build_sha": "",
            "started_at": "",
        },
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
        },
    }


def gateway_health() -> dict[str, Any]:
    """Check gateway + MCP health with build metadata and toolset hash."""
    from datetime import UTC, datetime

    mcp_build_sha = os.environ.get("BUILD_SHA", "").strip() or "unknown"
    mcp_build_time = os.environ.get("BUILD_TIME", "").strip()

    # Fallback: read git HEAD from source tree (MCP server runs on host, not in Docker)
    if mcp_build_sha == "unknown" or not mcp_build_time:
        try:
            import subprocess as _sp

            _git_dir = Path(_server_file()).resolve().parents[2]
            if mcp_build_sha == "unknown":
                _sha = _sp.check_output(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=str(_git_dir),
                    stderr=_sp.DEVNULL,
                    timeout=2,
                ).decode().strip()
                if _sha:
                    mcp_build_sha = _sha
            if not mcp_build_time:
                _ts = _sp.check_output(
                    ["git", "log", "-1", "--format=%ci"],
                    cwd=str(_git_dir),
                    stderr=_sp.DEVNULL,
                    timeout=2,
                ).decode().strip()
                if _ts:
                    mcp_build_time = _ts
        except Exception:
            pass
    mcp_started_at = ""
    if _server_mcp_started_at():
        mcp_started_at = datetime.fromtimestamp(
            _server_mcp_started_at(), tz=UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    toolset_hash = compute_toolset_hash(_server_mcp())

    tools_count = 0
    if hasattr(_server_mcp(), "_tool_manager"):
        tm = _server_mcp()._tool_manager
        if hasattr(tm, "_tools"):
            tools_count = len(tm._tools)

    try:
        gateway_data = _server_client().health()
    except GatewayClientError as exc:
        gateway_data = _bounded_gateway_health_error(exc)

    # Mixed-version releases may expose the legacy health response. Do not
    # synthesize readiness or infer authentication from absent state metadata.
    if "command_plane" not in gateway_data:
        gateway_data = {
            **gateway_data,
            "command_plane": {
                "state": "unknown",
                "retry_after_s": None,
                "failure_class": "not_reported",
                "build_sha": gateway_data.get("build_sha", ""),
                "started_at": gateway_data.get("started_at", ""),
            },
        }

    return {
        "mcp": {
            "build_sha": mcp_build_sha,
            "build_time": mcp_build_time,
            "started_at": mcp_started_at,
            "toolset_hash": toolset_hash,
            "tools_count": tools_count,
            "contract_version": "1",
            "audit": server_attr("get_audit_logger")().required_write_health(),
        },
        "gateway": gateway_data,
    }


def _candidate_store_status() -> dict[str, Any]:
    """Return bounded filesystem-vs-registry candidate reconciliation status."""
    from app.workspace.registry import WorkspacePolicyError, resolve_registry_root
    from examples.mcp_server.candidate_clone import (
        CandidateCloneError,
        candidate_store_inventory,
    )

    try:
        inventory = candidate_store_inventory(config_dir=resolve_registry_root())
    except CandidateCloneError as exc:
        return {
            "status": "unavailable",
            "consistent": False,
            "error": {
                "code": exc.code,
                "retryable": exc.retryable,
            },
        }
    except (OSError, ValueError, WorkspacePolicyError):
        return {
            "status": "unavailable",
            "consistent": False,
            "error": {
                "code": "TOOL_EXECUTION_FAILED",
                "retryable": True,
            },
        }
    return {"status": "ok", **inventory}


_PROJECT_LIST_COMPACT_FIELDS = ("project_id", "root", "type")


def _validate_project_list_selector(name: str, value: Any) -> None:
    """Reject non-string project_list selector values before any inventory work."""
    if value is None:
        return
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _validate_project_list_tags(tags: Any) -> None:
    """Reject invalid project_list tags selectors before any inventory work."""
    if tags is None:
        return
    if not isinstance(tags, list):
        raise ValueError(f"tags must be a list of strings, got {type(tags).__name__}")
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip():
            raise ValueError("tags must contain only non-empty strings")


def _validate_project_list_args(
    project_id: Any,
    query: Any,
    project_type: Any,
    tags: Any,
    parent: Any,
    limit: Any,
    offset: Any,
) -> None:
    """Validate all optional project_list arguments before registry/candidate inventory."""
    for name, value in (
        ("project_id", project_id),
        ("query", query),
        ("project_type", project_type),
        ("parent", parent),
    ):
        _validate_project_list_selector(name, value)
    _validate_project_list_tags(tags)
    for name, value in (("limit", limit), ("offset", offset)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if limit is not None:
        validate_pagination(limit, "limit")
    if offset is not None:
        validate_pagination(offset, "offset", min_value=0, max_value=10_000)


def _project_row_matches(
    row: dict[str, Any],
    *,
    project_id: str | None,
    query: str | None,
    project_type: str | None,
    tags: list[str] | None,
    parent: str | None,
) -> bool:
    """Apply AND-combined exact/substring project_list selectors to one registry row."""
    if project_id is not None and row.get("project_id") != project_id:
        return False
    if project_type is not None and row.get("type") != project_type:
        return False
    if parent is not None and row.get("parent") != parent:
        return False
    if tags:
        row_tags = row.get("tags")
        row_tag_set = {t for t in row_tags if isinstance(t, str)} if isinstance(row_tags, list) else set()
        if not set(tags).issubset(row_tag_set):
            return False
    if query is not None:
        needle = query.casefold()
        haystack = f"{row.get('project_id', '')} {row.get('description', '')}".casefold()
        if needle not in haystack:
            return False
    return True


def _compact_project_row(row: dict[str, Any]) -> dict[str, Any]:
    """Reduce a project row to the compact projection (id, root, type)."""
    return {field: row[field] for field in _PROJECT_LIST_COMPACT_FIELDS if field in row}


def gateway_project_list(
    project_id: str | None = None,
    query: str | None = None,
    project_type: str | None = None,
    tags: list[str] | None = None,
    parent: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    compact: bool = False,
    include_unavailable: bool = False,
) -> dict[str, Any]:
    """List registered projects and reconcile the managed candidate store.

    Optional selectors (AND-combined, all applied to the registry catalog only):

    - project_id: exact registered project id; returns at most that one entry
      (empty page when unknown) instead of the whole catalog.
    - query: case-insensitive substring match against project_id and
      description (also covers id prefixes).
    - project_type: exact match on the registered project type.
    - tags: every listed tag must be present on the project (AND semantics).
    - parent: exact match on the registered parent project id; only projects
      declared with a parent can match.

    Pagination and projection:

    - limit/offset: bounded deterministic paging over the filtered catalog,
      ordered by project_id ascending. limit is 1-500; offset is 0-10000.
      Invalid values fail with INVALID_INPUT before any registry or candidate
      store inventory work.
    - compact: reduce each returned row to project_id, root and type.

    The projects field contains only locally available workspaces (plus
    coordination-only entries). Configured projects whose roots are unavailable
    are reported by count only (unavailable_count; registered_count includes
    both groups) unless include_unavailable is true, which adds the full
    unavailable_projects diagnostic array. This is diagnostic only and never
    authorizes workspace access. Filtered or paginated calls additionally
    report total (available post-filter count), returned, offset and limit.
    candidate_store diagnostics are preserved on every successful call.
    """
    try:
        _validate_project_list_args(project_id, query, project_type, tags, parent, limit, offset)
    except ValueError as exc:
        return tool_error(
            tool="project_list",
            code="INVALID_INPUT",
            message=str(exc),
            retryable=False,
            source="gateway",
            read_only=True,
        )

    registry = _server_workspace_registry()
    projects = sorted(registry.list_projects(), key=lambda row: str(row.get("project_id", "")))
    filtered = [
        row
        for row in projects
        if _project_row_matches(
            row,
            project_id=project_id,
            query=query,
            project_type=project_type,
            tags=tags,
            parent=parent,
        )
    ]
    total = len(filtered)
    page = filtered[offset:] if limit is None else filtered[offset : offset + limit]
    if compact:
        page = [_compact_project_row(row) for row in page]

    result: dict[str, Any] = {"count": total}
    if any(
        (
            project_id,
            query,
            project_type,
            tags,
            parent,
            limit is not None,
            offset != 0,
            compact,
        )
    ):
        result["total"] = total
        result["returned"] = len(page)
        result["offset"] = offset
        result["limit"] = limit
    result["projects"] = page

    # A containerized MCP server may have the source projects.yaml mounted
    # without the host workspace roots. Those configured entries are reserved
    # but not locally usable; hiding them on an unfiltered list made the whole
    # catalog look like it contained only coordination-only projects. Always
    # surface them by count, while keeping them OUT of "projects" so callers
    # cannot mistake an unavailable root for an active workspace. The full
    # array is opt-in via include_unavailable: it can be ~80% of the response
    # even for a compact, paginated call.
    diagnostic = getattr(registry, "list_unavailable_projects", None)
    unavailable: list[dict[str, str]] = []
    if callable(diagnostic):
        unavailable = [
            row for row in diagnostic()
            if _project_row_matches(
                row, project_id=project_id, query=query,
                project_type=project_type, tags=tags, parent=parent,
            )
        ]
    if unavailable:
        result["registered_count"] = total + len(unavailable)
        if include_unavailable:
            result["unavailable_projects"] = unavailable
        result["unavailable_count"] = len(unavailable)

    result["candidate_store"] = _candidate_store_status()
    return tool_success(
        tool="project_list",
        result=result,
    )


def gateway_scan_command(command: str) -> dict[str, Any]:
    """Scan a command string against all destructive patterns and return findings.

    Unlike the policy engine (which returns allow/block based on profile),
    scan_command returns ALL matching destructive patterns regardless of
    profile — for introspection, debugging, and CI use. The scan is
    informational: enforcement happens in the policy gates. Commands are
    normalized first (shell variable assignments resolved, nested inline
    scripts like ``bash -c '...'`` extracted) so obfuscated destructive
    commands are not silently reported as clean.
    """
    from app.command_policy import scan_command as _scan

    report = _scan(command)
    return tool_success(
        tool="scan_command",
        result={
            "findings": [
                {
                    "pattern_name": f.pattern_name,
                    "severity": f.severity,
                    "reason": f.reason,
                    "suggestion": f.suggestion,
                }
                for f in report.findings
            ],
            "total": report.total,
        },
    )


def gateway_simulate(
    content: str,
    mode: str = "audit",
    profile: str = "default",
    agent: str | None = None,
    project: str | None = None,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Replay commands through the policy engine for testing.

    Parses multiple input formats (plain text, hook JSON, DCG decision log),
    evaluates each command against the policy, and returns structured results.

    Args:
        content: Command log content (one command per line, or hook JSON).
        mode: Policy mode (audit, enforce, ask). Default: audit (no blocking).
        profile: Policy profile to evaluate against. Default: default.
        agent: Optional agent name for agent-specific mode overrides.
        project: Optional project name.
        max_lines: Maximum lines to process. Default: no limit.
    """
    from app.simulate import simulate as _simulate

    limits = None
    if max_lines is not None:
        from app.simulate import SimLimits
        limits = SimLimits(max_lines=max_lines)

    result = _simulate(
        content,
        mode=mode,
        profile=profile,
        agent=agent,
        project=project,
        limits=limits,
    )

    return tool_success(
        tool="simulate",
        result=result,
    )


def gateway_scan_file(project: str, path: str) -> dict[str, Any]:
    """Scan a file for destructive command patterns.

    Reads the file through the project workspace and runs each line through
    the destructive pattern scanner. Returns findings with line numbers.
    """
    from app.command_policy import scan_command as _scan

    file_result = _server_read_file()(_server_client(), project=project, path=path)
    if not file_result.get("ok"):
        return tool_error(
            tool="scan_file",
            code="READ_ERROR",
            message=f"Failed to read file: {file_result.get('error', {}).get('message', 'unknown error')}",
        )
    content = file_result.get("result", {}).get("content", "")
    if not isinstance(content, str):
        return tool_success(
            tool="scan_file",
            result={"path": path, "lines_scanned": 0, "findings": [], "total": 0},
        )

    lines = content.splitlines()
    findings: list[dict[str, Any]] = []
    for lineno, line in enumerate(lines, 1):
        report = _scan(line)
        for f in report.findings:
            findings.append({
                "line": lineno,
                "content": line.strip(),
                "pattern_name": f.pattern_name,
                "severity": f.severity,
                "reason": f.reason,
                "suggestion": f.suggestion,
            })

    return tool_success(
        tool="scan_file",
        result={
            "path": path,
            "lines_scanned": len(lines),
            "findings": findings,
            "total": len(findings),
        },
    )


def gateway_project_scan_destructive(
    project: str,
    pattern: str = "*",
    max_files: int = 100,
    fmt: str = "dict",
) -> dict[str, Any]:
    """Scan a project directory for destructive command patterns.

    Walks files matching ``pattern`` (glob), skips binary/vendor/cache,
    reads each file, runs ``scan_command`` per line, and returns findings
    grouped by file path.

    Parameters:
        project: Registered project name.
        pattern: Glob pattern to filter files (default ``*``).
        max_files: Maximum files to scan (default 100).
        fmt: Output format — ``dict`` (default), ``json``, or ``sarif``.
    """
    from app.workspace.scan_project import scan_project as _scan

    try:
        result = _scan(project, pattern=pattern, max_files=max_files, fmt=fmt)
    except Exception as exc:
        return tool_error(
            tool="project_scan_destructive",
            code="SCAN_ERROR",
            message=str(exc),
        )

    return tool_success(
        tool="project_scan_destructive",
        result=result,
    )


def gateway_explain_pattern(pattern_name: str) -> dict[str, Any]:
    """Look up a destructive pattern by name and return its full details.

    Searches across all 9 registered packs (docker, filesystem, kubernetes,
    cloud, database, git, firewall, loadbalancer, system).
    """
    from app.packs.registry import get_registry as _get_registry

    registry = _get_registry()
    for pack in registry.all_packs:
        for dp in pack.destructive_patterns:
            if dp.name == pattern_name:
                return tool_success(
                    tool="explain_pattern",
                    result={
                        "name": dp.name,
                        "pack": {"id": pack.id, "name": pack.name},
                        "regex": dp.regex,
                        "severity": dp.severity,
                        "reason": dp.reason,
                        "description": dp.description,
                        "suggestions": [
                            {"command": s.command, "description": s.description}
                            for s in dp.suggestions
                        ],
                    },
                )

    return tool_error(
        tool="explain_pattern",
        code="PATTERN_NOT_FOUND",
        message=f"Pattern '{pattern_name}' not found in any pack",
    )


def gateway_list_sessions() -> dict[str, Any]:
    """List current SSH sessions visible to the configured API key."""

    def _list() -> dict[str, Any]:
        data = _server_client().list_sessions()
        return data

    return run_tool(
        tool="list_sessions",
        title="List sessions",
        fn=_list,
        success_text="Retrieved session list.",
    )


def gateway_session_health(session_id: str | None = None) -> dict[str, Any]:
    """Check an SSH session health."""

    def _health() -> dict[str, Any]:
        return _server_client().session_health(session_id=session_id)

    return run_tool(
        tool="session_health",
        title="Session health",
        fn=_health,
        success_text="Session health retrieved.",
    )


def gateway_execute_restricted(command: str, session_id: str | None = None) -> dict[str, Any]:
    """Execute an allowlisted read-only command as a redacted async job."""

    def _exec() -> dict[str, Any]:
        return _server_client().execute_restricted(command, session_id=session_id)

    return run_tool(
        tool="execute_restricted",
        title="Restricted execute",
        fn=_exec,
        success_text="Command submitted as a background job.",
    )


DIAGNOSTIC_MAX_ARGS = 8
DIAGNOSTIC_MAX_BYTES = 4096
DIAGNOSTIC_MIN_TIMEOUT_S = 1
DIAGNOSTIC_MAX_TIMEOUT_S = 10
DIAGNOSTIC_DEFAULT_TIMEOUT_S = 5
_DIAGNOSTIC_METACHARS = frozenset("|&;`$<>()*?~#\n\r")
_DIAGNOSTIC_VERSION_TOOLS = frozenset({"uv", "ruff", "mypy", "pytest"})
_DIAGNOSTIC_PYTHON_NAMES = frozenset({"python", "python3"})
_DIAGNOSTIC_SAFE_IMPORTS = frozenset({"sys", "pkgutil", "importlib.metadata", "json", "os.path"})
# SSOT for diagnostic python -c validation. The validator resolves import
# aliases (``import json as j``) to their real module before checking any
# name, attribute or call, so these sets are the only place the allow/deny
# rules live. ``open`` is deliberately in NEITHER set: it is not a general
# call, it is permitted only as the sole positional argument of a
# ``json.load`` call (see _validate_diagnostic_python_code), and the
# ``_DIAGNOSTIC_DENIED_NAMES`` check below rejects it everywhere else.
_DIAGNOSTIC_ALLOWED_CALLS = frozenset(
    {"print", "len", "str", "int", "float", "bool", "isinstance", "repr"}
)
_DIAGNOSTIC_DENIED_NAMES = frozenset(
    {
        "__import__",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "input",
        "breakpoint",
        "help",
        "memoryview",
        "object",
        "type",
        "super",
        "open",
    }
)


def _validate_diagnostic_relative_path(path: str) -> str | None:
    """Return a denial reason unless ``path`` is a project-relative path."""
    if not path or not isinstance(path, str):
        return "path must be a non-empty string"
    if path.startswith(("/", "~")) or os.path.isabs(path):
        return "absolute paths are not allowed"
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "path must not contain empty, '.' or '..' segments"
    if any(ch in path for ch in _DIAGNOSTIC_METACHARS):
        return "path contains shell metacharacters"
    return None


def _validate_diagnostic_python_code(code: str) -> str | None:
    """AST-validate ``python -c`` diagnostic code.

    Only import/print/assignment/expression statements over a small safe
    module set are allowed. ``open`` is permitted only as the sole argument
    of ``json.load`` in read mode with a project-relative path.
    """
    if not isinstance(code, str) or not code.strip():
        return "python -c code must be a non-empty string"
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, ValueError):
        return "python -c code is not valid Python"
    if not tree.body:
        return "python -c code must contain at least one statement"
    # Resolve every import spelling to its real module once: ``import json
    # as j`` binds ``j`` to ``json``; ``from json import load`` binds
    # ``load`` to ``json.load``. All later checks use the resolved module,
    # never the spelling the caller chose.
    imported_names: set[str] = set()
    imported_modules: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if not root.isidentifier() or root.startswith("_"):
                    return f"import {alias.name!r} is not allowed"
                imported_names.add(alias.asname or root)
                imported_modules[alias.asname or root] = alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module not in _DIAGNOSTIC_SAFE_IMPORTS:
                return f"from-import {module!r} is not in the diagnostic allowlist"
            if any(alias.name == "*" for alias in node.names):
                return "star imports are not allowed"
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)
                imported_modules[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(node, ast.Expr):
            if not isinstance(node.value, (ast.Call, ast.Constant, ast.Attribute)):
                return "only print/call, constant or attribute expressions are allowed"
        elif isinstance(node, ast.Assign):
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                return "only simple name assignments are allowed"
            if node.targets[0].id.startswith("_"):
                return "assignments to private names are not allowed"
        elif isinstance(node, ast.AnnAssign):
            return "annotated assignments are not allowed"
        else:
            return f"statement {type(node).__name__} is not allowed in diagnostics"

    def _check_expr(node: ast.AST) -> str | None:
        if isinstance(node, ast.Attribute):
            # ``X.__version__`` is the one sanctioned dunder read (package
            # availability probe); every other private/dunder access is denied.
            if node.attr.startswith("_") and node.attr != "__version__":
                return "dunder/private attribute access is not allowed"
            if node.attr in {"__version__", "version", "version_info"}:
                # Version probes must root at an imported name, not a bare
                # expression, so `import os; os.__version__`-style tricks
                # cannot escape the import allowlist.
                root: ast.expr = node
                while isinstance(root, ast.Attribute):
                    root = root.value
                if not isinstance(root, ast.Name) or root.id not in imported_names:
                    return "version attribute access must root at an imported name"
            return _check_expr(node.value)
        if isinstance(node, ast.Name):
            if node.id.startswith("_") or node.id in _DIAGNOSTIC_DENIED_NAMES:
                return f"name {node.id!r} is not allowed"
            return None
        if isinstance(node, ast.Constant):
            return None
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in _DIAGNOSTIC_DENIED_NAMES:
                    return f"call to {func.id!r} is not allowed"
                if func.id not in _DIAGNOSTIC_ALLOWED_CALLS:
                    return f"call to {func.id!r} is not allowed"
            elif isinstance(func, ast.Attribute):
                if func.attr.startswith("_"):
                    return "dunder/private attribute access is not allowed"
                if func.attr not in {"load", "version", "version_info", "get", "keys"}:
                    return f"attribute call {func.attr!r} is not allowed"
                # Attribute calls must root at an imported name and resolve
                # (through aliases) to a sanctioned module: ``j.load`` with
                # ``import json as j`` is json.load; a bare ``load`` from a
                # from-import is not an attribute call at all and is denied
                # by the Name branch above.
                call_root: ast.expr = func
                while isinstance(call_root, ast.Attribute):
                    call_root = call_root.value
                if not isinstance(call_root, ast.Name) or call_root.id not in imported_modules:
                    return "attribute call must root at an imported name"
                resolved_module = imported_modules[call_root.id]
                # json.load(open(...)) is the only file-reading pattern.
                if func.attr == "load":
                    if len(node.args) != 1 or node.keywords:
                        return "json.load must take exactly one positional argument"
                    inner = node.args[0]
                    if not (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Name)
                        and inner.func.id == "open"
                    ):
                        return "json.load must read via open()"
                    if len(inner.args) != 1 or inner.keywords:
                        return "open() must take exactly one positional path argument"
                    if not isinstance(inner.args[0], ast.Constant) or not isinstance(
                        inner.args[0].value, str
                    ):
                        return "open() path must be a string literal"
                    path_reason = _validate_diagnostic_relative_path(inner.args[0].value)
                    if path_reason:
                        return f"open() path denied: {path_reason}"
                    return None
                if func.attr == "version" and resolved_module != "importlib.metadata":
                    return "only importlib.metadata.version() is allowed"
            else:
                return "unsupported call target"
            for arg in node.args:
                reason = _check_expr(arg)
                if reason:
                    return reason
            for keyword in node.keywords:
                if keyword.arg is None:
                    return "** unpacking is not allowed"
                reason = _check_expr(keyword.value)
                if reason:
                    return reason
            return None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for elt in node.elts:
                reason = _check_expr(elt)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is None:
                    return "** unpacking is not allowed"
                reason = _check_expr(key)
                if reason:
                    return reason
            for value in node.values:
                reason = _check_expr(value)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.Subscript):
            reason = _check_expr(node.value)
            if reason:
                return reason
            return _check_expr(node.slice)
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare)):
            for child in ast.iter_child_nodes(node):
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.IfExp):
            for child in (node.test, node.body, node.orelse):
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.JoinedStr):
            for child in node.values:
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.FormattedValue):
            reason = _check_expr(node.value)
            if reason:
                return reason
            if node.format_spec is not None:
                return _check_expr(node.format_spec)
            return None
        return f"expression {type(node).__name__} is not allowed in diagnostics"

    used_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            continue
        if isinstance(node, ast.Expr):
            reason = _check_expr(node.value)
        elif isinstance(node, ast.Assign):
            reason = _check_expr(node.value)
        else:  # pragma: no cover - statement shapes checked above
            reason = f"statement {type(node).__name__} is not allowed in diagnostics"
        if reason:
            return reason
        used_names.update(n.id for n in ast.walk(node) if isinstance(n, ast.Name))
    unused = imported_names - used_names
    if unused:
        return f"imported name(s) {sorted(unused)!r} are not used in a diagnostic expression"
    return None


def validate_diagnostic_argv(argv: Any, *, timeout_s: Any, stdin: Any) -> str | None:
    """Validate a diagnostic invocation locally; return a denial reason or None."""
    if not isinstance(argv, list) or not argv:
        return "argv must be a non-empty list"
    if any(not isinstance(arg, str) or not arg for arg in argv):
        return "argv entries must be non-empty strings"
    if len(argv) > DIAGNOSTIC_MAX_ARGS:
        return f"argv exceeds {DIAGNOSTIC_MAX_ARGS} arguments"
    total_bytes = sum(len(arg.encode("utf-8")) for arg in argv)
    if total_bytes > DIAGNOSTIC_MAX_BYTES:
        return f"argv exceeds {DIAGNOSTIC_MAX_BYTES} bytes"
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int):
        return "timeout_s must be an integer"
    if not DIAGNOSTIC_MIN_TIMEOUT_S <= timeout_s <= DIAGNOSTIC_MAX_TIMEOUT_S:
        return (
            f"timeout_s must be between {DIAGNOSTIC_MIN_TIMEOUT_S} and {DIAGNOSTIC_MAX_TIMEOUT_S}"
        )
    if stdin != "":
        return "stdin is not allowed for diagnostics"
    root = argv[0]
    if "/" in root or "\\" in root:
        return "argv[0] must be a bare command name, not a path"
    if root in _DIAGNOSTIC_VERSION_TOOLS:
        if argv != [root, "--version"]:
            return f"{root} diagnostics only allow '--version'"
        return None
    if root in _DIAGNOSTIC_PYTHON_NAMES:
        if argv[1:] == ["--version"] or argv[1:] == ["-V"]:
            return None
        if len(argv) == 3 and argv[1] == "-c":
            return _validate_diagnostic_python_code(argv[2])
        return "python diagnostics only allow '--version', '-V' or '-c <code>'"
    if root == "test":
        if len(argv) == 3 and argv[1] in {"-x", "-e", "-f", "-d"}:
            return _validate_diagnostic_relative_path(argv[2])
        return "test diagnostics only allow '-x', '-e', '-f' or '-d' with a relative path"
    if root == "jq":
        rest = argv[1:]
        flags = {"-r", "-c"}
        if rest and rest[0] in flags:
            rest = rest[1:]
        if len(rest) == 2 and rest[0] and not rest[0].startswith("-"):
            return _validate_diagnostic_relative_path(rest[1])
        return "jq diagnostics only allow an optional -r/-c flag, a filter and a relative file"
    return f"command {root!r} is not in the diagnostic allowlist"


def _audit_diagnostic_invocation(
    *, decision: str, reason: str, error_code: str, argv_root: str | None
) -> None:
    """Best-effort local audit of every diagnostic invocation (allow or deny)."""
    try:
        _server_audit_logger().append(
            McpAuditEvent(
                event_type="mcp.diagnostic_execute",
                tool="execute_diagnostic",
                action="execute_diagnostic",
                decision=decision,
                reason=reason,
                error_code=error_code,
                metadata={"argv_root": argv_root},
            )
        )
    except Exception:
        pass  # audit failure must not change tool behavior


def gateway_execute_diagnostic(
    session_id: str,
    argv: list[str],
    timeout_s: int = DIAGNOSTIC_DEFAULT_TIMEOUT_S,
    stdin: str = "",
) -> dict[str, Any]:
    """Execute a bounded, read-only diagnostic argv on an existing session.

    Validates argv locally against a strict allowlist before any network
    call and caps timeout to 1-10s. Denials return a typed
    ``DIAGNOSTIC_DENIED`` error and never reach the gateway.
    """
    argv_root = argv[0] if isinstance(argv, list) and argv and isinstance(argv[0], str) else None
    reason = validate_diagnostic_argv(argv, timeout_s=timeout_s, stdin=stdin)
    if reason is not None:
        _audit_diagnostic_invocation(
            decision="deny", reason=reason, error_code="DIAGNOSTIC_DENIED", argv_root=argv_root
        )
        return tool_error(
            tool="execute_diagnostic",
            code="DIAGNOSTIC_DENIED",
            message=f"Diagnostic request denied: {reason}",
            retryable=False,
            source="gateway",
            details={"reason": reason, "argv_root": argv_root},
        )
    _audit_diagnostic_invocation(
        decision="allow", reason="diagnostic allowlisted", error_code="", argv_root=argv_root
    )
    try:
        raw = _server_client().execute_argv(
            argv=argv,
            stdin="",
            timeout_s=timeout_s,
            session_id=session_id,
        )
    except GatewayClientError as e:
        return _gateway_client_tool_error("execute_diagnostic", e)
    return tool_success(
        tool="execute_diagnostic",
        result=build_command_result(
            outcome="passed" if raw.get("exit_code", 1) == 0 else "failed",
            exit_code=raw.get("exit_code", -1),
            stdout=raw.get("stdout", ""),
            stderr=raw.get("stderr", ""),
            execution_duration_ms=int(raw.get("duration", 0) * 1000),
        ),
        source="gateway",
    )


def gateway_execute_argv(
    session_id: str,
    argv: list[str],
    stdin: str = "",
    timeout_s: int = 30,
) -> dict[str, Any]:
    """Execute explicit argv serialized as a safely quoted POSIX command.

    Args:
        session_id: Active SSH session ID.
        argv: Command and arguments as a list.
        stdin: Optional stdin content (UTF-8 only).
        timeout_s: Execution timeout (1-3600).

    Returns:
        Contract v1 dict with stdout/stderr/exit_code (not a JSON string).
    """
    try:
        raw = _server_client().execute_argv(
            argv=argv,
            stdin=stdin,
            timeout_s=timeout_s,
            session_id=session_id,
        )
    except GatewayClientError as e:
        return _gateway_client_tool_error("execute_argv", e)
    return tool_success(
        tool="execute_argv",
        result=build_command_result(
            outcome="passed" if raw.get("exit_code", 1) == 0 else "failed",
            exit_code=raw.get("exit_code", -1),
            stdout=raw.get("stdout", ""),
            stderr=raw.get("stderr", ""),
            execution_duration_ms=int(raw.get("duration", 0) * 1000),
        ),
        source="gateway",
    )


def gateway_list_ssh_targets() -> dict[str, Any]:
    """List operator-approved SSH host aliases without revealing key paths."""
    try:
        items = target_inventory()
    except (OSError, TargetConfigError):
        return tool_error(
            tool="list_ssh_targets", code="TARGET_CONFIG_INVALID",
            message="SSH target configuration is unavailable or invalid",
            retryable=False, source="gateway", read_only=True,
        )
    return tool_success(
        tool="list_ssh_targets",
        result={"targets": items, "count": len(items)},
        read_only=True,
        source="gateway",
    )


def gateway_execute_target_argv(
    target: str,
    argv: list[str],
    stdin: str = "",
    timeout_s: int = 30,
) -> dict[str, Any]:
    """Execute argv on a pre-approved LXC host by name, using a pinned SSH key.

    Caller cannot select an arbitrary IP, username or key. Every command runs
    through the regular Gateway /execute-argv route and its mandatory policy
    and audit. The target session is ephemeral and disconnected after use.
    """
    try:
        raw = execute_target(
            target=target, argv=argv, stdin=stdin, timeout_s=timeout_s
        )
    except TargetConfigError:
        return tool_error(
            tool="execute_target_argv", code="TARGET_CONFIG_INVALID",
            message="Unknown SSH target or invalid operator configuration",
            retryable=False, source="gateway",
        )
    except GatewayClientError as exc:
        return _gateway_client_tool_error("execute_target_argv", exc)
    return tool_success(
        tool="execute_target_argv",
        result={
            "target": target,
            **build_command_result(
                outcome="passed" if raw.get("exit_code", 1) == 0 else "failed",
                exit_code=raw.get("exit_code", -1),
                stdout=raw.get("stdout", ""),
                stderr=raw.get("stderr", ""),
                execution_duration_ms=int(raw.get("duration", 0) * 1000),
            ),
        },
        source="gateway",
    )


def gateway_apply_patch(
    session_id: str,
    project: str,
    patch: str,
    expected_hashes: dict[str, str],
    strip: int = 1,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply a unified diff patch to project files.

    Args:
        session_id: Active SSH session ID.
        project: Project name (registered in MCP_GATEWAY_PROJECT_ROOT).
        patch: Unified diff content.
        expected_hashes: Per-file sha256 hashes for safety check.
        strip: Strip leading path components (default 1 for a/b prefix).
        dry_run: Preview changes without applying.

    Returns:
        Contract v1 dict with per-file status (not a JSON string).
    """
    _validate_project(project)
    try:
        raw = _server_client().apply_patch(
            project=project,
            patch=patch,
            expected_hashes=expected_hashes,
            strip=strip,
            dry_run=dry_run,
            session_id=session_id,
        )
    except GatewayClientError as e:
        return _gateway_client_tool_error("apply_patch", e)
    return tool_success(
        tool="apply_patch",
        result={
            "success": raw.get("success", False),
            "files_applied": raw.get("files_applied", 0),
            "files_failed": raw.get("files_failed", 0),
            "hunks_applied": raw.get("hunks_applied", 0),
            "preview": raw.get("preview"),
            "errors": raw.get("errors", []),
            "files": raw.get("files", []),
        },
        source="gateway",
    )


def gateway_job_status(job_id: str) -> dict[str, Any]:
    """Get background job status."""

    def _status() -> dict[str, Any]:
        data = _server_client().job_status(job_id)
        return data

    return run_tool(
        tool="job_status",
        title="Job status",
        fn=_status,
        success_text=f"Job {job_id} status retrieved.",
    )


def gateway_job_result(job_id: str, redact_output: bool = True) -> dict[str, Any]:
    """Get background job result."""

    def _result() -> dict[str, Any]:
        data = _server_client().job_result(job_id, redact_output=redact_output)
        return data

    return run_tool(
        tool="job_result",
        title="Job result",
        fn=_result,
        success_text=f"Job {job_id} result retrieved.",
    )


def gateway_wait_job(job_id: str, timeout_sec: int | None = None) -> dict[str, Any]:
    """Wait for a background job and return its result."""

    def _wait() -> dict[str, Any]:
        return _server_client().wait_job(job_id, timeout_sec=timeout_sec)

    return run_tool(
        tool="wait_job",
        title="Wait job",
        fn=_wait,
        success_text=f"Job {job_id} completed.",
    )


def gateway_job_wait(job_id: str, timeout_sec: int | None = None) -> dict[str, Any]:
    """Wait for a background job to complete using long-poll.

    Uses the Gateway long-poll endpoint. Falls back to polling if the
    Gateway does not support long-poll (multi-worker or old version).

    Args:
        job_id: Background job identifier.
        timeout_sec: Maximum seconds to wait (default: 180).

    Returns:
        Contract v1 dict with job result or WAIT_TIMEOUT error.
    """
    try:
        result = _server_client().wait_job(job_id, timeout_sec=timeout_sec)
    except GatewayClientError as exc:
        return _gateway_client_tool_error("job_wait", exc)

    if result.get("wait_timed_out"):
        return tool_error(
            tool="job_wait",
            code="WAIT_TIMEOUT",
            message=f"Job {job_id} did not complete within timeout",
            retryable=True,
            details={"job_id": job_id, "status": result.get("status", "running")},
            source="gateway",
        )

    return tool_success(
        tool="job_wait",
        result=result,
        source="gateway",
    )


async def _reconcile_fleet_result(job_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """Best-effort slot release after authoritative terminal gateway state.

    A reconciliation failure must not hide the gateway result.  Fail closed by
    retaining the lease and mark the response so an operator can see that
    capacity cleanup was deferred.
    """
    try:
        fleet = await get_fleet_runtime()
        if fleet is not None:
            await fleet.reconcile_gateway_result(job_id=job_id, result=result)
    except Exception:
        result = dict(result)
        result["fleet_reconcile"] = "deferred"
    return result


async def gateway_job_status_protocol(job_id: str) -> dict[str, Any]:
    async def _fn() -> dict[str, Any]:
        data = await asyncio.to_thread(_server_client().job_status, job_id)
        return await _reconcile_fleet_result(job_id, data)

    return await run_tool_async(
        tool="job_status",
        title="Job status",
        fn=_fn,
        success_text=f"Job {job_id} status retrieved.",
    )


async def gateway_job_result_protocol(
    job_id: str, redact_output: bool = True
) -> dict[str, Any]:
    async def _fn() -> dict[str, Any]:
        data = await asyncio.to_thread(
            _server_client().job_result,
            job_id,
            redact_output,
        )
        return await _reconcile_fleet_result(job_id, data)

    return await run_tool_async(
        tool="job_result",
        title="Job result",
        fn=_fn,
        success_text=f"Job {job_id} result retrieved.",
    )


async def gateway_job_cancel_protocol(job_id: str) -> dict[str, Any]:
    """Request cancellation of a gateway background job."""

    async def _fn() -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(_server_client().cancel_job, job_id)
        except GatewayClientError as exc:
            return _gateway_client_tool_error("job_cancel", exc)
        return await _reconcile_fleet_result(job_id, data)

    return await run_tool_async(
        tool="job_cancel",
        title="Cancel job",
        fn=_fn,
        success_text=f"Job {job_id} cancellation requested.",
    )


async def gateway_wait_job_protocol(
    job_id: str, timeout_sec: int | None = None
) -> dict[str, Any]:
    async def _fn() -> dict[str, Any]:
        data = await asyncio.to_thread(_server_client().wait_job, job_id, timeout_sec)
        return await _reconcile_fleet_result(job_id, data)

    return await run_tool_async(
        tool="wait_job",
        title="Wait job",
        fn=_fn,
        success_text=f"Job {job_id} completed.",
    )


async def gateway_job_wait_protocol(
    job_id: str, timeout_sec: int | None = None
) -> dict[str, Any]:
    async def _fn() -> dict[str, Any]:
        data = await asyncio.to_thread(_server_client().wait_job, job_id, timeout_sec)
        return await _reconcile_fleet_result(job_id, data)

    return await run_tool_async(
        tool="job_wait",
        title="Job wait",
        fn=_fn,
        success_text=f"Job {job_id} completed.",
    )


def gateway_repo_status(
    session_id: str | None = None, project: str | None = None
) -> dict[str, Any]:
    """Collect basic repository status using read-only commands.

    Args:
        session_id: Optional existing session ID. No new session is ever
            created here -- there's no host/credentials in this tool's
            signature to connect with. When omitted, falls back to the
            _server_client()'s configured default session (GATEWAY_SESSION_ID); if
            that isn't set either, the call fails with
            "GATEWAY_SESSION_ID is required".
        project: Project subdirectory under MCP_GATEWAY_PROJECT_ROOT. Required when
            the SSH session working directory is not a git repository.
    """

    def _status() -> dict[str, Any]:
        return _server_client().repo_status(session_id=session_id, project=project)

    return run_tool(
        tool="repo_status",
        title="Repository status",
        fn=_status,
        success_text="Collected repository status.",
    )


def gateway_working_directory(project: str) -> dict[str, Any]:
    """Print working directory within MCP_GATEWAY_PROJECT_ROOT/{project}."""
    return _run_gateway(
        tool="working_directory",
        fn=lambda: working_directory(_server_client(), project),
    )


def gateway_info(project: str) -> dict[str, Any]:
    """Return workspace info, or explicit metadata for Gitea-only projects."""
    try:
        metadata = _server_workspace_registry().project_info(project)
    except Exception:
        metadata = None
    if isinstance(metadata, dict) and metadata.get("type") == "coordination-only":
        # A Gitea-only registration is not a checkout. Never invent a
        # directory or make a remote shell call for its info response.
        return tool_success(
            tool="info",
            result={
                "project": project,
                "type": "coordination-only",
                "gitea_repo": metadata["gitea_repo"],
                "workspace_available": False,
                "is_git_repo": False,
                "note": "Gitea coordination only; no local source checkout or workspace operations.",
            },
            source="gateway",
            read_only=True,
        )

    def _info_with_resume() -> dict[str, Any]:
        data = info(_server_client(), project)
        if data.get("is_git_repo") is True:
            from app.workspace.registry import resolve_registry_root
            from examples.mcp_server.candidate_clone import candidate_resume_projection

            try:
                data["candidate_resume"] = candidate_resume_projection(
                    registry=_server_workspace_registry(),
                    project=project,
                    config_dir=resolve_registry_root(),
                )
            except Exception:
                # This optional projection must not hide the primary local
                # workspace observation or serialize internal error details.
                data["candidate_resume"] = {
                    "state": "unavailable", "atomic_snapshot": False,
                    "authorizes_mutation": False,
                }
        return data

    return _run_gateway(
        tool="info",
        fn=_info_with_resume,
    )


def gateway_git_write_capabilities(project: str) -> dict[str, Any]:
    """Read-only per-component Git metadata write-capability preflight."""
    return run_tool(
        tool="git_write_capabilities",
        title="Git write capabilities",
        fn=lambda: git_write_capabilities(_server_client(), project),
        success_text="Collected Git metadata write capabilities.",
    )


def gateway_git_status(project: str) -> dict[str, Any]:
    """Show git working tree status within a project directory."""
    return run_tool(
        tool="git_status",
        title="git status",
        fn=lambda: git_status(_server_client(), project),
        success_text="Collected project git status.",
    )


def gateway_recent_commits(project: str) -> dict[str, Any]:
    """List recent commits within a project (git log --oneline -10)."""
    return run_tool(
        tool="recent_commits",
        title="recent commits",
        fn=lambda: recent_commits(_server_client(), project),
        success_text="Collected project recent commits.",
    )


def gateway_git_diff_stat(project: str) -> dict[str, Any]:
    """Show uncommitted diff stat within a project."""
    return run_tool(
        tool="git_diff_stat",
        title="git diff stat",
        fn=lambda: git_diff_stat(_server_client(), project),
        success_text="Collected project git diff stat.",
    )


def gateway_show_changes(project: str) -> dict[str, Any]:
    """Show combined git status and diff stat within a project."""
    return run_tool(
        tool="show_changes",
        title="show changes",
        fn=lambda: show_changes(_server_client(), project),
        success_text="Collected project change summary.",
    )


def gateway_git_add(project: str, paths: list[str]) -> dict[str, Any]:
    """Stage files for commit (git add)."""
    return run_tool(
        tool="git_add",
        title="git add",
        fn=lambda: git_add(_server_client(), project, paths),
        success_text="Staged files.",
    )


def gateway_git_set_gitlink(
    project: str,
    path: str,
    old_sha: str,
    new_sha: str,
    expected_head: str,
    expected_branch: str,
    expected_index_sha256: str,
) -> dict[str, Any]:
    """Stage one reviewed mode-160000 submodule pointer under exact index/HEAD leases."""
    return run_tool(
        tool="git_set_gitlink",
        title="Stage guarded gitlink",
        fn=lambda: git_set_gitlink(
            _server_client(),
            project,
            path,
            old_sha,
            new_sha,
            expected_head,
            expected_branch,
            expected_index_sha256,
        ),
        success_text="Staged exactly one Git submodule pointer.",
    )


def gateway_git_commit(
    project: str,
    message: str,
    expected_branch: str | None = None,
    expected_head: str | None = None,
    expected_status_sha256: str | None = None,
    expected_index_sha256: str | None = None,
) -> dict[str, Any]:
    """Commit staged changes with optional content-bound Git lease guards."""
    return run_tool(
        tool="git_commit",
        title="git commit",
        fn=lambda: git_commit(
            _server_client(),
            project,
            message,
            expected_branch=expected_branch,
            expected_head=expected_head,
            expected_status_sha256=expected_status_sha256,
            expected_index_sha256=expected_index_sha256,
        ),
        success_text="Committed changes.",
    )


def gateway_git_fetch_ref(
    project: str,
    remote: str = "origin",
    branch: str = "master",
    expected_remote_head: str | None = None,
) -> dict[str, Any]:
    """Fetch one trusted remote branch into its remote-tracking ref."""
    return run_tool(
        tool="git_fetch_ref",
        title="git fetch ref",
        fn=lambda: git_fetch_ref(
            _server_client(),
            project,
            remote=remote,
            branch=branch,
            expected_remote_head=expected_remote_head,
        ),
        success_text="Fetched guarded remote ref.",
    )


def gateway_git_refresh_branch_to_head(
    project: str,
    branch: str,
    expected_current_head: str,
    target_head: str,
) -> dict[str, Any]:
    """Fast-forward the current clean branch to one exact fetched commit."""
    return run_tool(
        tool="git_refresh_branch_to_head",
        title="git refresh branch to head",
        fn=lambda: git_refresh_branch_to_head(
            _server_client(),
            project,
            branch,
            expected_current_head,
            target_head,
        ),
        success_text="Refreshed branch to exact head.",
    )


def gateway_git_sync_source_checkout(
    project: str,
    expected_remote_head: str,
    expected_current_branch: str,
    expected_current_head: str,
    expected_status_sha256: str,
    expected_index_sha256: str,
    remote: str = "origin",
    branch: str = "main",
) -> dict[str, Any]:
    """Guarded sync of a registered source checkout to an exact remote head."""
    return run_tool(
        tool="git_sync_source_checkout",
        title="git sync source checkout",
        fn=lambda: git_sync_source_checkout(
            _server_client(),
            project,
            remote=remote,
            branch=branch,
            expected_remote_head=expected_remote_head,
            expected_current_branch=expected_current_branch,
            expected_current_head=expected_current_head,
            expected_status_sha256=expected_status_sha256,
            expected_index_sha256=expected_index_sha256,
        ),
        success_text="Synced source checkout to exact remote head under Git leases.",
    )


def gateway_git_switch_existing_branch(
    project: str,
    branch: str,
    expected_current_branch: str,
    expected_current_head: str,
    expected_target_head: str,
    expected_status_sha256: str,
    expected_index_sha256: str,
) -> dict[str, Any]:
    """Switch a clean existing branch under exact Git state leases."""
    return run_tool(
        tool="git_switch_existing_branch",
        title="git switch existing branch",
        fn=lambda: git_switch_existing_branch(
            _server_client(),
            project,
            branch,
            expected_current_branch,
            expected_current_head,
            expected_target_head,
            expected_status_sha256,
            expected_index_sha256,
        ),
        success_text="Switched existing local branch under exact Git leases.",
    )


def gateway_git_create_branch(
    project: str,
    branch: str,
    base_branch: str | None = None,
    expected_base_head: str | None = None,
    expected_current_branch: str | None = None,
    expected_current_head: str | None = None,
    expected_status_sha256: str | None = None,
    expected_index_sha256: str | None = None,
) -> dict[str, Any]:
    """Create a new non-protected branch at HEAD, or at an exact fetched default.

    Exact-base mode requires all six optional lease fields, a registered
    managed candidate on its recorded feature branch, and an authoritative
    matching origin/main or origin/master. It preserves the original branch
    and never creates another checkout.
    """
    return run_tool(
        tool="git_create_branch",
        title="git create branch",
        fn=lambda: git_create_branch(
            _server_client(), project, branch, base_branch, expected_base_head,
            expected_current_branch, expected_current_head, expected_status_sha256,
            expected_index_sha256,
        ),
        success_text="Created local feature branch.",
    )


def gateway_git_update_branch_by_merge(
    project: str,
    branch: str,
    source_branch: str = "master",
    expected_head: str | None = None,
) -> dict[str, Any]:
    """Update an existing local feature branch by merging a source branch/ref into it."""
    return run_tool(
        tool="git_update_branch_by_merge",
        title="git update branch by merge",
        fn=lambda: git_update_branch_by_merge(
            _server_client(),
            project,
            branch,
            source_branch=source_branch,
            expected_head=expected_head,
        ),
        success_text="Updated branch by merge.",
    )


def gateway_git_push(
    project: str,
    remote: str = "origin",
    branch: str | None = None,
) -> dict[str, Any]:
    """Push commits to remote (git push)."""
    return run_tool(
        tool="git_push",
        title="git push",
        fn=lambda: git_push(_server_client(), project, remote=remote, branch=branch),
        success_text="Pushed to remote.",
    )


def gateway_run_tests(project: str, target: list[str] | str | None = None) -> dict[str, Any]:
    """Submit all or selected pytest tests as a background job.

    Target is a project-relative file, directory, pytest node ID or list.
    Omit target for the full suite. Poll the returned job_id with
    gateway_job_status / gateway_job_result; use run_pytest for synchronous runs.
    """
    return run_tool(
        tool="run_tests",
        title="run tests",
        fn=lambda: run_tests(_server_client(), project, target),
        success_text="Submitted project tests.",
    )


def gateway_run_lint(project: str) -> dict[str, Any]:
    """Run ruff linter within a project."""
    return run_tool(
        tool="run_lint",
        title="run lint",
        fn=lambda: run_lint(_server_client(), project),
        success_text="Ran project lint checks.",
    )


def gateway_run_compileall(project: str, target: list[str] | str | None = None) -> dict[str, Any]:
    """Run Python compileall within a project (syntax-check the tree).

    ``target`` may be a single file/dir string or a list of targets.
    Omitting it walks the whole project (service dirs pruned).
    """
    return run_tool(
        tool="run_compileall",
        title="run compileall",
        fn=lambda: run_compileall(_server_client(), project, target),
        success_text="Ran project Python compileall.",
    )


# ── Phase 2 project tools ─────────────────────────────────────────


def gateway_read_file(project: str, path: str) -> dict[str, Any]:
    """Read a file within MCP_GATEWAY_PROJECT_ROOT/{project}."""
    return run_tool(
        tool="read_file",
        title="read file",
        fn=lambda: _server_read_file()(_server_client(), project, path),
        success_text="Read project file.",
    )


def gateway_search_text(
    project: str, query: str, glob: str | None = None
) -> dict[str, Any]:
    """Search for text across project files using grep."""
    return run_tool(
        tool="search_text",
        title="search text",
        fn=lambda: search_text(_server_client(), project, query, glob=glob),
        success_text="Searched project text.",
    )


def gateway_find_files(project: str, pattern: str) -> dict[str, Any]:
    """Find files matching a glob pattern in the project."""
    return run_tool(
        tool="find_files",
        title="find files",
        fn=lambda: find_files(project, pattern),
        success_text="Found project files.",
    )


def gateway_list_files(project: str, pattern: str) -> dict[str, Any]:
    """List files matching a glob pattern using Python pathlib — no shell execution."""
    return _run_gateway(
        tool="list_files",
        fn=lambda: list_files(_server_client(), project, pattern),
    )


def gateway_tree(
    project: str,
    depth: int = 2,
    glob: str | None = None,
    max_results: int = MAX_GLOB_RESULTS,
) -> dict[str, Any]:
    """List project directory tree up to a given depth."""
    return _run_gateway(
        tool="tree",
        fn=lambda: tree(_server_client(), project, depth=depth, glob=glob, max_results=max_results),
    )


def gateway_list_tree(
    project: str,
    depth: int = 2,
    max_results: int = MAX_GLOB_RESULTS,
) -> dict[str, Any]:
    """List project directory tree using Python pathlib — no shell execution."""
    return _run_gateway(
        tool="list_tree",
        fn=lambda: list_tree(_server_client(), project, depth=depth, max_results=max_results),
    )


def gateway_git_diff(project: str, path: str | None = None) -> dict[str, Any]:
    """Show git diff (uncommitted changes) in a project."""
    return run_tool(
        tool="git_diff",
        title="git diff",
        fn=lambda: git_diff(_server_client(), project, path=path),
        success_text="Collected project git diff.",
    )


def gateway_git_diff_cached(project: str, path: str | None = None) -> dict[str, Any]:
    """Show git --cached diff (staged changes) in a project."""
    return run_tool(
        tool="git_diff_cached",
        title="git diff cached",
        fn=lambda: git_diff_cached(_server_client(), project, path=path),
        success_text="Collected project staged diff.",
    )


def gateway_show_file_diff(project: str, path: str) -> dict[str, Any]:
    """Show uncommitted diff for a specific file in the project."""
    return run_tool(
        tool="show_file_diff",
        title="show file diff",
        fn=lambda: show_file_diff(_server_client(), project, path),
        success_text="Collected file diff.",
    )


def gateway_run_pytest(project: str, target: list[str] | str | None = None) -> dict[str, Any]:
    """Run pytest on one or more targets within the project.

    ``target`` may be a single file/dir string or a list of targets.
    Omitting it runs the whole suite.
    """
    return run_tool(
        tool="run_pytest",
        title="run pytest",
        fn=lambda: run_pytest(_server_client(), project, target),
        success_text="Ran project pytest.",
    )


def gateway_run_ruff(project: str, target: list[str] | str | None = None) -> dict[str, Any]:
    """Run ruff linter on one or more targets within the project."""
    return run_tool(
        tool="run_ruff",
        title="run ruff",
        fn=lambda: run_ruff(_server_client(), project, target),
        success_text="Ran project ruff.",
    )


def gateway_run_mypy(project: str, target: list[str] | str | None = None) -> dict[str, Any]:
    """Run mypy type checks on one or more targets within the project."""
    return run_tool(
        tool="run_mypy",
        title="run mypy",
        fn=lambda: run_mypy(_server_client(), project, target),
        success_text="Ran project mypy.",
    )


def gateway_remotes(project: str) -> dict[str, Any]:
    """List git remotes for the project."""
    return run_tool(
        tool="remotes",
        title="remotes",
        fn=lambda: remotes(_server_client(), project),
        success_text="Collected project remotes.",
    )


def gateway_current_branch(project: str) -> dict[str, Any]:
    """Show current git branch for the project."""
    return run_tool(
        tool="current_branch",
        title="current branch",
        fn=lambda: current_branch(_server_client(), project),
        success_text="Collected project current branch.",
    )


def gateway_commit_head(project: str) -> dict[str, Any]:
    """Show HEAD commit SHA for the project."""
    return run_tool(
        tool="commit_head",
        title="commit HEAD",
        fn=lambda: commit_head(_server_client(), project),
        success_text="Collected project HEAD commit.",
    )


def gateway_read_handoff(project: str) -> dict[str, Any]:
    """Read bounded current-plan.md evidence in the registered host workspace."""
    return run_tool(
        tool="read_handoff",
        title="read handoff",
        fn=lambda: read_handoff(_server_client(), project),
        success_text="Read project handoff.",
    )


def gateway_write_handoff_plan(
    project: str, task: str, agent: str = "opencode", notes: str | None = None
) -> dict[str, Any]:
    """Write .ai-bridge/current-plan.md for a project (requires MCP_GATEWAY_WRITE_MODE=handoff)."""
    return run_tool(
        tool="write_handoff_plan",
        title="write handoff",
        fn=lambda: write_handoff_plan(
            _server_client(),
            project,
            task,
            agent=agent,
            notes=notes,
            registry=_server_workspace_registry(),
        ),
        success_text="Wrote project handoff plan.",
    )


def gateway_show_handoff_status(project: str) -> dict[str, Any]:
    """Observe fixed handoff metadata and bounded legacy file fingerprints.

    legacy_inventory is read-only, non-atomic and not a mutation lease.
    Unknown entries, nonempty task roots and unsafe files block inventory.
    No file contents or arbitrary entry names are returned.
    """
    return run_tool(
        tool="show_handoff_status",
        title="handoff status",
        fn=lambda: show_handoff_status(_server_client(), project),
        success_text="Checked project handoff status.",
    )


def gateway_self_test() -> dict[str, Any]:
    """Run read-only diagnostics for the MCP gateway example."""
    data = run_self_test(_server_client())
    status = data.get("status", "unknown")
    return text_result(
        tool="self_test",
        title="Gateway self-test",
        text=f"Gateway MCP self-test status: {status}",
        data=data,
    )


def gateway_latency_report() -> dict[str, Any]:
    """Return accumulated per-tool latency statistics."""
    return tool_success(
        tool="latency_report",
        result=get_tracker().summary(),
    )


def gateway_diagnostics_latency() -> dict[str, Any]:
    """Return MCP-side latency breakdown and gateway latency summary."""
    tracker = get_tracker()
    mcp_summary = tracker.summary()

    try:
        gw_data = _server_client()._get("/api/diagnostics/latency")
    except Exception:
        gw_data = {"error": "gateway diagnostics unavailable"}

    return tool_success(
        tool="diagnostics_latency",
        result={
            "mcp": mcp_summary,
            "gateway": gw_data,
        },
    )

def register_all() -> None:
    register_tool("health")(instrumented("health")(gateway_health))
    register_tool("project_list")(instrumented("project_list")(gateway_project_list))
    register_tool("scan_command")(instrumented("scan_command")(gateway_scan_command))
    register_tool("simulate")(instrumented("simulate")(gateway_simulate))
    register_tool("scan_file")(instrumented("scan_file")(gateway_scan_file))
    register_tool("project_scan_destructive")(instrumented("project_scan_destructive")(gateway_project_scan_destructive))
    register_tool("explain_pattern")(instrumented("explain_pattern")(gateway_explain_pattern))
    register_tool("list_sessions")(instrumented("list_sessions")(gateway_list_sessions))
    register_tool("session_health")(gateway_session_health)
    register_tool("execute_restricted")(gateway_execute_restricted)
    register_tool("execute_argv")(gateway_execute_argv)
    register_tool("execute_diagnostic")(gateway_execute_diagnostic)
    register_tool("list_ssh_targets")(gateway_list_ssh_targets)
    register_tool("execute_target_argv")(gateway_execute_target_argv)
    register_tool("apply_patch")(instrumented("apply_patch")(gateway_apply_patch))
    register_tool("job_status")(gateway_job_status_protocol)
    register_tool("job_result")(gateway_job_result_protocol)
    register_tool("job_cancel")(instrumented("job_cancel")(gateway_job_cancel_protocol))
    register_tool("wait_job")(gateway_wait_job_protocol)
    register_tool("job_wait")(instrumented("job_wait")(gateway_job_wait_protocol))
    register_tool("repo_status")(gateway_repo_status)
    register_tool("working_directory")(gateway_working_directory)
    register_tool("info")(gateway_info)
    register_tool("git_write_capabilities")(gateway_git_write_capabilities)
    register_tool("git_status")(gateway_git_status)
    register_tool("recent_commits")(gateway_recent_commits)
    register_tool("git_diff_stat")(gateway_git_diff_stat)
    register_tool("show_changes")(gateway_show_changes)
    register_tool("git_add")(gateway_git_add)
    register_tool("git_set_gitlink")(gateway_git_set_gitlink)
    register_tool("git_commit")(gateway_git_commit)
    register_tool("git_create_branch")(gateway_git_create_branch)
    register_tool("git_fetch_ref")(gateway_git_fetch_ref)
    register_tool("git_refresh_branch_to_head")(gateway_git_refresh_branch_to_head)
    register_tool("git_switch_existing_branch")(gateway_git_switch_existing_branch)
    register_tool("git_sync_source_checkout")(gateway_git_sync_source_checkout)
    register_tool("git_update_branch_by_merge")(gateway_git_update_branch_by_merge)
    register_tool("git_push")(gateway_git_push)
    register_tool("run_tests")(gateway_run_tests)
    register_tool("run_lint")(gateway_run_lint)
    register_tool("run_compileall")(gateway_run_compileall)
    register_tool("read_file")(gateway_read_file)
    register_tool("search_text")(gateway_search_text)
    register_tool("find_files")(gateway_find_files)
    register_tool("list_files")(gateway_list_files)
    register_tool("tree")(gateway_tree)
    register_tool("list_tree")(gateway_list_tree)
    register_tool("git_diff")(gateway_git_diff)
    register_tool("git_diff_cached")(gateway_git_diff_cached)
    register_tool("show_file_diff")(gateway_show_file_diff)
    register_tool("run_pytest")(gateway_run_pytest)
    register_tool("run_ruff")(gateway_run_ruff)
    register_tool("run_mypy")(gateway_run_mypy)
    register_tool("remotes")(gateway_remotes)
    register_tool("current_branch")(gateway_current_branch)
    register_tool("commit_head")(gateway_commit_head)
    register_tool("read_handoff")(gateway_read_handoff)
    register_tool("write_handoff_plan")(gateway_write_handoff_plan)
    register_tool("show_handoff_status")(gateway_show_handoff_status)
    register_tool("self_test")(gateway_self_test)
    register_tool("latency_report")(gateway_latency_report)
    register_tool("diagnostics_latency")(gateway_diagnostics_latency)
