"""Bounded read-only label definitions for #1134."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from examples.mcp_client_remote.fleet.gitea_client import GiteaClient
from examples.mcp_server.mcp_infra.adapters import remote


def _label(identifier=1):
    return {"id": identifier, "name": "P0", "color": "ff0000",
            "description": "Critical", "url": "https://internal.invalid/secret"}


@pytest.mark.asyncio
async def test_exact_repository_label_page_transport():
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/repos/gpakoh/demo/labels"
        assert dict(request.url.params) == {"page": "2", "limit": "2"}
        return httpx.Response(200, json=[_label(1), _label(2)])

    async with GiteaClient("test-token") as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="https://git.example.com/api/v1",
            transport=httpx.MockTransport(handler),
        )
        assert await client.list_repo_labels("gpakoh", "demo", page=2, limit=2) == [_label(1), _label(2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"owner": "../bad"}, {"repo": "demo/labels"}, {"page": 0}, {"page": True},
    {"page": 501}, {"limit": 0}, {"limit": 51}, {"limit": True},
])
async def test_catalog_input_refused_before_client(kwargs):
    args = {"owner": "gpakoh", "repo": "demo", "page": 1, "limit": 30}
    args.update(kwargs)
    with patch.object(remote, "_server_gitea_client", side_effect=AssertionError):
        result = await remote.gitea_list_repo_labels(**args)
    assert result["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,valid", [
    ([], True), ([_label()], True), ([_label(1), _label(2)], True),
    (None, False), ({"items": []}, False), ([_label(1), _label(1)], False),
    ([_label(1), _label(2), _label(3)], False),
    ([{**_label(), "id": True}], False),
    ([{**_label(), "color": "red"}], False),
    ([{**_label(), "name": "bad\nname"}], False),
    ([{**_label(), "description": "x" * 2049}], False),
])
async def test_catalog_validates_entire_page(monkeypatch, raw, valid):
    monkeypatch.setenv("GITEA_TOKEN", "test-token")
    client = AsyncMock()
    client.list_repo_labels.return_value = raw
    with patch.object(remote, "_server_gitea_client") as factory:
        factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
        result = await remote.gitea_list_repo_labels("gpakoh", "demo", page=2, limit=2)
    assert result["ok"] is valid
    if not valid:
        assert result["error"]["code"] == "REMOTE_SCHEMA_INVALID"
        return
    data = result["result"]
    assert data["count"] == len(raw)
    assert data["page"] == 2
    assert data["per_page"] == 2
    assert data["more_pages_possible"] is (len(raw) == 2)
    assert data["next_page"] == (3 if len(raw) == 2 else None)
    for entry in data["items"]:
        assert set(entry) == {"id", "name", "color", "description"}
    assert "internal.invalid" not in repr(data)


@pytest.mark.asyncio
async def test_fleet_adapter_projects_same_page():
    from examples.mcp_client_remote.fleet import gitea_server

    client = AsyncMock()
    client.list_repo_labels.return_value = [_label()]
    with patch.object(gitea_server, "_get_client") as factory:
        factory.return_value.__aenter__ = AsyncMock(return_value=client)
        result = await gitea_server.gitea_list_repo_labels("gpakoh", "demo", page=2, limit=1)
    assert result["ok"] is True
    assert result["result"]["items"] == [
        {"id": 1, "name": "P0", "color": "ff0000", "description": "Critical"}
    ]
    assert result["result"]["next_page"] == 3


@pytest.mark.asyncio
async def test_full_last_allowed_page_does_not_claim_completeness(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "test-token")
    client = AsyncMock()
    client.list_repo_labels.return_value = [_label()]
    with patch.object(remote, "_server_gitea_client") as factory:
        factory.return_value.return_value.__aenter__ = AsyncMock(return_value=client)
        result = await remote.gitea_list_repo_labels("gpakoh", "demo", page=500, limit=1)
    assert result["ok"] is True
    assert result["result"]["more_pages_possible"] is True
    assert result["result"]["page_limit_reached"] is True
    assert result["result"]["next_page"] is None


@pytest.mark.parametrize("pull_request", [False, True])
@pytest.mark.parametrize("raw,expected,complete", [
    ({}, [], False),
    ({"labels": []}, [], True),
    ({"labels": None}, [], False),
    ({"labels": 7}, [], False),
    ({"labels": "bad"}, [], False),
    ({"labels": {}}, [], False),
    ({"labels": [None]}, [], False),
    ({"labels": [_label()]}, [{"id": 1, "name": "P0", "color": "ff0000"}], True),
    ({"labels": [_label(1), _label(2)]}, [
        {"id": 1, "name": "P0", "color": "ff0000"},
        {"id": 2, "name": "P0", "color": "ff0000"},
    ], True),
    ({"labels": [_label(1), _label(1)]}, [], False),
    ({"labels": [{**_label(), "id": True}]}, [], False),
    ({"labels": [{**_label(), "id": 0}]}, [], False),
    ({"labels": [{**_label(), "color": "red"}]}, [], False),
    ({"labels": [{**_label(), "name": "bad\nname"}]}, [], False),
    ({"labels": [{**_label(), "name": " "}]}, [], False),
    ({"labels": [_label(i + 1) for i in range(101)]}, [], False),
])
def test_gitea_assigned_label_identity(raw, expected, complete, pull_request):
    from examples.mcp_client_remote.fleet.shared import minimize_issue_payload

    issue = {"number": 42, "title": "P0 legacy title", **raw}
    if pull_request:
        issue["pull_request"] = {}
    result = minimize_issue_payload(issue, provider="gitea")
    assert result["labels"] == expected
    assert result["labels_complete"] is complete


def test_github_label_projection_unchanged():
    from examples.mcp_client_remote.fleet.shared import minimize_issue_payload

    result = minimize_issue_payload({"labels": [_label()]}, provider="github")
    assert result["labels"] == [{"name": "P0", "color": "ff0000"}]
    assert "labels_complete" not in result


def test_registered_read_only_catalog():
    from examples.mcp_server import server, tool_modes, tool_scopes

    assert tool_scopes.TOOL_SCOPES["gitea_list_repo_labels"] == ["mcp:repo"]
    assert "gitea_list_repo_labels" in tool_modes.get_mcp_client_safe_tools()
    assert callable(server.gitea_list_repo_labels)
