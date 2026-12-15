"""Gitea REST client: read APIs plus a narrow, explicitly-allowed PR write surface."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from datetime import datetime
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit

import httpx

from .gitea_artifacts_transport import MAX_ZIP_BYTES, stream_action_artifact_zip
from .shared import (
    minimize_action_run_payload,
    validate_repo_owner_or_name,
    validate_repo_path,
)

MAX_LIMIT = 50
MAX_FILE_SIZE = 256 * 1024
# Default bound, in bytes, applied to a file's *decoded* content before it is
# returned to a caller. Centralized so both the low-level client and the MCP
# tool can opt in to a smaller, less chat-spammy cap than MAX_FILE_SIZE.
DEFAULT_GET_FILE_MAX_CONTENT_BYTES = 16 * 1024
DEFAULT_ACTION_JOB_LOG_MAX_BYTES = 64 * 1024
MAX_ACTION_JOB_LOG_BYTES = 256 * 1024
MAX_ACTION_ARTIFACT_METADATA_BYTES = 256 * 1024
MAX_ACTION_ARTIFACT_ITEMS = 64
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
_ARTIFACT_EXPIRY_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})"
)
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def validate_artifact_expires_at(value: Any) -> str | None:
    """Only publish a real RFC3339 expiry, never arbitrary provider strings."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64 or not _ARTIFACT_EXPIRY_RE.fullmatch(value):
        raise ValueError("Gitea artifact metadata has invalid expiry timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise ValueError("Gitea artifact metadata has invalid expiry timestamp") from exc
    return value

# Gitea's Actions run-list API accepts `in_progress`, while the operator-facing
# tool historically documented `running`. Normalize that alias locally so callers
# do not get an opaque remote 400 for a supported semantic state.
_ACTION_RUN_STATUS_ALIASES = {
    "running": "in_progress",
}
_ALLOWED_ACTION_RUN_STATUS_FILTERS = frozenset({"completed", "in_progress", "waiting"})

# Job-level statuses accepted by the repo-wide /actions/jobs filter. Unlike
# the run-list filter, "running" is the only alias and it maps forward to the
# remote's in_progress spelling; every other value must match exactly.
_ACTION_JOB_STATUS_ALIASES = {
    "running": "in_progress",
}
_ALLOWED_ACTION_JOB_STATUS_FILTERS = frozenset(
    {"pending", "queued", "in_progress", "failure", "success", "skipped"}
)

API_BASE = os.environ.get("GITEA_API_BASE", "https://git.example.com/api/v1")
GITEA_FORWARDED_HOST = os.environ.get("GITEA_FORWARDED_HOST", "")
GITEA_FORWARDED_PROTO = os.environ.get("GITEA_FORWARDED_PROTO", "https")

ALLOWED_ENDPOINTS = frozenset(
    {
        "/version",
        "/user",
        "/repos/{owner}/{repo}",
        "/repos/{owner}/{repo}/branches",
        "/repos/{owner}/{repo}/branches/{branch}",
        "/repos/{owner}/{repo}/branch_protections/{name}",
        "/repos/{owner}/{repo}/commits",
        "/repos/{owner}/{repo}/statuses/{sha}",
        "/repos/{owner}/{repo}/compare/{basehead}",
        "/repos/{owner}/{repo}/contents",
        "/repos/{owner}/{repo}/contents/{path}",
        "/repos/{owner}/{repo}/issues",
        "/repos/{owner}/{repo}/issues/{number}",
        "/repos/{owner}/{repo}/issues/{number}/timeline",
        "/repos/{owner}/{repo}/labels",
        "/repos/{owner}/{repo}/pulls",
        "/repos/{owner}/{repo}/pulls/{number}",
        "/repos/{owner}/{repo}/actions/runs",
        "/repos/{owner}/{repo}/actions/runs/{run_id}",
        "/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
        "/repos/{owner}/{repo}/actions/runs/{run_id}/artifacts",
        "/repos/{owner}/{repo}/actions/jobs",
        "/repos/{owner}/{repo}/actions/jobs/{job_id}",
        "/repos/{owner}/{repo}/actions/jobs/{job_id}/logs",
        "/repos/{owner}/{repo}/actions/workflows",
        "/repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs",
        "/repos/{owner}/{repo}/actions/secrets",
    }
)

# Keep write access on a separate, deliberately tiny allowlist. The MCP write
# surface exposes only explicit PR lifecycle operations; it is not a generic
# Gitea mutation client.
ALLOWED_WRITE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/pulls",
        "/repos/{owner}/{repo}/pulls/{number}/merge",
    }
)
# Coordination writes have their own narrow allowlist; generic _post remains
# restricted to pull requests.
ALLOWED_COORD_WRITE_ENDPOINTS = frozenset({
    "/repos/{owner}/{repo}/issues",
    "/repos/{owner}/{repo}/issues/{number}/comments",
})
# PATCH is not a generic mutation tool either: the close operation may
# touch exactly one endpoint, and only to set state=closed.
ALLOWED_CLOSE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/pulls/{number}",
    }
)
# Actions writes are isolated from PR writes: only rerunning one exact existing
# workflow run is allowed here. Dispatch has its own typed method and cannot
# be reached through this lifecycle POST allowlist.
ALLOWED_ACTION_WRITE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/actions/runs/{run_id}/rerun",
        "/repos/{owner}/{repo}/actions/runs/{run_id}/jobs/{job_id}/rerun",
        "/repos/{owner}/{repo}/actions/runs/{run_id}/cancel",
    }
)
# Secret writes use PUT and are isolated from lifecycle reruns.  The only
# allowed endpoint is one repository Actions secret selected by a validated
# secret-name path segment.
ALLOWED_ACTION_SECRET_WRITE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/actions/secrets/{secretname}",
    }
)
# Repository-governance writes stay separate from PR/Actions writes. Branch
# creation is the only allowed POST and repository PATCH is reserved solely
# for changing ``default_branch``.
ALLOWED_BRANCH_WRITE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/branches",
    }
)
ALLOWED_REPO_ADMIN_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}",
    }
)
ALLOWED_BRANCH_PROTECTION_CREATE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/branch_protections",
    }
)
ALLOWED_BRANCH_PROTECTION_WRITE_ENDPOINTS = frozenset(
    {
        "/repos/{owner}/{repo}/branch_protections/{name}",
    }
)
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_ACTION_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_PR_TITLE = 200
MAX_PR_BODY = 20_000


class GiteaMutationOutcomeUnknown(RuntimeError):
    """The HTTP mutation boundary was crossed but its response was unusable."""


class GiteaActionRunResponseError(ValueError):
    pass


class GiteaCommitStatusResponseError(ValueError):
    """Malformed upstream status data must never count as passing checks."""


def _validate_branch_name(value: str, label: str) -> str:
    value = value.strip()
    if (
        not value
        or not _BRANCH_RE.fullmatch(value)
        or ".." in value
        or "//" in value
        or value.endswith("/")
    ):
        raise ValueError(f"Invalid {label} branch name: {value!r}")
    return value


def _validate_action_secret_name(value: str) -> str:
    value = str(value or "").strip()
    upper = value.upper()
    if (
        not value
        or len(value) > 255
        or not _ACTION_SECRET_NAME_RE.fullmatch(value)
        or upper.startswith("GITHUB_")
        or upper.startswith("GITEA_")
    ):
        raise ValueError("invalid Gitea Actions secret name")
    return value


