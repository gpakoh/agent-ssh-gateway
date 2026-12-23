import re
import time
import uuid
from typing import Any

CONTRACT_VERSION = "1"

# Patterns to redact in error messages
_INTERNAL_PATH_RE = re.compile(r"(?<!['\w])/(?:media|root|app|home|tmp|var|etc|opt|usr|mnt|data)\S*")
_API_ENDPOINT_RE = re.compile(r"(?:GET|POST|PUT|DELETE|PATCH)\s+/api/\S+")


def _redact_error_message(message: str) -> tuple[str, bool]:
    """Strip internal paths and API endpoints from error messages.

    Returns (redacted_message, was_redacted).
    """
    original = message
    message = _INTERNAL_PATH_RE.sub("[PATH]", message)
    message = _API_ENDPOINT_RE.sub("[API]", message)
    return message, message != original

ERROR_CODES = {
    "TOOL_NOT_FOUND",
    "CONTAINER_NOT_FOUND",
    "SESSION_NOT_FOUND",
    "AUTH_ERROR",
    "NOT_FOUND",
    "POLICY_VIOLATION",
    "READONLY_COMMAND",
    "WRITE_PERMISSION_DENIED",
    "WRITE_MODE_ERROR",
    "AGENT_BACKEND_BLOCKED",
    "OPENCODE_BLOCKED",
    "RATE_LIMITED",
    "RATE_LIMIT_EXCEEDED",
    "SESSION_LIMIT_EXCEEDED",
    "TIMEOUT",
    "DEPENDENCY_MISSING",
    "PROBE_UNAVAILABLE",
    "MEDIA_WORKER_UNAVAILABLE",
    "MEDIA_CONVERSION_DENIED",
    "MEDIA_IO_ERROR",
    "SKILL_PACK_UNAVAILABLE",
    "INVALID_INPUT",
    "ALREADY_EXISTS",
    "BACKLOG_ON_GITEA_BOARD",
    "AUDIT_UNAVAILABLE",
    "FLEET_CAPACITY_EXHAUSTED",
    "SOURCE_UNAVAILABLE",
    "SECRET_SOURCE_UNAVAILABLE",
    "SOURCE_HASH_MISMATCH",
    "SOURCE_REPO_STALE",
    "SOURCE_REF_NOT_AVAILABLE",
    "SOURCE_REMOTE_STATE_UNKNOWN",
    "CANDIDATE_PREPARATION_CONFLICT",
    "WORKSPACE_DIRTY",
    "WORKSPACE_VERIFICATION_FAILED",
    "INTERNAL_ERROR",
    "FILE_NOT_FOUND",
    "CONFIRM_TOKEN_INVALID",
    "CONFIRM_TOKEN_EXPIRED",
    "CONFIRM_TOKEN_CONSUMED",
    "CONFIRM_SCOPE_DENIED",
    "DOCKER_COMMAND_FAILED",
    "DOCKER_ADMIN_SCOPE_REQUIRED",
    "DOCKER_EXEC_COMMAND_BLOCKED",
    "CLASSIFIER_INPUT_DENIED",
    "DOCKER_EXEC_CONTAINER_NOT_FOUND",
    "DOCKER_EXEC_TIMEOUT",
    "DOCKER_RUN_ALLOWLIST_NOT_CONFIGURED",
    "DOCKER_RUN_IMAGE_NOT_ALLOWED",
    "DOCKER_RUN_IMAGE_INVALID",
    "DOCKER_RUN_NETWORK_POLICY_INVALID",
    "DOCKER_RUN_CONTAINER_CREATE_FAILED",
    "DANGEROUS_PERMISSIONS_BLOCKED",
    "DOCKER_RUN_TIMEOUT",
    "DOCKER_RMI_INVALID_REFERENCE",
    "DOCKER_RMI_FAILED",
    "DOCKER_VOLUME_RM_INVALID_NAME",
    "DOCKER_VOLUME_RM_FAILED",
    "DEPLOY_CONTRACT_PRECONDITION_FAILED",
    "DEPLOY_CONTRACT_OUTCOME_AMBIGUOUS",
    "DEPLOY_CONTRACT_RECOVERED_NOT_DEPLOYED",
    "DEPLOY_CONTRACT_EVIDENCE_INVALID",
    "DEPLOY_CONTRACT_FAILED",
    "DEPLOY_CONTRACT_VERIFICATION_FAILED",
    "DEPLOY_CONTRACT_UNSTABLE",
    "ONE_SHOT_PRECONDITION_UNPROVEN",
    "ONE_SHOT_PRECONDITION_CHANGED",
    "ONE_SHOT_OUTCOME_UNKNOWN",
    "ONE_SHOT_COMMAND_FAILED",
    "ONE_SHOT_EVIDENCE_INVALID",
    "CRM_PROVISION_PRECONDITION_FAILED",
    "CRM_PROVISION_OUTCOME_AMBIGUOUS",
    "CRM_PROVISION_EVIDENCE_INVALID",
    "CRM_PROVISION_FAILED",
    "CRM_PROVISION_VERIFICATION_FAILED",
    "MIGRATION_PRECONDITION_FAILED",
    "MIGRATION_CHECK_FAILED",
    "MIGRATION_INCOMPLETE_RECONCILED",
    "MIGRATION_OUTCOME_AMBIGUOUS",
    "MIGRATION_VERIFICATION_FAILED",
    "TOOL_EXECUTION_FAILED",
    "AGENT_SUBMISSION_FAILED",
    "POLICY_DENIED",
    "DIAGNOSTIC_DENIED",
    "WAIT_TIMEOUT",
    "JOB_NOT_FOUND",
    "JOB_SNAPSHOT_UNPROVEN",
    "JOB_SNAPSHOT_UNAVAILABLE",
    "JOB_NOT_CANCELLABLE",
    "PERMISSION_DENIED",
    "CHECK_FAILED",
    "PROJECT_NOT_FOUND",
    "READ_ERROR",
    "PATTERN_NOT_FOUND",
    "SCAN_ERROR",
    "REMOTE_API_ERROR",
    "REMOTE_RESPONSE_INVALID",
    "REMOTE_UNAVAILABLE",
    "GIT_AUTH_FAILED",
    "GIT_REMOTE_UNAVAILABLE",
    "GIT_NON_FAST_FORWARD",
    "GIT_PROTECTED_BRANCH",
    "GIT_REMOTE_NOT_ALLOWED",
    "GIT_LOCAL_REF_MISSING",
    "GIT_DETACHED_HEAD",
    "GIT_DEPENDENCY_MISSING",
    "GIT_OPERATION_FAILED",
    "GIT_PUSH_FAILED",
    "GIT_WRITE_PREFLIGHT_UNAVAILABLE",
    "GIT_WRITE_CAPABILITY_BLOCKED",
    "CANONICAL_WRITE_PLANE_UNAVAILABLE",
    "MERGE_CONFLICT",
    "CANDIDATE_LOCK_FAILED",
    "CANDIDATE_LOCK_TIMEOUT",
    "CANDIDATE_LINEAGE_SCAN_FAILED",
    "CANDIDATE_REQUIRED",
    "CANDIDATE_DIFF_MISMATCH",
    "CANDIDATE_EVIDENCE_MISSING",
    "CANDIDATE_JOB_NOT_SUCCESSFUL",
    "CANDIDATE_RECEIPT_INVALID",
    "CANDIDATE_SCOPE_VIOLATION",
    "CANDIDATE_STAGING_INVALID",
    "CANDIDATE_VERIFICATION_FAILED",
    "CANDIDATE_CHECK_FAILED",
    "CANDIDATE_SOURCE_UNAVAILABLE",
    "CANDIDATE_VOLUME_SUBPATH_INVALID",
    "VERIFIER_BOOTSTRAP_FAILED",
    "VERIFIER_ENV_UNAVAILABLE",
    "VERIFIER_TOOL_UNAVAILABLE",
    "VERIFIER_LOCK_BUSY",
    "VERIFIER_CHILD_TIMEOUT",
    "VERIFIER_EVIDENCE_UNAVAILABLE",
    "VERIFIER_RECEIPT_INVALID",
    "VERIFIER_PROVENANCE_UNRESOLVED",
    "REQUIRED_CHECK_FAILED",
    "PR_NOT_OPEN",
    "ISSUE_NOT_OPEN",
    "ISSUE_NOT_CLOSED",
    "STALE_ISSUE",
    "REMOTE_SCHEMA_INVALID",
    "HEAD_MISMATCH",
    "BASE_MISMATCH",
    "BASE_BRANCH_NOT_FOUND",
    "HEAD_BRANCH_NOT_FOUND",
    "PR_NOT_MERGEABLE",
    "PR_BRANCH_OUTDATED",
    "BASE_TRACKING_UNKNOWN",
    "CI_POLICY_NO_REQUIRED_CHECKS",
    "CI_POLICY_UNKNOWN",
    "CI_POLICY_CHANGED",
    "CI_NOT_CONFIGURED",
    "NO_REQUIRED_RUN_FOUND",
    "CI_TRIGGER_INCOMPATIBLE",
    "CI_EVIDENCE_INCOMPLETE",
    "CI_NOT_GREEN",
    "RUN_ID_MISMATCH",
    "RUN_STATE_UNPROVEN",
    "RUN_NOT_COMPLETED",
    "RUN_ALREADY_SUCCESSFUL",
    "RUN_NOT_RERUNNABLE",
    "JOB_ID_MISMATCH",
    "JOB_RUN_MISMATCH",
    "JOB_HEAD_MISMATCH",
    "JOB_STATE_UNPROVEN",
    "JOB_NOT_COMPLETED",
    "JOB_ALREADY_SUCCESSFUL",
    "JOB_NOT_RERUNNABLE",
    "JOB_IDENTITY_AMBIGUOUS",
    "JOB_NOT_CURRENT",
    "MERGE_NOT_CONFIRMED",
    "MUTATION_OUTCOME_UNKNOWN",
    "OPERATION_KEY_ALREADY_USED",
    "OPERATION_KEY_CONFLICT",
    "OPERATION_BUSY",
    "RECEIPT_UNAVAILABLE",
    "ACTION_CANCEL_ACCEPTED_PENDING",
    "BRANCH_EXISTS_DIFFERENT_HEAD",
    "SOURCE_SHA_UNPROVEN",
    "BRANCH_APPEARED",
    "TARGET_HEAD_MISMATCH",
    "DEFAULT_BRANCH_MISMATCH",
    "CURRENT_DEFAULT_HEAD_MISMATCH",
    "ADMIN_LEASE_CHANGED",
    "PROTECTION_STATE_MISMATCH",
    "CLOSE_NOT_CONFIRMED",
    "SECRET_PATH_DENIED",
    "FILE_READ_ERROR",
    "WORKSPACE_READONLY",
    "WORKSPACE_NOT_WRITEABLE",
    "WORKSPACE_CONTENDED",
    "PARENT_MISSING",
}

