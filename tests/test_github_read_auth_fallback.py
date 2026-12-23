"""#1060: GitHub read adapter must degrade gracefully on a bad/absent token.

Root cause: GitHubClient required a token and always sent it; a bad/expired
token made GitHub answer 401 even for public repos, which surfaced as
AUTH_ERROR and blocked exact upstream revision review. Public REST reads
work unauthenticated (rate-limited), so the client now retries a 401 once
without the Authorization header, and the tool layer maps the typed
GitHubAuthError to AUTH_ERROR and 404 to NOT_FOUND.

All HTTP is mocked with httpx.MockTransport; no live network, no tokens.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "mcp_client_remote"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "mcp_server"))

from fleet.github_client import GitHubAuthError, GitHubClient  # noqa: E402

from examples.mcp_server import server as mcp_server_mod  # noqa: E402

BAD_TOKEN = "ghp_BAD-TOKEN-should-never-leak"


def _client(handler, token: str | None = BAD_TOKEN) -> GitHubClient:
    # Build the client with the mock transport from the start: assigning
    # ``client._client._transport`` after construction does not take effect
    # because httpx binds the transport in ``__init__``. Rebuild the
    # AsyncClient with the same headers/timeout as GitHubClient.__init__ so
    # the Authorization header (or its absence) is exercised as in production.
    client = GitHubClient(token)
    headers = dict(client._client.headers)
    timeout = client._client.timeout
    client._client = httpx.AsyncClient(
        base_url="https://api.github.com",
        headers=headers,
        timeout=timeout,
        transport=httpx.MockTransport(handler),
    )
    return client


def _recorded(handler_calls: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        handler_calls.append(request)
        return httpx.Response(200, json={"ok": True}, request=request)

    return handler


class TestGitHubClientAuthFallback:
    async def test_public_read_without_token_succeeds(self):
        calls: list[httpx.Request] = []
        client = _client(_recorded(calls), token=None)
        data = await client.list_commits("nicobailon", "visual-explainer", sha="main", per_page=1)
        assert data == {"ok": True}
        assert len(calls) == 1
        assert "authorization" not in calls[0].headers
        await client.aclose()

    async def test_bad_token_401_falls_back_to_unauthenticated(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            # httpx suppresses a client header with an empty per-request
            # value by sending Authorization: "" -- treat that as anonymous.
            if request.headers.get("authorization"):
                return httpx.Response(401, json={"message": "Bad credentials"}, request=request)
            return httpx.Response(200, json=[{"sha": "abc"}], request=request)

        client = _client(handler)
        data = await client.list_commits("nicobailon", "visual-explainer", sha="main", per_page=1)
        assert data == [{"sha": "abc"}]
        assert len(calls) == 2
        assert calls[0].headers["authorization"] == f"Bearer {BAD_TOKEN}"
        assert not calls[1].headers.get("authorization")
        await client.aclose()

    async def test_private_repo_bad_token_returns_auth_error_not_loop(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(401, json={"message": "Bad credentials"}, request=request)

        client = _client(handler)
        with pytest.raises(GitHubAuthError) as excinfo:
            await client.get_repo("someone", "private-repo")
        assert BAD_TOKEN not in str(excinfo.value)
        assert len(calls) == 2  # one authenticated attempt + one anonymous retry
        await client.aclose()

    async def test_403_with_bad_token_returns_auth_error_without_fallback(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(403, json={"message": "Bad credentials"}, request=request)

        client = _client(handler)
        with pytest.raises(GitHubAuthError):
            await client.get_repo("someone", "private-repo")
        assert len(calls) == 1  # 403 is not retried anonymously
        await client.aclose()

    async def test_404_raises_http_status_error_without_fallback(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(404, json={"message": "Not Found"}, request=request)

        client = _client(handler)
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            await client.list_commits("nope", "missing", per_page=1)
        assert excinfo.value.response.status_code == 404
        assert len(calls) == 1
        await client.aclose()


class _FakeRemoteClient:
    def __init__(self, methods: dict[str, AsyncMock]) -> None:
        self._methods = methods
        for name, mock in methods.items():
            setattr(self, name, mock)

    async def __aenter__(self) -> _FakeRemoteClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


def _http_status_error(status: int, path: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://api.github.com{path}")
    response = httpx.Response(status, json={"message": "x"}, request=request)
    return httpx.HTTPStatusError(f"github api {path}: {status}", request=request, response=response)


class TestToolLayerTypedErrors:
    async def test_missing_token_uses_anonymous_client(self, monkeypatch):
        seen_tokens: list[str | None] = []

        def factory(token):
            seen_tokens.append(token)
            return _FakeRemoteClient({"list_commits": AsyncMock(return_value=[{"sha": "abc"}])})

        monkeypatch.setattr(mcp_server_mod, "GitHubClient", factory)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

        result = await mcp_server_mod.github_list_commits(
            "nicobailon", "visual-explainer", sha="main", per_page=1
        )
        assert result["ok"] is True
        assert seen_tokens == [None]

    async def test_bad_token_maps_to_auth_error(self, monkeypatch):
        monkeypatch.setattr(
            mcp_server_mod,
            "GitHubClient",
            lambda token: _FakeRemoteClient(
                {"list_commits": AsyncMock(side_effect=GitHubAuthError("Bad credentials"))}
            ),
        )
        monkeypatch.setenv("GITHUB_TOKEN", BAD_TOKEN)

        result = await mcp_server_mod.github_list_commits(
            "someone", "private-repo", sha="main", per_page=1
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "AUTH_ERROR"
        assert result["error"]["retryable"] is False
        assert BAD_TOKEN not in str(result)

    async def test_404_maps_to_not_found(self, monkeypatch):
        monkeypatch.setattr(
            mcp_server_mod,
            "GitHubClient",
            lambda token: _FakeRemoteClient(
                {
                    "list_commits": AsyncMock(
                        side_effect=_http_status_error(404, "/repos/nope/missing/commits")
                    )
                }
            ),
        )
        monkeypatch.setenv("GITHUB_TOKEN", BAD_TOKEN)

        result = await mcp_server_mod.github_list_commits("nope", "missing", per_page=1)
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"
        assert result["error"]["retryable"] is False
