"""Gitea MCP adapter — read-only REST wrapper incl. Actions/CI for ChatGPT."""

from __future__ import annotations

import os
import threading
from typing import Any

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .gitea_client import DEFAULT_ACTION_JOB_LOG_MAX_BYTES, GiteaClient
from .shared import (
    IssueCommentSchemaError,
    LabelCatalogSchemaError,
    classify_gitea_issue,
    extract_auth_token,
    get_fleet_env,
    issue_comment_timeline_page,
    list_confirmed_gitea_issues,
    list_pagination_meta,
    minimize_issue_payload,
    minimize_repo_payload,
    normalize_list_response,
    remote_api_error,
    repo_label_page,
    tool_error,
    tool_success,
    validate_repo_owner_or_name,
)

INTERNAL_PORT = 8782

HTTP_TIMEOUT = httpx.Timeout(60.0, connect=10.0)


def _get_client() -> GiteaClient:
    token = os.environ.get("GITEA_TOKEN", "")
    if not token:
        raise RuntimeError("GITEA_TOKEN env var is required")
    return GiteaClient(token)


mcp = FastMCP("gitea-remote")


@mcp.tool()
async def gitea_get_repo(owner: str, repo: str) -> dict[str, Any]:
    """Get repository metadata including description, visibility, language, default branch."""
    try:
        async with _get_client() as client:
            data = await client.get_repo(owner, repo)
    except Exception as exc:
        return remote_api_error("gitea_get_repo", "gitea", exc)
    return tool_success("gitea_get_repo", minimize_repo_payload(data, provider="gitea"), source="gitea")


@mcp.tool()
async def gitea_list_branches(
    owner: str,
    repo: str,
    limit: int = 30,
) -> dict[str, Any]:
    """List branches in a repository. Returns branch names and commit SHAs."""
    try:
        async with _get_client() as client:
            raw = await client.list_branches(owner, repo, limit=limit)
            data = normalize_list_response(raw, meta=list_pagination_meta(len(raw), limit))
    except Exception as exc:
        return remote_api_error("gitea_list_branches", "gitea", exc)
    return tool_success("gitea_list_branches", data, source="gitea")


