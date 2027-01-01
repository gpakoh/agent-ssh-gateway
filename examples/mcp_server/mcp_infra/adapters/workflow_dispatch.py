"""Typed Gitea workflow dispatch in the explicit write/admin MCP mode."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

import httpx
from pydantic import StrictBool, StrictFloat, StrictInt, StrictStr
from tool_results import tool_error, tool_success

from app.gitea_workflow_dispatch import (
    KEY,
    NAME,
    SHA,
    DispatchRefused,
    dispatch_status,
    dispatch_workflow,
)
from examples.mcp_server.mcp_infra.tool_registry import register_tool

_WORKFLOW = re.compile(
    r"(?:\.gitea|\.github)/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml\Z"
)


def _invalid(tool: str, field: str, expected: str) -> dict[str, Any]:
    """Typed INVALID_INPUT for pure pre-validation, before registry/token I/O."""
    return tool_error(
        tool=tool,
        code="INVALID_INPUT",
        message="Invalid workflow dispatch argument",
        details={"field": field, "expected": expected},
        retryable=False,
        source="gitea",
    )


def _validate_target(tool: str, owner: Any, repo: Any, workflow: Any, ref: Any) -> dict[str, Any] | None:
    if not all(isinstance(x, str) and NAME.fullmatch(x) for x in (owner, repo)):
        return _invalid(tool, "owner", "repository owner name") if not (
            isinstance(owner, str) and NAME.fullmatch(owner)
        ) else _invalid(tool, "repo", "repository name")
    if not isinstance(workflow, str) or not _WORKFLOW.fullmatch(workflow) or ".." in workflow:
        return _invalid(tool, "workflow_path", "one repository workflow YAML path")
    if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
        return _invalid(tool, "ref", "explicit refs/heads/<branch>")
    branch = ref.removeprefix("refs/heads/")
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch)
        or any(x in branch for x in ("..", "//"))
        or branch.endswith(("/", ".", ".lock"))
    ):
        return _invalid(tool, "ref", "explicit refs/heads/<branch>")
    return None


def _validate_inputs(tool: str, inputs: Any) -> dict[str, Any] | None:
    if not isinstance(inputs, dict) or len(inputs) > 25:
        return _invalid(tool, "inputs", "up to 25 scalar entries")
    for name, value in inputs.items():
        if not isinstance(name, str) or not name:
            return _invalid(tool, "inputs", "non-empty string input names")
        if isinstance(value, bool) or type(value) in (str, int):
            continue
        if type(value) is float and math.isfinite(value):
            continue
        return _invalid(tool, "inputs", "finite JSON scalar input values")
    try:
        json.dumps(inputs, allow_nan=False)
    except (TypeError, ValueError):
        return _invalid(tool, "inputs", "finite JSON scalar input values")
    return None


def _validate_dispatch(
    tool: str, *, owner: Any, repo: Any, workflow_path: Any, ref: Any,
    expected_ref_sha: Any, inputs: Any, operation_key: Any, reason: Any,
    dry_run: Any,
) -> dict[str, Any] | None:
    if invalid := _validate_target(tool, owner, repo, workflow_path, ref):
        return invalid
    if not isinstance(expected_ref_sha, str) or not SHA.fullmatch(expected_ref_sha):
        return _invalid(tool, "expected_ref_sha", "40-character lowercase hex SHA")
    if not isinstance(operation_key, str) or not KEY.fullmatch(operation_key):
        return _invalid(
            tool, "operation_key",
            "8..128 characters: letter or digit, then letters, digits, _ . : -",
        )
    if invalid := _validate_inputs(tool, inputs):
        return invalid
    if not isinstance(reason, str) or not 20 <= len(reason) <= 500:
        return _invalid(tool, "reason", "string of 20..500 characters")
    if type(dry_run) is not bool:
        return _invalid(tool, "dry_run", "boolean")
    return None


def _validate_status(
    tool: str, *, owner: Any, repo: Any, operation_key: Any
) -> dict[str, Any] | None:
    if not all(isinstance(x, str) and NAME.fullmatch(x) for x in (owner, repo)):
        return _invalid(tool, "owner", "repository owner name") if not (
            isinstance(owner, str) and NAME.fullmatch(owner)
        ) else _invalid(tool, "repo", "repository name")
    if not isinstance(operation_key, str) or not KEY.fullmatch(operation_key):
        return _invalid(
            tool, "operation_key",
            "8..128 characters: letter or digit, then letters, digits, _ . : -",
        )
    return None


def _context(owner: str, repo: str) -> tuple[Any, str, Path]:
    from examples.mcp_server.mcp_infra.adapters import coordination_adapter, remote

    if owner != coordination_adapter._owner():
        raise DispatchRefused(
            "AUTH_ERROR", "Workflow owner is outside the registered project owner"
        )
    try:
        coordination_adapter._registered(repo)
    except ValueError as exc:
        raise DispatchRefused(
            "AUTH_ERROR", "Target repository is not a registered source project"
        ) from exc
    fingerprint = remote._caller_fingerprint()
    if not fingerprint:
        raise DispatchRefused("AUTH_ERROR", "Authenticated caller identity is required")
    token = os.environ.get("GITEA_TOKEN")
    if not token:
        raise DispatchRefused("DEPENDENCY_MISSING", "GITEA_TOKEN is not configured")
    return (
        remote._server_gitea_client()(token),
        hashlib.sha256(fingerprint.encode()).hexdigest(),
        Path(os.environ.get("MCP_AUDIT_LOG_PATH", "logs/mcp_audit.jsonl")).parent
        / "workflow-dispatch",
    )


def _audit(metadata: dict[str, Any]) -> None:
    from examples.mcp_server.mcp_audit import McpAuditEvent
    from examples.mcp_server.mcp_infra.adapters import remote

    try:
        remote._get_gitea_audit_logger().append_required(
            McpAuditEvent(
                event_type="mcp.gitea_dispatch_intent",
                tool="gitea_dispatch_workflow",
                action="workflow_dispatch",
                decision="allow",
                reason="Explicit operator workflow dispatch; values retained only as a fingerprint",
                metadata=metadata,
            )
        )
    except Exception as exc:
        raise DispatchRefused(
            "AUDIT_UNAVAILABLE", "Required dispatch audit could not be persisted"
        ) from exc


def _fail(tool: str, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, DispatchRefused):
        return tool_error(tool=tool, code=exc.code, message=str(exc), source="gitea")
    if isinstance(exc, PermissionError):
        return tool_error(
            tool=tool, code="AUTH_ERROR", message="Gitea repository access denied", source="gitea"
        )
    if isinstance(exc, httpx.HTTPStatusError):
        return tool_error(
            tool=tool,
            code="CAPABILITY_UNAVAILABLE",
            message="Gitea workflow preflight endpoint is unavailable",
            source="gitea",
        )
    return tool_error(
        tool=tool,
        code="DISPATCH_UNAVAILABLE",
        message="Dispatch operation unavailable; read status with the same operation key before retrying",
        retryable=False,
        source="gitea",
    )


async def gitea_dispatch_workflow(
    owner: str,
    repo: str,
    workflow_path: str,
    ref: str,
    expected_ref_sha: str,
    inputs: dict[str, StrictStr | StrictBool | StrictInt | StrictFloat],
    operation_key: str,
    reason: str,
    dry_run: StrictBool = False,
) -> dict[str, Any]:
    """Explicitly dispatch a reviewed workflow in a registered repository.

    Requires repo+admin scope, canonical repository administrator permission,
    expected branch SHA, schema-typed non-secret inputs and a stable operation
    key. dry_run validates without dispatching. A durable receipt precedes POST.
    Reusing a key never sends POST again, including after a lost response/crash.
    Read gitea_workflow_dispatch_status to reconcile. accepted_unbound or unknown
    is not success; only a directly returned and checked run ID is verified.
    verified attests run identity, not its conclusion. Branch pre/post checks
    detect drift, but Gitea has no atomic expected-SHA dispatch primitive.
    """
    tool = "gitea_dispatch_workflow"
    if invalid := _validate_dispatch(
        tool,
        owner=owner,
        repo=repo,
        workflow_path=workflow_path,
        ref=ref,
        expected_ref_sha=expected_ref_sha,
        inputs=inputs,
        operation_key=operation_key,
        reason=reason,
        dry_run=dry_run,
    ):
        return invalid
    try:
        client, actor, journal = _context(owner, repo)
        async with client:
            result = await dispatch_workflow(
                client,
                owner=owner,
                repo=repo,
                workflow=workflow_path,
                ref=ref,
                expected_ref_sha=expected_ref_sha,
                inputs=inputs,
                operation_key=operation_key,
                reason=reason,
                actor=actor,
                journal_dir=journal,
                audit=_audit,
                dry_run=dry_run,
            )
    except Exception as exc:
        return _fail(tool, exc)
    return tool_success(tool, result=result, source="gitea")


async def gitea_workflow_dispatch_status(
    owner: str, repo: str, operation_key: str
) -> dict[str, Any]:
    """Read one caller-bound dispatch receipt and reconcile only by GET.

    Never dispatches or chooses an unproven candidate run after a lost POST
    response. not_found applies to this configured persistent journal only.
    """
    tool = "gitea_workflow_dispatch_status"
    if invalid := _validate_status(tool, owner=owner, repo=repo, operation_key=operation_key):
        return invalid
    try:
        client, actor, journal = _context(owner, repo)
        async with client:
            result = await dispatch_status(
                client,
                owner=owner,
                repo=repo,
                operation_key=operation_key,
                actor=actor,
                journal_dir=journal,
            )
    except Exception as exc:
        return _fail(tool, exc)
    return tool_success(tool, result=result, source="gitea")


def register_all() -> None:
    register_tool("gitea_dispatch_workflow")(gitea_dispatch_workflow)
    register_tool("gitea_workflow_dispatch_status")(gitea_workflow_dispatch_status)