def _validate_branch_protection_name(value: str) -> str:
    value = str(value or "").strip()
    if (
        not value
        or len(value) > 255
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise ValueError(
            "branch protection name must be 1..255 characters without controls"
        )
    return value


def _validate_compare_basehead(value: str) -> str:
    """Validate and URL-encode Gitea's single-segment base...head parameter."""
    value = value.strip()
    separator = "..." if "..." in value else ".." if ".." in value else ""
    if not separator:
        raise ValueError("Invalid compare basehead: expected base...head")
    parts = value.split(separator)
    if len(parts) != 2:
        raise ValueError("Invalid compare basehead: expected exactly two refs")
    base = _validate_branch_name(parts[0], "compare base")
    head = _validate_branch_name(parts[1], "compare head")
    return quote(f"{base}{separator}{head}", safe="")


def _normalize_action_run_status_filter(status: str | None) -> str | None:
    if status is None:
        return None
    normalized = _ACTION_RUN_STATUS_ALIASES.get(status.strip(), status.strip())
    if normalized not in _ALLOWED_ACTION_RUN_STATUS_FILTERS:
        allowed = ", ".join(sorted(_ALLOWED_ACTION_RUN_STATUS_FILTERS | set(_ACTION_RUN_STATUS_ALIASES)))
        raise ValueError(f"status must be one of: {allowed}")
    return normalized


def _normalize_action_job_status_filter(status: str | None) -> str | None:
    if status is None:
        return None
    if not isinstance(status, str):
        raise ValueError(f"status must be a string, got {type(status).__name__}")
    stripped = status.strip()
    normalized = _ACTION_JOB_STATUS_ALIASES.get(stripped, stripped)
    if normalized not in _ALLOWED_ACTION_JOB_STATUS_FILTERS:
        allowed = ", ".join(sorted(_ALLOWED_ACTION_JOB_STATUS_FILTERS | set(_ACTION_JOB_STATUS_ALIASES)))
        raise ValueError(f"status must be one of: {allowed}")
    return normalized


def _validate_positive_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _validate_action_job_log_max_bytes(max_bytes: int) -> int:
    max_bytes = _validate_positive_int(max_bytes, "max_bytes")
    if max_bytes > MAX_ACTION_JOB_LOG_BYTES:
        raise ValueError(f"max_bytes must be <= {MAX_ACTION_JOB_LOG_BYTES}")
    return max_bytes


def _action_job_str_or_none(value: Any, label: str) -> str | None:
    """Require an emitted job string field to be exactly str or null."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"action job {label} must be a string or null")
    return value


def _action_job_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"action job {label} must be a positive integer")
    return value


def _action_job_optional_nonneg_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"action job {label} must be an integer >= 0 or null")
    return value


def _action_job_head_sha(value: Any) -> str | None:
    """Validate head_sha without normalizing or coercing remote input.

    None/absent is allowed. Any present value must be exactly a lowercase
    40-hex SHA-1; empty string, uppercase, non-string, and otherwise
    malformed remote values fail closed instead of silently becoming a
    different SHA. We never lowercase or coerce it ourselves.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("action job head_sha must be a string or null")
    if not _SHA1_RE.fullmatch(value):
        raise ValueError("action job head_sha must be a lowercase 40-character SHA-1")
    return value


def _validate_action_run_list_limit(limit: int) -> int:
    limit = _validate_positive_int(limit, "limit")
    if limit > MAX_LIMIT:
        raise ValueError(f"limit must be <= {MAX_LIMIT}")
    return limit


def _validate_action_job_limit(limit: int) -> int:
    limit = _validate_positive_int(limit, "limit")
    if limit > MAX_LIMIT:
        raise ValueError(f"limit must be <= {MAX_LIMIT}")
    return limit


def minimize_action_job_payload(job: Any) -> dict[str, Any]:
    """Validate and minimize a Gitea Actions job to a strict 14-field allowlist.

    Malformed emitted scalars fail closed with ValueError instead of being
    coerced to None: any job whose id/run_id/run_attempt/runner_id/string
    fields or head_sha do not match the contract is a remote-shape bug we
    refuse to hide from callers.
    """
    if not isinstance(job, dict):
        raise ValueError("action job payload must be an object")
    return {
        "id": _action_job_positive_int(job.get("id"), "id"),
        "run_id": _action_job_positive_int(job.get("run_id"), "run_id"),
        "run_attempt": _action_job_positive_int(job.get("run_attempt"), "run_attempt"),
        "head_branch": _action_job_str_or_none(job.get("head_branch"), "head_branch"),
        "head_sha": _action_job_head_sha(job.get("head_sha")),
        "name": _action_job_str_or_none(job.get("name"), "name"),
        "status": _action_job_str_or_none(job.get("status"), "status"),
        "conclusion": _action_job_str_or_none(job.get("conclusion"), "conclusion"),
        "runner_id": _action_job_optional_nonneg_int(job.get("runner_id"), "runner_id"),
        "runner_name": _action_job_str_or_none(job.get("runner_name"), "runner_name"),
        "started_at": _action_job_str_or_none(job.get("started_at"), "started_at"),
        "completed_at": _action_job_str_or_none(job.get("completed_at"), "completed_at"),
        "url": _action_job_str_or_none(job.get("url"), "url"),
        "run_url": _action_job_str_or_none(job.get("run_url"), "run_url"),
    }


def normalize_action_jobs_response(data: Any) -> dict[str, Any]:
    """Return the minimized repo-wide jobs response, failing closed on shape."""
    if not isinstance(data, dict):
        raise ValueError("actions jobs response must be an object")
    total_count = data.get("total_count")
    if isinstance(total_count, bool) or not isinstance(total_count, int) or total_count < 0:
        raise ValueError("total_count must be an integer >= 0")
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("jobs must be a list")
    return {
        "total_count": total_count,
        "jobs": [minimize_action_job_payload(job) for job in jobs],
    }


def _redact_action_job_log(text: str) -> tuple[str, bool]:
    """Redact common secret-bearing log fragments before returning CI logs."""
    patterns = (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASS|API_KEY|JWT|BEARER|AUTH)[A-Z0-9_]*)\s*=\s*([^\s]+)"
        ),
        re.compile(r"(?i)(Authorization:\s*)(?:Bearer|token)\s+[^\s]+"),
        re.compile(r"https?://[^\s/@:]+:[^\s/@]+@"),
    )
    redacted = text
    redacted = patterns[0].sub(r"\1=<redacted>", redacted)
    redacted = patterns[1].sub(r"\1<redacted>", redacted)
    redacted = patterns[2].sub("https://<redacted>@", redacted)
    return redacted, redacted != text


