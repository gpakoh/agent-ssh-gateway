"""One additive label write, fenced by exact observed Issue and catalog."""
from __future__ import annotations

import copy

import httpx
import pytest

from examples.mcp_client_remote.fleet.gitea_client import GiteaClient
from examples.mcp_server.mcp_infra.adapters import remote
from tests.test_gitea_issue_state_write import UPDATED, configure

LABEL = {"id": 7, "name": "P0", "color": "ff0000", "description": "Critical"}
OTHER = {"id": 3, "name": "bug", "color": "123456"}
REASON = "Assign reviewed existing label without replacing unrelated labels."


class Client:
    def __init__(self):
        self.order = []
        self.labels = [OTHER.copy()]
        self.catalog = [LABEL.copy()]
        self.reads = 0
        self.writes = 0
        self.drift = False
        self.lost = False
        self.apply = True
        self.admin = True
        self.pr = None
        self.updated = UPDATED
        self.after_extra = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get_repo(self, owner, repo):
        return {"full_name": f"{owner}/{repo}", "archived": False,
                "permissions": {"admin": self.admin}}

    async def get_user(self):
        return {"login": "release-owner"}

    async def get_issue(self, owner, repo, number):
        self.order.append("read")
        self.reads += 1
        if self.drift and self.reads == 2:
            self.labels = []
        return {"number": number, "state": "open", "updated_at": self.updated,
                "pull_request": self.pr, "labels": copy.deepcopy(self.labels)}

    async def list_repo_labels(self, owner, repo, *, page, limit):
        return copy.deepcopy(self.catalog) if page == 1 else []

    async def add_issue_label(self, owner, repo, number, label_id):
        self.order.append("post")
        self.writes += 1
        assert label_id == 7
        if self.apply:
            self.labels.append({k: LABEL[k] for k in ("id", "name", "color")})
        if self.after_extra:
            self.labels.append({"id": 99, "name": "external", "color": "112233"})
        if self.lost:
            raise OSError("private network error")


async def call(**overrides):
    args = dict(owner="owner", repo="repo", issue_number=7, label_id=7,
                expected_label_name="P0", expected_label_color="ff0000",
                expected_label_ids=[3], expected_updated_at=UPDATED, reason=REASON)
    args.update(overrides)
    return await remote.gitea_add_issue_label(**args)


@pytest.mark.asyncio
async def test_exact_additive_write_preserves_unrelated_label(monkeypatch):
    client = Client()
    client.catalog.append({**LABEL, "id": 8, "name": "P1", "color": "abcdef"})
    audit = configure(monkeypatch, client)
    result = await call()
    assert result["ok"] is True
    assert result["result"]["verified"] is True
    assert {label["id"] for label in result["result"]["labels"]} == {3, 7}
    assert client.writes == 1
    assert client.order == ["read", "read", "audit:intent", "post", "read", "audit:success"]
    assert audit.intents[0].metadata["expected_label_ids"] == [3]
    assert audit.intents[0].metadata["label_id"] == 7


@pytest.mark.asyncio
async def test_already_present_is_read_only(monkeypatch):
    client = Client()
    client.labels.append({k: LABEL[k] for k in ("id", "name", "color")})
    audit = configure(monkeypatch, client)
    result = await call(expected_label_ids=[3, 7])
    assert result["ok"] is True
    assert result["result"]["already_present"] is True
    assert client.writes == 0
    assert not audit.intents


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "stale", "drift", "pr", "unknown", "bad_labels", "missing_catalog",
    "wrong_color", "duplicate_name", "legacy_catalog_conflict", "duplicate_id",
    "full_catalog", "priority_conflict",
    "legacy_priority_conflict",
    "no_admin", "audit_failed",
])
async def test_preflight_refuses_without_post(monkeypatch, kind):
    client = Client()
    kwargs = {}
    if kind == "stale":
        client.updated = "2026-11-05T10:01:00+03:00"
    elif kind == "drift":
        client.drift = True
    elif kind == "pr":
        client.pr = {}
    elif kind == "unknown":
        client.pr = True
    elif kind == "bad_labels":
        client.labels = None
    elif kind == "missing_catalog":
        client.catalog = []
    elif kind == "wrong_color":
        client.catalog = [{**LABEL, "color": "123456"}]
    elif kind == "duplicate_name":
        client.catalog.append({**LABEL, "id": 8})
    elif kind == "legacy_catalog_conflict":
        client.catalog.append({**LABEL, "id": 8, "name": "priority/p0"})
    elif kind == "duplicate_id":
        client.catalog.append({**LABEL, "name": "other"})
    elif kind == "full_catalog":
        async def full_page(owner, repo, *, page, limit):
            return [
                LABEL.copy() if page == 1 and index == 0 else
                {"id": 100 + (page - 1) * 50 + index, "name": f"label-{page}-{index}", "color": "aabbcc"}
                for index in range(limit)
            ]
        client.list_repo_labels = full_page
    elif kind in {"priority_conflict", "legacy_priority_conflict"}:
        name = "P1" if kind == "priority_conflict" else "priority/P1"
        client.labels.append({"id": 8, "name": name, "color": "abcdef"})
        kwargs["expected_label_ids"] = [3, 8]
    elif kind == "no_admin":
        client.admin = False
    audit = configure(monkeypatch, client, failed=kind == "audit_failed")
    result = await call(**kwargs)
    assert result["ok"] is False
    assert client.writes == 0
    if kind != "audit_failed":
        assert not audit.intents


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lost", "not_applied", "external_extra"])
async def test_unknown_outcome_never_retries(monkeypatch, kind):
    client = Client()
    client.lost = kind == "lost"
    client.apply = kind != "not_applied"
    client.after_extra = kind == "external_extra"
    audit = configure(monkeypatch, client)
    result = await call()
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert client.writes == 1
    assert len(audit.intents) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"owner": "../bad"}, {"issue_number": True}, {"label_id": 0},
    {"expected_label_ids": [3, 3]}, {"expected_label_ids": [True]},
    {"expected_label_ids": list(range(1, 102))}, {"expected_label_name": "\n"},
    {"expected_label_color": "red"}, {"expected_label_color": "abcdef"},
    {"expected_label_name": "p0"}, {"expected_label_name": "priority/P0"},
    {"expected_updated_at": "bad"},
    {"reason": "x"},
])
async def test_invalid_input_fails_before_remote(monkeypatch, kwargs):
    client = Client()
    audit = configure(monkeypatch, client)
    result = await call(**kwargs)
    assert result["error"]["code"] == "INVALID_INPUT"
    assert client.reads == client.writes == 0
    assert not audit.intents


@pytest.mark.asyncio
async def test_client_only_posts_one_label_to_fixed_endpoint():
    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/api/v1/repos/owner/repo/issues/7/labels"
        assert request.content == b'{"labels":[7]}'
        return httpx.Response(200, json=[LABEL])

    async with GiteaClient("test-token") as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="https://git.example/api/v1",
            transport=httpx.MockTransport(handler),
        )
        await client.add_issue_label("owner", "repo", 7, 7)
        with pytest.raises(ValueError):
            await client.add_issue_label("owner", "repo", 7, True)


def test_write_only_admin_scope():
    from examples.mcp_server import server, tool_modes, tool_scopes

    name = "gitea_add_issue_label"
    assert tool_scopes.TOOL_SCOPES[name] == ["mcp:repo", "mcp:admin"]
    assert name in tool_modes.get_mcp_client_write_tools()
    assert name not in tool_modes.get_mcp_client_safe_tools()
    assert callable(server.gitea_add_issue_label)