@mcp.tool()
async def gitea_list_commits(
    owner: str,
    repo: str,
    sha: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """List commits in a repository. Optionally filter by branch SHA."""
    try:
        async with _get_client() as client:
            raw = await client.list_commits(owner, repo, sha=sha, limit=limit)
            data = normalize_list_response(raw, meta=list_pagination_meta(len(raw), limit))
    except Exception as exc:
        return remote_api_error("gitea_list_commits", "gitea", exc)
    return tool_success("gitea_list_commits", data, source="gitea")


@mcp.tool()
async def gitea_get_file(
    owner: str,
    repo: str,
    path: str = "",
    branch: str | None = None,
) -> dict[str, Any]:
    """Get a file or directory contents from a repository. Returns base64-encoded content or directory listing. Omit path (or pass "") to list the repository root."""
    try:
        async with _get_client() as client:
            data = await client.get_file(owner, repo, path, branch=branch)
    except Exception as exc:
        return remote_api_error("gitea_get_file", "gitea", exc)
    return tool_success("gitea_get_file", data, source="gitea")


@mcp.tool()
async def gitea_list_issues(
    owner: str,
    repo: str,
    state: str = "open",
    limit: int = 30,
) -> dict[str, Any]:
    """List actual Gitea Issues (not PRs). State: open, closed, all."""
    try:
        async with _get_client() as client:
            data = await list_confirmed_gitea_issues(client, owner, repo, state=state, limit=limit)
    except Exception as exc:
        return remote_api_error("gitea_list_issues", "gitea", exc)
    return tool_success("gitea_list_issues", data, source="gitea")


@mcp.tool()
async def gitea_get_issue(
    owner: str,
    repo: str,
    issue_number: int,
) -> dict[str, Any]:
    """Get details of a specific issue by number."""
    try:
        async with _get_client() as client:
            raw = await client.get_issue(owner, repo, issue_number)
            data = minimize_issue_payload(raw, provider="gitea")
            data["item_type"] = classify_gitea_issue(raw)
    except Exception as exc:
        return remote_api_error("gitea_get_issue", "gitea", exc)
    return tool_success("gitea_get_issue", data, source="gitea")


@mcp.tool()
async def gitea_list_repo_labels(
    owner: str, repo: str, page: int = 1, limit: int = 30,
) -> dict[str, Any]:
    """Read one bounded Gitea repository label definition page (not a mutation lease)."""
    tool = "gitea_list_repo_labels"
    try:
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        for field, value, maximum in (("page", page, 500), ("limit", limit, 50)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"Invalid {field}")
        async with _get_client() as client:
            raw = await client.list_repo_labels(owner, repo, page=page, limit=limit)
            data = repo_label_page(raw, page=page, limit=limit)
            data.update(owner=owner, repo=repo)
    except LabelCatalogSchemaError as exc:
        return tool_error(tool, "REMOTE_SCHEMA_INVALID", str(exc), source="gitea")
    except Exception as exc:
        return remote_api_error(tool, "gitea", exc)
    return tool_success(tool, data, source="gitea")


@mcp.tool()
async def gitea_list_issue_comments(
    owner: str,
    repo: str,
    issue_number: int,
    page: int = 1,
    limit: int = 30,
) -> dict[str, Any]:
    """List one bounded page of comments for a Gitea issue (not a PR)."""
    try:
        validate_repo_owner_or_name(owner, label="owner")
        validate_repo_owner_or_name(repo, label="repo")
        for field, value, maximum in (("issue_number", issue_number, None), ("page", page, 500), ("limit", limit, 50)):
            if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
                raise ValueError(f"Invalid {field}")
        async with _get_client() as client:
            issue = await client.get_issue(owner, repo, issue_number)
            if not isinstance(issue, dict) or type(issue.get("number")) is not int or issue["number"] != issue_number:
                raise IssueCommentSchemaError("Gitea returned an issue with unverifiable identity")
            if classify_gitea_issue(issue) != "issue":
                return tool_error("gitea_list_issue_comments", "POLICY_DENIED",
                                  "Issue comments are only supported for Gitea issues, not pull requests", source="gitea")
            raw = await client.list_issue_timeline(owner, repo, issue_number, page=page, limit=limit)
            data = issue_comment_timeline_page(raw, page=page, limit=limit, issue=issue)
            data.update(owner=owner, repo=repo, issue_number=issue_number)
    except IssueCommentSchemaError as exc:
        return tool_error("gitea_list_issue_comments", "REMOTE_SCHEMA_INVALID", str(exc), source="gitea")
    except Exception as exc:
        return remote_api_error("gitea_list_issue_comments", "gitea", exc)
    return tool_success("gitea_list_issue_comments", data, source="gitea")


@mcp.tool()
async def gitea_list_pull_requests(
    owner: str,
    repo: str,
    state: str = "open",
    limit: int = 30,
) -> dict[str, Any]:
    """List pull requests in a repository. State: open, closed, all."""
    try:
        async with _get_client() as client:
            raw = await client.list_pull_requests(owner, repo, state=state, limit=limit)
            data = normalize_list_response(
                [minimize_issue_payload(i, provider="gitea") for i in raw],
                meta=list_pagination_meta(len(raw), limit),
            )
    except Exception as exc:
        return remote_api_error("gitea_list_pull_requests", "gitea", exc)
    return tool_success("gitea_list_pull_requests", data, source="gitea")


@mcp.tool()
async def gitea_get_pull_request(
    owner: str,
    repo: str,
    pull_number: int,
) -> dict[str, Any]:
    """Get details of a specific pull request by number."""
    try:
        async with _get_client() as client:
            raw = await client.get_pull_request(owner, repo, pull_number)
            data = minimize_issue_payload(raw, provider="gitea")
    except Exception as exc:
        return remote_api_error("gitea_get_pull_request", "gitea", exc)
    return tool_success("gitea_get_pull_request", data, source="gitea")


# ── Gitea Actions (CI/CD) ────────────────────────────────────────


@mcp.tool()
async def gitea_list_action_runs(
    owner: str,
    repo: str,
    status: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """List Gitea Actions workflow runs. Optionally filter by status (completed, running, waiting)."""
    try:
        async with _get_client() as client:
            data = await client.list_action_runs(owner, repo, status=status, limit=limit)
    except Exception as exc:
        return remote_api_error("gitea_list_action_runs", "gitea", exc)
    return tool_success("gitea_list_action_runs", data, source="gitea")


@mcp.tool()
async def gitea_get_action_run(
    owner: str,
    repo: str,
    run_id: int,
) -> dict[str, Any]:
    """Get details of a specific Gitea Actions workflow run by ID."""
    try:
        async with _get_client() as client:
            data = await client.get_action_run(owner, repo, run_id)
    except Exception as exc:
        return remote_api_error("gitea_get_action_run", "gitea", exc)
    return tool_success("gitea_get_action_run", data, source="gitea")


@mcp.tool()
async def gitea_list_action_run_jobs(
    owner: str,
    repo: str,
    run_id: int,
) -> dict[str, Any]:
    """List jobs and their steps for a specific Gitea Actions workflow run."""
    try:
        async with _get_client() as client:
            data = await client.list_action_run_jobs(owner, repo, run_id)
    except Exception as exc:
        return remote_api_error("gitea_list_action_run_jobs", "gitea", exc)
    return tool_success("gitea_list_action_run_jobs", data, source="gitea")


@mcp.tool()
async def gitea_list_action_jobs(
    owner: str,
    repo: str,
    status: str | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    """List repository-wide Gitea Actions jobs. Optionally filter by status (pending, queued, running/in_progress, failure, success, skipped)."""
    try:
        async with _get_client() as client:
            data = await client.list_action_jobs(
                owner,
                repo,
                status=status,
                page=page,
                limit=limit,
            )
    except Exception as exc:
        return remote_api_error("gitea_list_action_jobs", "gitea", exc)
    return tool_success("gitea_list_action_jobs", data, source="gitea")


@mcp.tool()
async def gitea_get_action_job_logs(
    owner: str,
    repo: str,
    job_id: int,
    max_bytes: int = DEFAULT_ACTION_JOB_LOG_MAX_BYTES,
) -> dict[str, Any]:
    """Download a bounded, redacted tail of one Gitea Actions job log."""
    try:
        async with _get_client() as client:
            data = await client.get_action_job_logs(
                owner,
                repo,
                job_id,
                max_bytes=max_bytes,
            )
    except Exception as exc:
        return remote_api_error("gitea_get_action_job_logs", "gitea", exc)
    return tool_success("gitea_get_action_job_logs", data, source="gitea")


@mcp.tool()
async def gitea_list_workflows(
    owner: str,
    repo: str,
) -> dict[str, Any]:
    """List Gitea Actions workflow files in a repository."""
    try:
        async with _get_client() as client:
            data = await client.list_workflows(owner, repo)
    except Exception as exc:
        return remote_api_error("gitea_list_workflows", "gitea", exc)
    return tool_success("gitea_list_workflows", data, source="gitea")


# ── Auth proxy ───────────────────────────────────────────────────
def create_auth_proxy(*, upstream_port: int, valid_tokens: set[str]) -> Starlette:
    client = httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{upstream_port}",
        timeout=HTTP_TIMEOUT,
    )

    async def proxy(request: Request) -> Response:
        token = extract_auth_token(request, valid_tokens)
        if not token:
            return JSONResponse({"error": "missing or invalid auth"}, 401)

        body = await request.body()
        headers = dict(request.headers)
        headers.pop("host", None)
        resp = await client.post(
            "/mcp",
            content=body,
            headers=headers,
            params={k: v for k, v in request.query_params.items() if k != "mcp_token"},
        )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=dict(resp.headers),
        )

    return Starlette(routes=[Route("/mcp", endpoint=proxy, methods=["POST"])])


# ── Main ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    env = get_fleet_env()

    mcp.settings.host = "127.0.0.1"
    mcp.settings.port = INTERNAL_PORT
    threading.Thread(
        target=mcp.run,
        kwargs={"transport": "streamable-http"},
        daemon=True,
    ).start()

    app = create_auth_proxy(upstream_port=INTERNAL_PORT, valid_tokens={env["token"]})
    uvicorn.run(app, host=env["host"], port=env["port"])