# Fixed guidance for the existing local policy classifications. No raw
# exception details, permissions changes, or alternative execution paths.
_POLICY_RECOVERY_HINTS = {
    "POLICY_VIOLATION": "Policy refused the operation; review the permitted tool contract and ask the operator to review the policy if needed. Do not bypass the denial.",
    "READONLY_COMMAND": "Command policy refused the operation; inspect the read-only tool contract or ask the operator to review the policy. Do not retry through another execution path.",
    "WRITE_PERMISSION_DENIED": "Write policy refused the operation; inspect registered workspace permissions and ask the operator to review the required access. Do not bypass the denial.",
    "WRITE_MODE_ERROR": "Write-mode policy refused the operation; ask the operator to review the authorized access profile. Do not switch execution paths to evade the restriction.",
    "AGENT_BACKEND_BLOCKED": "Agent backend policy refused the operation; ask the operator to review the approved backend contract. Do not bypass the denial.",
    "OPENCODE_BLOCKED": "OpenCode policy refused the operation; ask the operator to review the approved execution contract. Do not bypass the denial.",
}

SAFE_SOURCE_VALUES = {
    "gateway",
    "docker",
    "postgres",
    "gitea",
    "github",
    "context7",
    "agent",
    "unknown",
}


def _now_ms() -> float:
    return time.monotonic()


