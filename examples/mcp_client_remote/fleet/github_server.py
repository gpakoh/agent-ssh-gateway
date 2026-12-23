"""GitHub MCP adapter — read-only REST wrapper for ChatGPT remote access."""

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

from .github_client import GitHubClient, normalize_list_response
from .shared import (
    extract_auth_token,
    get_fleet_env,
    list_pagination_meta,
    minimize_issue_payload,
    minimize_repo_payload,
    remote_api_error,
    tool_success,
)

# ── Config ────────────────────────────────────────────────────────────
INTERNAL_PORT = 8781  # FastMCP streamable-http (no auth, localhost only)

HTTP_TIMEOUT = httpx.Timeout(60.0, connect=10.0)


def _get_client() -> GitHubClient:
    # Token is optional: GitHubClient falls back to unauthenticated public
    # reads when it is absent or rejected with 401 (#1060). Private repos
    # still fail closed with a typed AUTH_ERROR.
    return GitHubClient(os.environ.get("GITHUB_TOKEN") or None)


# ── FastMCP with tools ────────────────────────────────────────────────
mcp = FastMCP("github-remote")


@mcp.tool()
async def github_get_repo(owner: str, repo: str) -> dict[str, Any]:
    """Get repository metadata including description, stars, forks, language, topics."""
    try:
        async with _get_client() as client:
            data = await client.get_repo(owner, repo)
    except Exception as exc:
        return remote_api_error("github_get_repo", "github", exc)
    return tool_success("github_get_repo", minimize_repo_payload(data, provider="github"), source="github")


@mcp.tool()
async def github_list_branches(
    owner: str,
    repo: str,
    per_page: int = 30,
) -> dict[str, Any]:
    """List branches in a repository. Returns branch names and commit SHAs."""
    try:
        async with _get_client() as client:
            raw = await client.list_branches(owner, repo, per_page=per_page)
            data = normalize_list_response(
                raw,
                meta=list_pagination_meta(len(raw), per_page),
            )
    except Exception as exc:
        return remote_api_error("github_list_branches", "github", exc)
    return tool_success("github_list_branches", data, source="github")


@mcp.tool()
async def github_list_commits(
    owner: str,
    repo: str,
    sha: str | None = None,
    per_page: int = 30,
) -> dict[str, Any]:
    """List commits in a repository. Optionally filter by branch SHA."""
    try:
        async with _get_client() as client:
            raw = await client.list_commits(owner, repo, sha=sha, per_page=per_page)
            data = normalize_list_response(raw, meta=list_pagination_meta(len(raw), per_page))
    except Exception as exc:
        return remote_api_error("github_list_commits", "github", exc)
    return tool_success("github_list_commits", data, source="github")


@mcp.tool()
async def github_get_file(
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
        return remote_api_error("github_get_file", "github", exc)
    return tool_success("github_get_file", data, source="github")


@mcp.tool()
async def github_list_issues(
    owner: str,
    repo: str,
    state: str = "open",
    per_page: int = 30,
) -> dict[str, Any]:
    """List issues in a repository. State: open, closed, all."""
    try:
        async with _get_client() as client:
            raw = await client.list_issues(owner, repo, state=state, per_page=per_page)
            data = normalize_list_response(
                [minimize_issue_payload(i, provider="github") for i in raw],
                meta=list_pagination_meta(len(raw), per_page),
            )
    except Exception as exc:
        return remote_api_error("github_list_issues", "github", exc)
    return tool_success("github_list_issues", data, source="github")


@mcp.tool()
async def github_get_issue(
    owner: str,
    repo: str,
    issue_number: int,
) -> dict[str, Any]:
    """Get details of a specific issue by number."""
    try:
        async with _get_client() as client:
            raw = await client.get_issue(owner, repo, issue_number)
            data = minimize_issue_payload(raw, provider="github")
    except Exception as exc:
        return remote_api_error("github_get_issue", "github", exc)
    return tool_success("github_get_issue", data, source="github")


@mcp.tool()
async def github_list_pull_requests(
    owner: str,
    repo: str,
    state: str = "open",
    per_page: int = 30,
) -> dict[str, Any]:
    """List pull requests in a repository. State: open, closed, all."""
    try:
        async with _get_client() as client:
            raw = await client.list_pull_requests(owner, repo, state=state, per_page=per_page)
            data = normalize_list_response(
                [minimize_issue_payload(i, provider="github") for i in raw],
                meta=list_pagination_meta(len(raw), per_page),
            )
    except Exception as exc:
        return remote_api_error("github_list_pull_requests", "github", exc)
    return tool_success("github_list_pull_requests", data, source="github")


@mcp.tool()
async def github_get_pull_request(
    owner: str,
    repo: str,
    pull_number: int,
) -> dict[str, Any]:
    """Get details of a specific pull request by number."""
    try:
        async with _get_client() as client:
            raw = await client.get_pull_request(owner, repo, pull_number)
            data = minimize_issue_payload(raw, provider="github")
    except Exception as exc:
        return remote_api_error("github_get_pull_request", "github", exc)
    return tool_success("github_get_pull_request", data, source="github")


# ── Auth proxy ────────────────────────────────────────────────────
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


# ── Main ─────────────────────────────────────────────────────────────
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
