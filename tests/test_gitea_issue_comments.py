"""Read-only Gitea issue comments page (#1118)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from examples.mcp_server.mcp_infra.adapters import remote


def _raw_comment(index: int, *, body: str = "hello") -> dict[str, object]:
    return {
        "id": 1000 + index,
        "type": "comment",
        "body": body,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:01:00Z",
        "html_url": f"https://git.example.com/gpakoh/web-ssh-gateway/issues/42#issuecomment-{1000 + index}",
        "user": {
            "login": "alice",
            "full_name": "Alice Example",
            "id": 7,
            "email": "alice@example.com",
            "is_admin": True,
            "last_login": "2026-01-02T00:00:00Z",
        },
        "issue_url": "https://git.example.com/api/v1/repos/gpakoh/web-ssh-gateway/issues/42",
    }


class TestIssueCommentInputValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "field"),
        [
            ({"issue_number": 0}, "issue_number"),
            ({"issue_number": -1}, "issue_number"),
            ({"issue_number": True}, "issue_number"),
            ({"issue_number": "1"}, "issue_number"),
            ({"page": 0}, "page"),
            ({"page": -1}, "page"),
            ({"page": True}, "page"),
            ({"page": "1"}, "page"),
            ({"limit": 0}, "limit"),
            ({"limit": -1}, "limit"),
            ({"limit": 51}, "limit"),
            ({"limit": True}, "limit"),
            ({"limit": "1"}, "limit"),
        ],
    )
    async def test_rejects_invalid_paging_before_auth(self, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object], field: str) -> None:
        monkeypatch.delenv("GITEA_TOKEN", raising=False)
        args = {"owner": "gpakoh", "repo": "web-ssh-gateway", "issue_number": 42, "page": 1, "limit": 30}
        args.update(kwargs)
        with patch.object(remote, "_server_gitea_client", side_effect=AssertionError("client must not be constructed")):
            result = await remote.gitea_list_issue_comments(**args)

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["error"]["details"]["field"] == field
        assert result["error"]["retryable"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("field", "invalid"),
        [
            ("owner", "../bad"),
            ("owner", "bad/owner"),
            ("owner", " bad"),
            ("repo", "../bad"),
            ("repo", "bad/repo"),
            ("repo", "bad\nrepo"),
        ],
    )
    async def test_rejects_unsafe_identity_before_auth(self, monkeypatch: pytest.MonkeyPatch, field: str, invalid: object) -> None:
        monkeypatch.delenv("GITEA_TOKEN", raising=False)
        owner = "gpakoh" if field != "owner" else invalid
        repo = "web-ssh-gateway" if field != "repo" else invalid
        with patch.object(remote, "_server_gitea_client", side_effect=AssertionError("client must not be constructed")):
            result = await remote.gitea_list_issue_comments(owner, repo, 42, page=1, limit=30)  # type: ignore[arg-type]

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["error"]["details"]["field"] == field


class TestIssueCommentRead:
    @pytest.mark.asyncio
    async def test_returns_bounded_minimized_comments_with_pagination(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITEA_TOKEN", "test-only-token")
        client = AsyncMock()
        client.get_issue.return_value = {"number": 42, "state": "open", "pull_request": None}
        client.list_issue_timeline.return_value = [_raw_comment(1, body="a" * 5000), _raw_comment(2, body="short")]
        with patch.object(remote, "_server_gitea_client") as factory:
            factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
            factory.return_value.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await remote.gitea_list_issue_comments("gpakoh", "web-ssh-gateway", 42, page=2, limit=2)

        assert result["ok"] is True
        client.get_issue.assert_awaited_once_with("gpakoh", "web-ssh-gateway", 42)
        client.list_issue_timeline.assert_awaited_once_with("gpakoh", "web-ssh-gateway", 42, page=2, limit=2)
        data = result["result"]
        assert data["owner"] == "gpakoh"
        assert data["repo"] == "web-ssh-gateway"
        assert data["issue_number"] == 42
        assert data["page"] == 2
        assert data["per_page"] == 2
        assert data["count"] == 2
        assert data["truncated"] is True  # full page
        assert len(data["items"]) == 2
        first = data["items"][0]
        assert first["id"] == 1001
        assert first["user"] == {"login": "alice"}
        assert "email" not in str(first)
        assert "is_admin" not in str(first)
        assert "last_login" not in str(first)
        assert "issue_url" not in str(first)
        assert first["body_truncated"] is True
        assert len(first["body"]) < 5000
        assert data["items"][1]["body_truncated"] is False

    @pytest.mark.asyncio
    async def test_rejects_pull_request_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITEA_TOKEN", "test-only-token")
        client = AsyncMock()
        client.get_issue.return_value = {
            "number": 7,
            "state": "open",
            "pull_request": {"url": "https://git.example.com/api/v1/repos/gpakoh/web-ssh-gateway/pulls/7"},
        }
        with patch.object(remote, "_server_gitea_client") as factory:
            factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
            factory.return_value.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await remote.gitea_list_issue_comments("gpakoh", "web-ssh-gateway", 7)

        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"
        client.list_issue_timeline.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unauthorized_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITEA_TOKEN", "test-only-token")
        client = AsyncMock()
        client.get_issue.side_effect = PermissionError("Gitea API 403: forbidden")
        with patch.object(remote, "_server_gitea_client") as factory:
            factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
            factory.return_value.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await remote.gitea_list_issue_comments("gpakoh", "web-ssh-gateway", 42)

        assert result["ok"] is False
        assert result["error"]["code"] == "AUTH_ERROR"
        assert "403" not in result["error"]["message"].lower() or "forbidden" in result["error"]["message"].lower()

    @pytest.mark.asyncio
    async def test_malformed_comment_response_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITEA_TOKEN", "test-only-token")
        client = AsyncMock()
        client.get_issue.return_value = {"number": 42, "state": "open", "pull_request": None}
        client.list_issue_timeline.side_effect = ValueError("Gitea issue comments response must be a list")
        with patch.object(remote, "_server_gitea_client") as factory:
            factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
            factory.return_value.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await remote.gitea_list_issue_comments("gpakoh", "web-ssh-gateway", 42)

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT" or result["error"]["code"] == "REMOTE_API_ERROR"


class TestIssueCommentRegistrationParity:
    def test_scope_mode_and_server_registration(self) -> None:
        from examples.mcp_server import server, tool_modes, tool_scopes

        assert "gitea_list_issue_comments" in tool_scopes.TOOL_SCOPES
        assert tool_scopes.TOOL_SCOPES["gitea_list_issue_comments"] == ["mcp:repo"]
        assert "gitea_list_issue_comments" in tool_modes.TOOL_NAMES_BY_MODE["mcp_client"]
        assert "gitea_list_issue_comments" not in tool_modes.MCP_CLIENT_WRITE_ONLY_GITEA_TOOLS
        assert "gitea_list_issue_comments" in tool_modes.get_mcp_client_safe_tools()
        assert callable(getattr(server, "gitea_list_issue_comments", None))


@pytest.mark.asyncio
async def test_real_client_get_transport_882():
    import httpx

    from examples.mcp_client_remote.fleet.gitea_client import GiteaClient

    def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith("/repos/gpakoh/web-ssh-gateway/issues/882/timeline")
        assert dict(request.url.params) == {"page": "2", "limit": "2"}
        return httpx.Response(200, json=[_raw_comment(1), _raw_comment(2)])

    async with GiteaClient("test-only-token") as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="https://git.example.com/api/v1",
            transport=httpx.MockTransport(handler),
        )
        result = await client.list_issue_timeline("gpakoh", "web-ssh-gateway", 882, page=2, limit=2)
    assert len(result) == 2


@pytest.mark.asyncio
async def test_issue_number_above_500(monkeypatch):
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_list_issue_comments("gpakoh", "web-ssh-gateway", 882)
    assert result["error"]["code"] == "DEPENDENCY_MISSING"


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["main", "fleet"])
@pytest.mark.parametrize("scenario", ["forbidden", "oversized", "bad_id", "bad_body", "unknown_issue", "two_pages", "service_page", "duplicate", "descending", "null_page"])
async def test_comment_http_boundary(monkeypatch, surface, scenario):
    import httpx

    from examples.mcp_client_remote.fleet import gitea_server
    from examples.mcp_client_remote.fleet.gitea_client import GiteaClient

    seen = []

    def handler(request):
        assert request.method == "GET"
        seen.append(request.url.path)
        if request.url.path.endswith("/issues/882"):
            issue = {"number": 882, "state": "open"}
            if scenario != "unknown_issue":
                issue["pull_request"] = None
            return httpx.Response(200, json=issue)
        assert request.url.path.endswith("/issues/882/timeline")
        if scenario == "forbidden":
            return httpx.Response(403, json={"message": "forbidden"})
        page = int(request.url.params["page"])
        assert request.url.params["limit"] == "2"
        rows = [_raw_comment(page * 2 - 1), _raw_comment(page * 2)]
        if scenario == "null_page":
            return httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"})
        if scenario == "service_page":
            rows[0]["type"] = "label"
            rows[1]["type"] = "close"
        if scenario == "duplicate":
            rows[1]["id"] = rows[0]["id"]
        if scenario == "descending":
            rows.reverse()
        if scenario == "oversized":
            rows.append(_raw_comment(9))
        if scenario == "bad_id":
            rows[0]["id"] = True
        if scenario == "bad_body":
            rows[0]["body"] = {"unexpected": "object"}
        return httpx.Response(200, json=rows)

    monkeypatch.setenv("GITEA_TOKEN", "test-only-token")

    class Client(GiteaClient):
        def __init__(self, token):
            self._client = httpx.AsyncClient(
                base_url="https://git.example.com/api/v1",
                transport=httpx.MockTransport(handler),
            )

    if surface == "main":
        monkeypatch.setattr(remote, "_server_gitea_client", lambda: Client)
        reader = remote.gitea_list_issue_comments
    else:
        monkeypatch.setattr(gitea_server, "_get_client", lambda: Client("test-only-token"))
        reader = gitea_server.gitea_list_issue_comments
    first = await reader("gpakoh", "web-ssh-gateway", 882, page=1, limit=2)
    if scenario == "service_page":
        assert first["ok"] is True
        assert first["result"]["items"] == []
        assert first["result"]["truncated"] is True
        assert first["result"]["next_page"] == 2
        assert first["result"]["scanned_events"] == 2
        return
    if scenario != "two_pages":
        assert first["ok"] is False
        assert first["result"] is None
        if scenario == "unknown_issue":
            assert len(seen) == 1
        if scenario == "forbidden":
            assert first["error"]["code"] == "AUTH_ERROR"
        elif scenario == "unknown_issue":
            assert first["error"]["code"] == "POLICY_DENIED"
        else:
            assert first["error"]["code"] == "REMOTE_SCHEMA_INVALID"
        return
    second = await reader("gpakoh", "web-ssh-gateway", 882, page=2, limit=2)
    assert first["ok"] and second["ok"]
    assert [row["id"] for row in first["result"]["items"]] == [1001, 1002]
    assert [row["id"] for row in second["result"]["items"]] == [1003, 1004]
    assert first["result"]["truncated"] is True
    assert first["result"]["next_page"] == 2
    assert all(row["user"] == {"login": "alice"} for row in second["result"]["items"])