def _make_meta(tool_name: str | None = None) -> dict:
    return {
        "contract_version": CONTRACT_VERSION,
        "tool": tool_name or "unknown",
        "request_id": str(uuid.uuid4()),
        "duration_ms": 0,
        "truncated": False,
        "warnings": [],
    }


def tool_success(
    tool: str,
    result: Any = None,
    *,
    tool_name: str | None = None,
    duration_ms: float | None = None,
    redacted: bool = False,
    truncated: bool = False,
    source: str = "unknown",
    **extra_meta: Any,
) -> dict[str, Any]:
    effective_tool = tool_name or tool
    meta = _make_meta(effective_tool)
    meta["redacted"] = bool(redacted)
    meta["truncated"] = bool(truncated)
    meta["source"] = source if source in SAFE_SOURCE_VALUES else "unknown"
    if duration_ms is not None:
        meta["duration_ms"] = round(duration_ms, 1)
    meta.update(extra_meta)

    return {
        "ok": True,
        "tool": tool,
        "result": result,
        "error": None,
        "meta": meta,
    }


def validate_pagination(
    value: int,
    name: str,
    *,
    min_value: int = 1,
    max_value: int = 500,
) -> None:
    """Raise ValueError if a pagination parameter (per_page/limit/offset/etc.)
    is out of range.

    P2 audit finding: negative/zero per_page, limit, and offset arguments
    were accepted and passed straight through to list slicing (e.g.
    tools_list[offset:offset+limit]) or a remote API call -- not a crash,
    but silently produced confusing results (a negative offset selects
    from the end of the list; a negative/zero limit truncates or empties
    it) with no indication anything was wrong. Call sites that already
    map a bare ValueError to an INVALID_INPUT tool_error (gitea/github
    list tools via _remote_api_error, tools_manifest via _run_gateway)
    can just call this directly; others (docker_ps/images/stats) catch
    ValueError separately to return INVALID_INPUT instead of their
    subprocess-failure error code.
    """
    if value < min_value or value > max_value:
        raise ValueError(f"{name} must be between {min_value} and {max_value}, got {value}")