class GiteaClient:
    """Stateless async Gitea client with a separately allowlisted PR write."""

    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("GITEA_TOKEN is required")
        headers: dict[str, str] = {
            "Authorization": f"token {token}",
            "Accept": "application/json",
            "User-Agent": "agent-ssh-gateway-mcp/1.0",
        }
        if GITEA_FORWARDED_HOST:
            headers["X-Forwarded-Host"] = GITEA_FORWARDED_HOST
            headers["X-Forwarded-Proto"] = GITEA_FORWARDED_PROTO
            headers["Host"] = GITEA_FORWARDED_HOST
        self._client = httpx.AsyncClient(
            base_url=API_BASE,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )

    async def _get(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        **path_params: Any,
    ) -> Any:
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ValueError(f"Endpoint not allowed: {endpoint}")
        # Validate every path-template placeholder centrally — owner/repo
        # must never contain "/" (path-segment injection past the intended
        # /repos/{owner}/{repo}/... structure — see shared.py's docstring),
        # {path} legitimately contains "/" but never "..".
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        if "path" in path_params:
            validate_repo_path(path_params["path"])
        if "workflow_id" in path_params:
            workflow_id = path_params["workflow_id"]
            if not isinstance(workflow_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", workflow_id) or ".." in workflow_id:
                raise ValueError("Invalid workflow file name")
        if "branch" in path_params or "basehead" in path_params:
            path_params = dict(path_params)
        if "branch" in path_params:
            branch = _validate_branch_name(str(path_params["branch"]), "branch")
            path_params["branch"] = quote(branch, safe="")
        if "basehead" in path_params:
            path_params["basehead"] = _validate_compare_basehead(str(path_params["basehead"]))
        path = endpoint.format(**path_params)
        resp = await self._client.get(path, params=params)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # httpx.HTTPStatusError's own message embeds the fully-resolved
            # absolute URL (scheme + internal host + port from API_BASE,
            # e.g. http://192.0.2.103:3005/...) — FastMCP's tool-call
            # error handler sends str(exception) straight to the external
            # MCP client verbatim (mcp/server/lowlevel/server.py's
            # `except Exception as e: return self._make_error_result(str(e))`),
            # so any failed call (e.g. a 404 for a typo'd repo name — an
            # everyday mistake, not a rare failure) leaked internal
            # infrastructure topology that GITEA_FORWARDED_HOST/PROTO exist
            # specifically to hide from *successful* responses. Re-raise
            # with only the already-sanitized endpoint path, never the
            # resolved base URL.
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        return resp.json()

    async def _get_text(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        **path_params: Any,
    ) -> str:
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ValueError(f"Endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        if "job_id" in path_params:
            path_params = dict(path_params)
            path_params["job_id"] = _validate_positive_int(path_params["job_id"], "job_id")
        path = endpoint.format(**path_params)
        resp = await self._client.get(path, params=params)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        return resp.text

    async def get_user(self) -> dict[str, Any]:
        return await self._get("/user")

    async def get_version(self) -> dict[str, Any]:
        return await self._get("/version")

    async def list_pull_request_workflow_runs(
        self, owner: str, repo: str, workflow_id: str
    ) -> dict[str, Any]:
        """Compatibility entry point for the existing PR evidence contract."""
        return await self.list_ci_workflow_runs(
            owner, repo, workflow_id, event="pull_request"
        )

    async def list_ci_workflow_runs(
        self, owner: str, repo: str, workflow_id: str, *, event: str
    ) -> dict[str, Any]:
        """Bounded workflow/event-specific read for exact CI-merge attestation.

        Only the two supported merge evidence triggers are admitted. The
        workflow ID comes from the provider catalog; no arbitrary endpoint
        or dispatch input is accepted.
        """
        if event not in {"pull_request", "push"}:
            raise ValueError("unsupported Gitea CI evidence event")
        if (
            not isinstance(workflow_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", workflow_id)
            or ".." in workflow_id
        ):
            raise ValueError("invalid Gitea workflow ID")
        data = await self._get(
            "/repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs",
            params={"page": 1, "limit": 50, "event": event},
            owner=owner, repo=repo, workflow_id=workflow_id,
        )
        if not isinstance(data, dict):
            raise GiteaActionRunResponseError("invalid workflow-specific CI evidence")
        runs = data.get("workflow_runs")
        total = data.get("total_count")
        if (
            type(total) is not int
            or total < 0
            or not isinstance(runs, list)
            or len(runs) > 50
            or total < len(runs)
            or any(not isinstance(run, dict) for run in runs)
        ):
            raise GiteaActionRunResponseError("invalid workflow-specific CI evidence")
        return {
            "total_count": total,
            "workflow_runs": [minimize_action_run_payload(run) for run in runs],
        }

    async def list_workflow_runs(self, owner: str, repo: str, workflow_id: str) -> dict[str, Any]:
        """Read only this workflow's bounded run list; no generic endpoint input."""
        data = await self._get(
            "/repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs",
            params={"page": 1, "limit": 50, "event": "workflow_dispatch"},
            owner=owner, repo=repo, workflow_id=workflow_id,
        )
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise ValueError("Invalid workflow run list")
        return {"workflow_runs": [minimize_action_run_payload(r) for r in data["workflow_runs"]]}

    async def dispatch_workflow(
        self, owner: str, repo: str, workflow_id: str, ref: str, inputs: dict[str, str],
    ) -> dict[str, Any]:
        """One explicit dispatch POST, without retry or generic write access.

        Input types/schema and immutable source are checked by the journalled
        adapter before this method. Values are never included in errors.
        """
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        if not isinstance(workflow_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", workflow_id) or ".." in workflow_id:
            raise ValueError("Invalid workflow file name")
        if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
            raise ValueError("Expected an explicit workflow branch ref")
        _validate_branch_name(ref.removeprefix("refs/heads/"), "workflow")
        if not isinstance(inputs, dict) or len(inputs) > 25 or any(type(k) is not str or type(v) is not str for k, v in inputs.items()):
            raise ValueError("Expected validated string workflow inputs")
        path = f"/repos/{owner}/{repo}/actions/workflows/{quote(workflow_id, safe='')}/dispatches"
        response = await self._client.post(
            path, params={"return_run_details": "true"}, json={"ref": ref, "inputs": inputs},
        )
        if response.status_code == 204:
            return {"run_id": None}
        if not response.is_success:
            raise httpx.HTTPStatusError(
                "Gitea workflow dispatch returned HTTP " + str(response.status_code),
                request=response.request, response=response,
            )
        try:
            data = response.json()
            if response.status_code != 200 or not isinstance(data, dict) or type(data.get("workflow_run_id")) is not int or data["workflow_run_id"] < 1:
                raise ValueError
            return {"run_id": data["workflow_run_id"]}
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown("Workflow dispatch returned an unreadable success response") from exc

    async def _post(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> Any:
        """POST to the tiny mutation allowlist used by explicit write tools."""
        if endpoint not in ALLOWED_WRITE_ENDPOINTS:
            raise ValueError(f"Write endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        path = endpoint.format(**path_params)
        resp = await self._client.post(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            # A successful HTTP status means the write may already be durable.
            # Decoding its body is observational only and must never turn that
            # irreversible boundary into an apparent input error/retry signal.
            raise GiteaMutationOutcomeUnknown(
                "gitea mutation returned an undecodable success response"
            ) from exc

    async def _post_coord(self, endpoint: str, payload: dict[str, Any], **path_params: Any) -> Any:
        """Only create coordination Issues or append comments; never edit PRs."""
        if endpoint not in ALLOWED_COORD_WRITE_ENDPOINTS:
            raise ValueError("Coordination write endpoint not allowed")
        validate_repo_owner_or_name(path_params["owner"], label="owner")
        validate_repo_owner_or_name(path_params["repo"], label="repo")
        if "number" in path_params:
            path_params["number"] = _validate_positive_int(path_params["number"], "number")
        path = endpoint.format(**path_params)
        response = await self._client.post(path, json=payload)
        if response.status_code in (401, 403):
            raise PermissionError("Gitea coordination write is not authorized")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {response.status_code} {response.reason_phrase}",
                request=exc.request, response=exc.response,
            ) from None
        try:
            data = response.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown("Gitea coordination POST returned an unreadable response") from exc
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown("Gitea coordination POST returned an invalid response")
        return data

    async def _post_action(
        self,
        endpoint: str,
        **path_params: Any,
    ) -> Any:
        """POST one narrowly allowlisted Actions lifecycle operation."""
        if endpoint not in ALLOWED_ACTION_WRITE_ENDPOINTS:
            raise ValueError(f"Actions write endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        if "run_id" in path_params or "job_id" in path_params:
            path_params = dict(path_params)
        if "run_id" in path_params:
            path_params["run_id"] = _validate_positive_int(path_params["run_id"], "run_id")
        if "job_id" in path_params:
            path_params["job_id"] = _validate_positive_int(path_params["job_id"], "job_id")
        path = endpoint.format(**path_params)
        resp = await self._client.post(path)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea actions mutation returned an undecodable success response"
            ) from exc

    async def _put_action_secret(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> Any:
        """PUT one narrowly allowlisted repository Actions secret."""
        if endpoint not in ALLOWED_ACTION_SECRET_WRITE_ENDPOINTS:
            raise ValueError(f"Actions secret endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        path_params = dict(path_params)
        path_params["secretname"] = quote(
            _validate_action_secret_name(str(path_params.get("secretname") or "")),
            safe="",
        )
        path = endpoint.format(**path_params)
        resp = await self._client.put(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea actions secret mutation returned an undecodable success response"
            ) from exc

    async def _post_branch(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> Any:
        """POST one narrowly allowlisted branch-creation operation."""
        if endpoint not in ALLOWED_BRANCH_WRITE_ENDPOINTS:
            raise ValueError(f"Branch write endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        path = endpoint.format(**path_params)
        resp = await self._client.post(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea branch mutation returned an undecodable success response"
            ) from exc

    async def _patch_repo_admin(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> Any:
        """PATCH the narrowly allowlisted repository-properties endpoint."""
        if endpoint not in ALLOWED_REPO_ADMIN_ENDPOINTS:
            raise ValueError(f"Repository admin endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        path = endpoint.format(**path_params)
        resp = await self._client.patch(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea repository admin mutation returned an undecodable success response"
            ) from exc

    async def _get_optional_branch_protection(
        self,
        endpoint: str,
        **path_params: Any,
    ) -> dict[str, Any] | None:
        """GET one exact protection rule, returning None only for HTTP 404."""
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ValueError(f"Endpoint not allowed: {endpoint}")
        validate_repo_owner_or_name(path_params["owner"], label="owner")
        validate_repo_owner_or_name(path_params["repo"], label="repo")
        path_params = dict(path_params)
        path_params["name"] = quote(
            _validate_branch_protection_name(str(path_params.get("name") or "")),
            safe="",
        )
        path = endpoint.format(**path_params)
        resp = await self._client.get(path)
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("gitea branch protection response must be an object")
        return data

    async def _post_branch_protection(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> dict[str, Any]:
        """POST one narrowly allowlisted branch-protection creation."""
        if endpoint not in ALLOWED_BRANCH_PROTECTION_CREATE_ENDPOINTS:
            raise ValueError(f"Branch protection create endpoint not allowed: {endpoint}")
        validate_repo_owner_or_name(path_params["owner"], label="owner")
        validate_repo_owner_or_name(path_params["repo"], label="repo")
        path = endpoint.format(**path_params)
        resp = await self._client.post(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        try:
            data = resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea branch protection creation returned an undecodable success response"
            ) from exc
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown(
                "gitea branch protection creation returned a non-object response"
            )
        return data

    async def _patch_branch_protection(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> dict[str, Any]:
        """PATCH one narrowly allowlisted branch-protection rule."""
        if endpoint not in ALLOWED_BRANCH_PROTECTION_WRITE_ENDPOINTS:
            raise ValueError(f"Branch protection endpoint not allowed: {endpoint}")
        validate_repo_owner_or_name(path_params["owner"], label="owner")
        validate_repo_owner_or_name(path_params["repo"], label="repo")
        path_params = dict(path_params)
        path_params["name"] = quote(
            _validate_branch_protection_name(str(path_params.get("name") or "")),
            safe="",
        )
        path = endpoint.format(**path_params)
        resp = await self._client.patch(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        try:
            data = resp.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown(
                "gitea branch protection mutation returned an undecodable success response"
            ) from exc
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown(
                "gitea branch protection mutation returned a non-object response"
            )
        return data

    async def _delete_branch_protection(
        self,
        endpoint: str,
        **path_params: Any,
    ) -> bool:
        """DELETE one exact rule. Return False only for an observed HTTP 404."""
        if endpoint not in ALLOWED_BRANCH_PROTECTION_WRITE_ENDPOINTS:
            raise ValueError(f"Branch protection endpoint not allowed: {endpoint}")
        validate_repo_owner_or_name(path_params["owner"], label="owner")
        validate_repo_owner_or_name(path_params["repo"], label="repo")
        path_params = dict(path_params)
        path_params["name"] = quote(
            _validate_branch_protection_name(str(path_params.get("name") or "")),
            safe="",
        )
        path = endpoint.format(**path_params)
        resp = await self._client.delete(path)
        if resp.status_code == 404:
            return False
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        return True

    async def _patch(
        self,
        endpoint: str,
        payload: dict[str, Any],
        **path_params: Any,
    ) -> Any:
        """PATCH the single narrowly-allowlisted PR-state endpoint."""
        if endpoint not in ALLOWED_CLOSE_ENDPOINTS:
            raise ValueError(f"Write endpoint not allowed: {endpoint}")
        if "owner" in path_params:
            validate_repo_owner_or_name(path_params["owner"], label="owner")
        if "repo" in path_params:
            validate_repo_owner_or_name(path_params["repo"], label="repo")
        path = endpoint.format(**path_params)
        resp = await self._client.patch(path, json=payload)
        if resp.status_code in (401, 403):
            detail = resp.json().get("message", "unauthorized")
            raise PermissionError(f"gitea api {path}: {detail}")
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise httpx.HTTPStatusError(
                f"gitea api {path}: {resp.status_code} {resp.reason_phrase}",
                request=exc.request,
                response=exc.response,
            ) from None
        if not resp.content:
            return {}
        return resp.json()

    async def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        return await self._get("/repos/{owner}/{repo}", owner=owner, repo=repo)

    async def list_branches(
        self,
        owner: str,
        repo: str,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        # A silently clipped limit makes the caller's page metadata incorrect.
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        return await self._get(
            "/repos/{owner}/{repo}/branches",
            params={"limit": limit},
            owner=owner,
            repo=repo,
        )

    async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
        """Get one branch including Gitea's effective protection fields."""
        return await self._get(
            "/repos/{owner}/{repo}/branches/{branch}",
            owner=owner,
            repo=repo,
            branch=branch,
        )

    async def get_branch_protection(
        self,
        owner: str,
        repo: str,
        *,
        name: str,
    ) -> dict[str, Any] | None:
        """Get one exact protection rule, or None when it is absent."""
        name = _validate_branch_protection_name(name)
        return await self._get_optional_branch_protection(
            "/repos/{owner}/{repo}/branch_protections/{name}",
            owner=owner,
            repo=repo,
            name=name,
        )

    async def create_branch_protection(
        self,
        owner: str,
        repo: str,
        *,
        name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Create one protection rule from an already-validated payload."""
        name = _validate_branch_protection_name(name)
        return await self._post_branch_protection(
            "/repos/{owner}/{repo}/branch_protections",
            {"rule_name": name, "branch_name": name, **payload},
            owner=owner,
            repo=repo,
        )

    async def update_branch_protection(
        self,
        owner: str,
        repo: str,
        *,
        name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Update only caller-supplied fields on one existing rule."""
        name = _validate_branch_protection_name(name)
        return await self._patch_branch_protection(
            "/repos/{owner}/{repo}/branch_protections/{name}",
            payload,
            owner=owner,
            repo=repo,
            name=name,
        )

    async def delete_branch_protection(
        self,
        owner: str,
        repo: str,
        *,
        name: str,
    ) -> bool:
        """Delete one exact rule; False means the server observed it absent."""
        name = _validate_branch_protection_name(name)
        return await self._delete_branch_protection(
            "/repos/{owner}/{repo}/branch_protections/{name}",
            owner=owner,
            repo=repo,
            name=name,
        )

    async def create_branch_at_ref(
        self,
        owner: str,
        repo: str,
        *,
        branch: str,
        source_sha: str,
    ) -> dict[str, Any]:
        """Create exactly one branch from an exact commit SHA/ref."""
        branch = _validate_branch_name(branch, "new")
        source_sha = source_sha.strip()
        if not _SHA1_RE.fullmatch(source_sha):
            raise ValueError("source_sha must be a lowercase 40-character SHA-1")
        data = await self._post_branch(
            "/repos/{owner}/{repo}/branches",
            {"new_branch_name": branch, "old_ref_name": source_sha},
            owner=owner,
            repo=repo,
        )
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown(
                "gitea branch mutation returned a non-object response"
            )
        return data

    async def set_default_branch(
        self,
        owner: str,
        repo: str,
        *,
        branch: str,
    ) -> dict[str, Any]:
        """Set only the repository ``default_branch`` property."""
        branch = _validate_branch_name(branch, "default")
        data = await self._patch_repo_admin(
            "/repos/{owner}/{repo}",
            {"default_branch": branch},
            owner=owner,
            repo=repo,
        )
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown(
                "gitea repository admin mutation returned a non-object response"
            )
        return data

    async def list_commits(
        self,
        owner: str,
        repo: str,
        sha: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        # Never silently clamp a requested page: callers use the original
        # limit to determine whether more commits may be available.
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        params: dict[str, Any] = {"limit": limit}
        if sha:
            params["sha"] = sha
        return await self._get(
            "/repos/{owner}/{repo}/commits",
            params=params,
            owner=owner,
            repo=repo,
        )

    async def list_commit_statuses(
        self, owner: str, repo: str, sha: str, *, page: int = 1, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Read one page of statuses bound to an exact commit, never a branch."""
        if not isinstance(sha, str) or _SHA1_RE.fullmatch(sha) is None:
            raise ValueError("sha must be an exact lowercase 40-character commit SHA")
        page = _validate_positive_int(page, "page")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        data = await self._get(
            "/repos/{owner}/{repo}/statuses/{sha}",
            params={"page": page, "limit": limit},
            owner=owner, repo=repo, sha=sha,
        )
        if not isinstance(data, list) or len(data) > limit:
            raise GiteaCommitStatusResponseError("commit status page is malformed or exceeds limit")
        statuses = []
        for row in data:
            if not isinstance(row, dict):
                raise GiteaCommitStatusResponseError("commit status entry must be an object")
            context, state = row.get("context"), row.get("status")
            if not isinstance(context, str) or not context.strip() or len(context) > 255:
                raise GiteaCommitStatusResponseError("commit status context is missing or malformed")
            if state not in {"pending", "success", "error", "failure", "warning", "skipped"}:
                raise GiteaCommitStatusResponseError("commit status state is unknown")
            if "sha" in row and row["sha"] != sha:
                raise GiteaCommitStatusResponseError("status entry references a different commit")
            creator = row.get("creator")
            if creator is not None and not isinstance(creator, dict):
                raise GiteaCommitStatusResponseError("commit status creator is malformed")
            login = creator.get("login") if creator else None
            if login is not None and not isinstance(login, str):
                raise GiteaCommitStatusResponseError("commit status creator login is malformed")
            target_url = row.get("target_url")
            if isinstance(target_url, str) and len(target_url) <= 2048:
                try:
                    url = urlsplit(target_url)
                except ValueError:
                    target_url = None
                else:
                    if (
                        url.scheme not in {"https", "http"} or not url.hostname
                        or url.username is not None or url.password is not None
                        or url.query or url.fragment
                    ):
                        target_url = None
            else:
                target_url = None
            status_id = row.get("id")
            if isinstance(status_id, bool) or not isinstance(status_id, int) or status_id <= 0:
                status_id = None
            statuses.append({
                "id": status_id,
                "context": context,
                "state": state,
                "conclusion": None,  # The Gitea CommitStatus API has no conclusion field.
                "target_url": target_url,
                "creator": {"login": login} if login else None,
                "created_at": row.get("created_at") if isinstance(row.get("created_at"), str) else None,
                "updated_at": row.get("updated_at") if isinstance(row.get("updated_at"), str) else None,
            })
        return statuses

    async def compare_commits(
        self,
        owner: str,
        repo: str,
        *,
        base: str,
        head: str,
    ) -> dict[str, Any]:
        """Compare two refs as base...head using Gitea's JSON compare API."""
        base = _validate_branch_name(base, "compare base")
        head = _validate_branch_name(head, "compare head")
        return await self._get(
            "/repos/{owner}/{repo}/compare/{basehead}",
            owner=owner,
            repo=repo,
            basehead=f"{base}...{head}",
        )

    async def _resolve_file_ref(
        self,
        owner: str,
        repo: str,
        requested_ref: str | None,
    ) -> tuple[str | None, str]:
        """Resolve one symbolic/default file ref to an immutable commit SHA."""
        if requested_ref is not None:
            requested_ref = requested_ref.strip()
            if not requested_ref:
                requested_ref = None
            elif len(requested_ref) > 255:
                raise ValueError("branch/ref must be at most 255 characters")

        commits = await self.list_commits(owner, repo, sha=requested_ref, limit=1)
        if not isinstance(commits, list) or not commits or not isinstance(commits[0], dict):
            raise ValueError("gitea ref did not resolve to a commit")
        resolved_commit_sha = commits[0].get("sha")
        if not isinstance(resolved_commit_sha, str) or not _SHA1_RE.fullmatch(resolved_commit_sha):
            raise ValueError("gitea ref resolved to an invalid commit SHA")
        if requested_ref is not None and _SHA1_RE.fullmatch(requested_ref):
            if resolved_commit_sha != requested_ref:
                raise ValueError("exact commit ref resolved to a different commit SHA")
        return requested_ref, resolved_commit_sha

    async def get_file(
        self,
        owner: str,
        repo: str,
        path: str = "",
        branch: str | None = None,
        *,
        include_content: bool = True,
        max_content_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Get a file, a directory listing, or (path="") the repo root
        listing. validate_repo_path() rejects an empty path, so root
        listing must go through the path-less endpoint variant instead
        of substituting {path} at all -- P2 audit finding: there was
        previously no way to list a repo's top level through this tool.

        The requested branch/tag/SHA (or the repository default when omitted)
        is resolved once through the commits API, then the contents request is
        pinned to that immutable SHA. File metadata includes ``requested_ref``
        and ``resolved_commit_sha``; directory entries carry the same provenance.

        Content contract (keeps large base64 blobs out of chat by default):
          * include_content=False drops the "content" field and sets
            "content_omitted": true, keeping all metadata (path, name, sha,
            download_url, html_url, last_commit_sha).
          * max_content_bytes (int > 0) bounds the *decoded* content: larger
            files come back as a "[truncated N bytes > M limit]" marker with
            "truncated": true and "content_bytes": original length.
          * max_content_bytes=None falls back to MAX_FILE_SIZE (256 KiB), so
            existing callers keep their previous behavior.
        """
        # Reject an unsafe path before any ref-resolution request leaves the
        # process, preserving the path-traversal fail-closed boundary.
        if path:
            validate_repo_path(path)
        requested_ref, resolved_commit_sha = await self._resolve_file_ref(owner, repo, branch)
        params: dict[str, str] = {"ref": resolved_commit_sha}
        if path:
            result = await self._get(
                "/repos/{owner}/{repo}/contents/{path}",
                params=params,
                owner=owner,
                repo=repo,
                path=path,
            )
        else:
            result = await self._get(
                "/repos/{owner}/{repo}/contents",
                params=params,
                owner=owner,
                repo=repo,
            )
        if isinstance(result, dict):
            result["requested_ref"] = requested_ref
            result["resolved_commit_sha"] = resolved_commit_sha
        elif isinstance(result, list):
            for item in result:
                if not isinstance(item, dict):
                    raise ValueError("gitea contents listing must contain objects")
                item["requested_ref"] = requested_ref
                item["resolved_commit_sha"] = resolved_commit_sha

        if isinstance(result, dict) and "content" in result:
            if not include_content:
                result.pop("content", None)
                result["content_omitted"] = True
                return result
            import base64

            raw = base64.b64decode(result["content"])
            limit = max_content_bytes if max_content_bytes is not None else MAX_FILE_SIZE
            if limit <= 0:
                raise ValueError(
                    f"max_content_bytes must be a positive int or None, got {max_content_bytes}"
                )
            if len(raw) > limit:
                result["content"] = f"[truncated {len(raw)} bytes > {limit} limit]"
                result["content_bytes"] = len(raw)
                result["truncated"] = True
        return result

    async def list_issues(
        self,
        owner: str,
        repo: str,
        state: str = "open",
        limit: int = 30,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        limit = _validate_positive_int(limit, "limit")
        if limit > MAX_LIMIT:
            raise ValueError(f"limit must be <= {MAX_LIMIT}")
        page = _validate_positive_int(page, "page")
        return await self._get(
            "/repos/{owner}/{repo}/issues",
            # Filter BEFORE pagination: Gitea includes PRs in the Issues API
            # without this documented type discriminator.
            params={"state": state, "type": "issues", "limit": limit, "page": page},
            owner=owner,
            repo=repo,
        )

    async def get_issue(
        self,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> dict[str, Any]:
        return await self._get(
            "/repos/{owner}/{repo}/issues/{number}",
            owner=owner,
            repo=repo,
            number=issue_number,
        )

    async def create_repo_label(
        self, owner: str, repo: str, name: str, color: str, description: str,
    ) -> dict[str, Any]:
        """One fixed creation POST; no generic write or retry."""
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        response = await self._client.post(
            f"/repos/{owner}/{repo}/labels",
            json={"name": name, "color": color, "description": description},
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise GiteaMutationOutcomeUnknown("Invalid label creation response")
        return data

    async def add_issue_label(
        self, owner: str, repo: str, number: int, label_id: int,
    ) -> None:
        """One additive POST; caller owns exact state and durable intent guards."""
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        number = _validate_positive_int(number, "number")
        label_id = _validate_positive_int(label_id, "label_id")
        response = await self._client.post(
            f"/repos/{owner}/{repo}/issues/{number}/labels", json={"labels": [label_id]},
        )
        response.raise_for_status()

    async def list_repo_labels(
        self, owner: str, repo: str, *, page: int = 1, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Read one bounded repository label definition page."""
        page = _validate_positive_int(page, "page")
        limit = _validate_positive_int(limit, "limit")
        if page > 500 or limit > MAX_LIMIT:
            raise ValueError("label pagination exceeds maximum")
        return await self._get(
            "/repos/{owner}/{repo}/labels",
            params={"page": page, "limit": limit},
            owner=owner, repo=repo,
        )

    async def list_issue_timeline(
        self, owner: str, repo: str, number: int, *, limit: int = 50, page: int = 1
    ) -> list[dict[str, Any]]:
        """Return RAW paginated timeline events, never filtered comment pages.

        Gitea's /issues/{index}/comments does not document page/limit; the
        timeline endpoint does. Callers must count all events before filtering.
        """
        limit = _validate_positive_int(limit, "limit")
        if limit > MAX_LIMIT:
            raise ValueError("limit exceeds maximum")
        page = _validate_positive_int(page, "page")
        number = _validate_positive_int(number, "number")
        return await self._get(
            "/repos/{owner}/{repo}/issues/{number}/timeline",
            params={"limit": limit, "page": page},
            owner=owner, repo=repo, number=number,
        )

    async def create_coord_issue(self, owner: str, repo: str, *, title: str, body: str) -> dict[str, Any]:
        return await self._post_coord(
            "/repos/{owner}/{repo}/issues", {"title": title, "body": body},
            owner=owner, repo=repo,
        )

    async def create_coord_comment(self, owner: str, repo: str, number: int, *, body: str) -> dict[str, Any]:
        return await self._post_coord(
            "/repos/{owner}/{repo}/issues/{number}/comments", {"body": body},
            owner=owner, repo=repo, number=number,
        )

    async def close_coord_issue(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        """Dedicated Issue close; no generic PATCH allowlist expansion or retry.

        Caller must validate the coordination report, permission, state lease
        and durable operation intent before invoking this narrow transport.
        """
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        number = _validate_positive_int(number, "number")
        response = await self._client.patch(
            f"/repos/{owner}/{repo}/issues/{number}", json={"state": "closed"},
        )
        if response.status_code in (401, 403):
            raise PermissionError("Gitea Issue close is not authorized")
        response.raise_for_status()
        try:
            result = response.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown("Gitea Issue close response is unreadable") from exc
        if not isinstance(result, dict):
            raise GiteaMutationOutcomeUnknown("Gitea Issue close response is invalid")
        return result

    async def reopen_coord_issue(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        """Dedicated Issue reopen; no generic PATCH allowlist expansion or retry.

        Caller must validate the coordination report, permission, state lease
        and durable operation intent before invoking this narrow transport.
        """
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        number = _validate_positive_int(number, "number")
        response = await self._client.patch(
            f"/repos/{owner}/{repo}/issues/{number}", json={"state": "open"},
        )
        if response.status_code in (401, 403):
            raise PermissionError("Gitea Issue reopen is not authorized")
        response.raise_for_status()
        try:
            result = response.json()
        except ValueError as exc:
            raise GiteaMutationOutcomeUnknown("Gitea Issue reopen response is unreadable") from exc
        if not isinstance(result, dict):
            raise GiteaMutationOutcomeUnknown("Gitea Issue reopen response is invalid")
        return result

    async def list_pull_requests(
        self,
        owner: str,
        repo: str,
        state: str = "open",
        limit: int = 30,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        # Reject requests we cannot fulfill rather than reporting a clipped
        # page as complete to consumers that requested more than MAX_LIMIT.
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        page = _validate_positive_int(page, "page")
        return await self._get(
            "/repos/{owner}/{repo}/pulls",
            params={"state": state, "limit": limit, "page": page},
            owner=owner,
            repo=repo,
        )

    async def get_pull_request(
        self,
        owner: str,
        repo: str,
        pull_number: int,
    ) -> dict[str, Any]:
        return await self._get(
            "/repos/{owner}/{repo}/pulls/{number}",
            owner=owner,
            repo=repo,
            number=pull_number,
        )

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
    ) -> dict[str, Any]:
        """Create a same-repository pull request; merge remains out of scope."""
        title = title.strip()
        body = body.strip()
        if not title or len(title) > MAX_PR_TITLE:
            raise ValueError(f"title must be 1..{MAX_PR_TITLE} characters")
        if len(body) > MAX_PR_BODY:
            raise ValueError(f"body exceeds {MAX_PR_BODY} characters")
        head = _validate_branch_name(head, "head")
        base = _validate_branch_name(base, "base")
        if head == base:
            raise ValueError("head and base branches must differ")
        return await self._post(
            "/repos/{owner}/{repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
            owner=owner,
            repo=repo,
        )

    async def merge_pull_request(
        self,
        owner: str,
        repo: str,
        pull_number: int,
        *,
        expected_head_sha: str,
        method: str = "merge",
    ) -> dict[str, Any]:
        """Merge one PR with an optimistic-lock check on its head commit."""
        if pull_number < 1:
            raise ValueError("pull_number must be >= 1")
        expected_head_sha = expected_head_sha.strip().lower()
        if not _SHA1_RE.fullmatch(expected_head_sha):
            raise ValueError("expected_head_sha must be a 40-character SHA-1")
        if method not in {"merge", "squash"}:
            raise ValueError("merge method must be one of: merge, squash")
        return await self._post(
            "/repos/{owner}/{repo}/pulls/{number}/merge",
            {"Do": method, "head_commit_id": expected_head_sha},
            owner=owner,
            repo=repo,
            number=pull_number,
        )

    async def close_pull_request(
        self,
        owner: str,
        repo: str,
        pull_number: int,
    ) -> dict[str, Any]:
        """Close one PR (state=closed) without merging it or deleting branches."""
        if pull_number < 1:
            raise ValueError("pull_number must be >= 1")
        return await self._patch(
            "/repos/{owner}/{repo}/pulls/{number}",
            {"state": "closed"},
            owner=owner,
            repo=repo,
            number=pull_number,
        )

    # ── Gitea Actions (CI/CD) ──────────────────────────────────────

    async def list_action_runs(
        self,
        owner: str,
        repo: str,
        status: str | None = None,
        limit: int = 10,
        page: int | None = None,
    ) -> dict[str, Any]:
        limit = _validate_action_run_list_limit(limit)
        if page is not None:
            page = _validate_positive_int(page, "page")
        params: dict[str, Any] = {"limit": limit}
        if page is not None:
            params["page"] = page
        normalized_status = _normalize_action_run_status_filter(status)
        if normalized_status:
            params["status"] = normalized_status
        data = await self._get(
            "/repos/{owner}/{repo}/actions/runs",
            params=params,
            owner=owner,
            repo=repo,
        )
        if not isinstance(data, dict):
            raise GiteaActionRunResponseError(
                "gitea action runs response must contain a workflow_runs list"
            )
        runs = data.get("workflow_runs")
        if not isinstance(runs, list) or any(not isinstance(run, dict) for run in runs):
            raise GiteaActionRunResponseError(
                "gitea action runs response must contain a workflow_runs list"
            )
        data["workflow_runs"] = [minimize_action_run_payload(r) for r in runs]
        return data

    async def get_action_run(
        self,
        owner: str,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        run = await self._get(
            "/repos/{owner}/{repo}/actions/runs/{run_id}",
            owner=owner,
            repo=repo,
            run_id=run_id,
        )
        return minimize_action_run_payload(run)

    async def get_action_job(
        self,
        owner: str,
        repo: str,
        job_id: int,
    ) -> dict[str, Any]:
        job_id = _validate_positive_int(job_id, "job_id")
        job = await self._get(
            "/repos/{owner}/{repo}/actions/jobs/{job_id}",
            owner=owner,
            repo=repo,
            job_id=job_id,
        )
        return minimize_action_job_payload(job)

    async def rerun_action_run(
        self,
        owner: str,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        """Rerun one existing workflow run via Gitea's dedicated endpoint."""
        run_id = _validate_positive_int(run_id, "run_id")
        run = await self._post_action(
            "/repos/{owner}/{repo}/actions/runs/{run_id}/rerun",
            owner=owner,
            repo=repo,
            run_id=run_id,
        )
        return minimize_action_run_payload(run)

    async def rerun_action_job(
        self,
        owner: str,
        repo: str,
        run_id: int,
        job_id: int,
    ) -> dict[str, Any]:
        """Rerun one existing workflow job via Gitea's dedicated endpoint."""
        run_id = _validate_positive_int(run_id, "run_id")
        job_id = _validate_positive_int(job_id, "job_id")
        job = await self._post_action(
            "/repos/{owner}/{repo}/actions/runs/{run_id}/jobs/{job_id}/rerun",
            owner=owner,
            repo=repo,
            run_id=run_id,
            job_id=job_id,
        )
        return minimize_action_job_payload(job)

    async def cancel_action_run(
        self,
        owner: str,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        """Cancel one existing workflow run via Gitea's dedicated endpoint."""
        run_id = _validate_positive_int(run_id, "run_id")
        run = await self._post_action(
            "/repos/{owner}/{repo}/actions/runs/{run_id}/cancel",
            owner=owner,
            repo=repo,
            run_id=run_id,
        )
        return minimize_action_run_payload(run)

    async def list_action_run_artifacts(
        self, owner: str, repo: str, run_id: int
    ) -> dict[str, Any]:
        """Bounded private run metadata; never follow artifact/blob URLs.

        This endpoint is NOT a ZIP downloader. The raw response is capped
        before JSON parsing, redirects are denied, and only safe scalar
        metadata is returned. Caller still must authenticate a live PR/run.
        """
        run_id = _validate_positive_int(run_id, "run_id")
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        path = f"/repos/{owner}/{repo}/actions/runs/{run_id}/artifacts"
        if "/repos/{owner}/{repo}/actions/runs/{run_id}/artifacts" not in ALLOWED_ENDPOINTS:
            raise ValueError("artifact metadata endpoint not permitted")
        async with self._client.stream("GET", path, follow_redirects=False) as response:
            if 300 <= response.status_code < 400:
                raise ValueError("artifact metadata redirect refused")
            if response.status_code in (401, 403):
                raise PermissionError("Gitea artifact metadata authentication denied")
            if response.status_code != 200:
                raise httpx.HTTPStatusError(
                    f"gitea api {path}: unexpected status {response.status_code}",
                    request=response.request, response=response,
                )
            parts: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes(chunk_size=8192):
                total_bytes += len(chunk)
                if total_bytes > MAX_ACTION_ARTIFACT_METADATA_BYTES:
                    raise ValueError("Gitea artifact metadata response too large")
                parts.append(chunk)
        try:
            data = json.loads(b"".join(parts))
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Gitea artifact metadata is not valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("Gitea artifact metadata must be a JSON object")
        count = data.get("total_count")
        items = data.get("artifacts")
        if type(count) is not int or count < 0 or not isinstance(items, list):
            raise ValueError("Gitea artifact metadata has invalid collection shape")
        if len(items) > count or len(items) > MAX_ACTION_ARTIFACT_ITEMS:
            raise ValueError("Gitea artifact metadata exceeds the bounded collection limit")
        seen_ids: set[int] = set()
        seen_names: set[str] = set()
        minimized: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Gitea artifact metadata item must be an object")
            artifact_id = item.get("id")
            name = item.get("name")
            size = item.get("size_in_bytes")
            expired = item.get("expired")
            workflow = item.get("workflow_run")
            expiry = item.get("expires_at")
            if type(artifact_id) is not int or artifact_id <= 0 or artifact_id in seen_ids:
                raise ValueError("Gitea artifact metadata has invalid or duplicate ID")
            if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name) or name in seen_names:
                raise ValueError("Gitea artifact metadata has invalid or duplicate name")
            if type(size) is not int or size < 0 or type(expired) is not bool:
                raise ValueError("Gitea artifact metadata has invalid size or expiry")
            expiry = validate_artifact_expires_at(expiry)
            if not isinstance(workflow, dict):
                raise ValueError("Gitea artifact metadata is missing workflow identity")
            linked_run_id = workflow.get("id")
            if type(linked_run_id) is not int or linked_run_id != run_id:
                raise ValueError("Gitea artifact metadata belongs to a different run")
            linked_head = workflow.get("head_sha")
            if linked_head is not None and (
                not isinstance(linked_head, str)
                or not re.fullmatch(r"[0-9a-f]{40}", linked_head)
            ):
                raise ValueError("Gitea artifact metadata has invalid workflow head")
            linked_attempt = workflow.get("run_attempt")
            if linked_attempt is not None and (
                type(linked_attempt) is not int or linked_attempt <= 0
            ):
                raise ValueError("Gitea artifact metadata has invalid workflow attempt")
            seen_ids.add(artifact_id)
            seen_names.add(name)
            minimized.append({
                "id": artifact_id,
                "name": name,
                "size_in_bytes": size,
                "expired": expired,
                "expires_at": expiry,
                "workflow_run": {
                    "id": linked_run_id,
                    "head_sha": linked_head,
                    "run_attempt": linked_attempt,
                },
            })
        return {"total_count": count, "artifacts": minimized}

    async def list_action_run_jobs(
        self,
        owner: str,
        repo: str,
        run_id: int,
    ) -> dict[str, Any]:
        data = await self._get(
            "/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
            owner=owner,
            repo=repo,
            run_id=run_id,
        )
        return normalize_action_jobs_response(data)

    async def list_action_jobs(
        self,
        owner: str,
        repo: str,
        status: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List repository-wide Gitea Actions jobs (read-only).

        ``status`` accepts exactly pending, queued, in_progress, failure,
        success, skipped (plus the running alias mapped to in_progress).
        A non-string status, or an unknown status, is rejected here with
        ValueError before any HTTP request is made. ``page``/``limit`` must
        be positive ints (bools rejected) and limit may not exceed 50.
        The response is expected to be an object with a non-negative
        ``total_count`` and a ``jobs`` list; each job is minimized to a
        strict allowlist and malformed emitted scalars fail closed.
        """
        normalized_status = _normalize_action_job_status_filter(status)
        page = _validate_positive_int(page, "page")
        limit = _validate_action_job_limit(limit)
        params: dict[str, Any] = {"page": page, "limit": limit}
        if normalized_status:
            params["status"] = normalized_status
        data = await self._get(
            "/repos/{owner}/{repo}/actions/jobs",
            params=params,
            owner=owner,
            repo=repo,
        )
        return normalize_action_jobs_response(data)

    async def get_action_job_logs(
        self,
        owner: str,
        repo: str,
        job_id: int,
        *,
        max_bytes: int = DEFAULT_ACTION_JOB_LOG_MAX_BYTES,
    ) -> dict[str, Any]:
        max_bytes = _validate_action_job_log_max_bytes(max_bytes)
        job_id = _validate_positive_int(job_id, "job_id")
        text = await self._get_text(
            "/repos/{owner}/{repo}/actions/jobs/{job_id}/logs",
            owner=owner,
            repo=repo,
            job_id=job_id,
        )
        text, redacted = _redact_action_job_log(text)
        encoded = text.encode("utf-8", "replace")
        total_bytes = len(encoded)
        truncated = total_bytes > max_bytes
        if truncated:
            encoded = encoded[-max_bytes:]
            text = encoded.decode("utf-8", "replace")
        return {
            "job_id": job_id,
            "logs": text,
            "bytes_returned": len(encoded),
            "bytes_total_after_redaction": total_bytes,
            "truncated": truncated,
            "truncation": "tail" if truncated else None,
            "redacted": redacted,
        }

    async def list_workflows(
        self,
        owner: str,
        repo: str,
    ) -> dict[str, Any]:
        return await self._get(
            "/repos/{owner}/{repo}/actions/workflows",
            owner=owner,
            repo=repo,
        )

    async def list_action_secrets(
        self,
        owner: str,
        repo: str,
        *,
        page: int = 1,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        page = _validate_positive_int(page, "page")
        limit = _validate_action_job_limit(limit)
        data = await self._get(
            "/repos/{owner}/{repo}/actions/secrets",
            params={"page": page, "limit": limit},
            owner=owner,
            repo=repo,
        )
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("gitea actions secrets response must be a list")
        return data

    async def put_action_secret(
        self,
        owner: str,
        repo: str,
        *,
        secret_name: str,
        value: str,
        description: str,
    ) -> None:
        secret_name = _validate_action_secret_name(secret_name)
        if not isinstance(value, str) or not value:
            raise ValueError("secret value must be a non-empty string")
        if not isinstance(description, str) or not description or len(description) > 255:
            raise ValueError("secret description must be 1..255 characters")
        await self._put_action_secret(
            "/repos/{owner}/{repo}/actions/secrets/{secretname}",
            {"data": value, "description": description},
            owner=owner,
            repo=repo,
            secretname=secret_name,
        )

    async def download_action_artifact_zip(
        self,
        owner: str,
        repo: str,
        artifact_id: int,
        output: BinaryIO,
        *,
        redirect_origins: Collection[str],
        max_bytes: int = MAX_ZIP_BYTES,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Download into a caller-owned *private temporary file*, never MCP output.

        This is an internal primitive, NOT a public arbitrary-file download API.
        A higher-level caller must independently prove and re-prove the exact
        open PR / successful run / artifact identity and private storage lease.
        """
        return await stream_action_artifact_zip(
            self._client, owner, repo, artifact_id, output,
            redirect_origins=redirect_origins,
            max_bytes=max_bytes,
            expected_sha256=expected_sha256,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> GiteaClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()