def tool_error(
    tool: str = "",
    code: str = "INTERNAL_ERROR",
    message: str = "An unexpected error occurred",
    *,
    tool_name: str | None = None,
    result: Any = None,
    retryable: bool = False,
    hint: str | None = None,
    details: dict[str, Any] | None = None,
    duration_ms: float | None = None,
    redacted: bool = False,
    truncated: bool = False,
    source: str = "unknown",
    **extra_meta: Any,
) -> dict[str, Any]:
    if code not in ERROR_CODES:
        code = "INTERNAL_ERROR"

    effective_tool = tool_name or tool
    meta = _make_meta(effective_tool)
    meta["truncated"] = bool(truncated)
    meta["source"] = source if source in SAFE_SOURCE_VALUES else "unknown"
    if duration_ms is not None:
        meta["duration_ms"] = round(duration_ms, 1)
    meta.update(extra_meta)

    raw_message = str(message)
    redacted_message, was_redacted = _redact_error_message(raw_message)
    meta["redacted"] = bool(redacted) or was_redacted
    if was_redacted:
        meta.setdefault("warnings", [])
        meta["warnings"].append("Error message redacted for security")

    error: dict[str, Any] = {
        "code": code,
        "message": redacted_message,
        "retryable": bool(retryable),
    }
    if hint is None:
        hint = _POLICY_RECOVERY_HINTS.get(code)
    if hint is not None:
        error["hint"] = str(hint)
    if details is not None:
        error["details"] = details

    return {
        "ok": False,
        "tool": tool,
        "result": result,
        "error": error,
        "meta": meta,
    }


def build_command_result(
    outcome: str,
    exit_code: int,
    stdout: str = "",
    stderr: str = "",
    execution_duration_ms: int | None = None,
    job_id: str | None = None,
    timestamps: dict | None = None,
    cwd: str | None = None,
) -> dict:
    result = {
        "outcome": outcome,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "execution_duration_ms": execution_duration_ms,
        "job_id": job_id,
    }
    if timestamps:
        result["timestamps"] = timestamps
    if cwd is not None:
        result["cwd"] = cwd
    return result


# Legacy helpers — kept for backward compatibility.
# Use tool_success() / tool_error() for new code.


def text_result(
    *,
    tool: str,
    title: str,
    text: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a structured MCP-compatible tool result."""
    structured = data or {}
    return {
        "content": [
            {
                "type": "text",
                "text": text,
            }
        ],
        "structuredContent": structured,
        "_meta": {
            "agent_ssh_gateway_tool": tool,
            "agent_ssh_gateway_title": title,
        },
    }


def error_result(
    *,
    tool: str,
    title: str,
    error: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a structured MCP-compatible error result."""
    structured = {
        "error": error,
        **(data or {}),
    }
    return {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": f"Error: {error}",
            }
        ],
        "structuredContent": structured,
        "_meta": {
            "agent_ssh_gateway_tool": tool,
            "agent_ssh_gateway_title": title,
        },
    }


def normalize_tool_result(
    tool: str,
    value: Any,
    *,
    source: str = "unknown",
    **extra_meta: Any,
) -> dict[str, Any]:
    """Wrap an arbitrary return value into the canonical envelope.

    Handles common cases:
    - ``dict`` with ``"ok"`` key → assumed already canonical, returned as-is.
    - ``dict`` with ``"error"`` key → wrapped as tool_error.
    - ``str`` starting with ``"error:"`` or ``"Error:"`` → wrapped as tool_error.
    - Everything else → wrapped as tool_success with result=value.
    """
    if isinstance(value, dict) and "ok" in value:
        return value

    if isinstance(value, dict) and "error" in value:
        return tool_error(
            tool=tool,
            message=str(value["error"]),
            result=value.get("result"),
            source=source,
            **extra_meta,
        )

    if isinstance(value, str) and value.lower().startswith("error:"):
        return tool_error(
            tool=tool,
            code="INTERNAL_ERROR",
            message=value,
            source=source,
            **extra_meta,
        )

    return tool_success(
        tool=tool,
        result=value,
        source=source,
        **extra_meta,
    )
