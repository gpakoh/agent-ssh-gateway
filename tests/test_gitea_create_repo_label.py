"""Guarded creation of one repo label; no duplicate-name retries."""
from __future__ import annotations

import asyncio
import copy

import httpx
import pytest

from examples.mcp_client_remote.fleet.gitea_client import GiteaClient
from examples.mcp_server.mcp_infra.adapters import remote
from tests.test_gitea_issue_state_write import configure

LABEL = {"id": 7, "name": "P0", "color": "ff0000", "description": "Critical"}
REASON = "Create reviewed priority definition for existing task tracker."


class Client:
    def __init__(self):
        self.order = []
        self.catalog = []
        self.reads = 0
        self.writes = 0
        self.admin = True
        self.archived = False
        self.lost = False
        self.apply = True
        self.drift = False
        self.extra = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get_repo(self, owner, repo):
        return {"full_name": f"{owner}/{repo}", "archived": self.archived,
                "permissions": {"admin": self.admin}}

    async def get_user(self):
        return {"login": "release-owner"}

    async def list_repo_labels(self, owner, repo, *, page, limit):
        self.order.append("read")
        self.reads += 1
        if self.drift and self.reads == 2:
            self.catalog.append({**LABEL, "color": "abcdef"})
        return copy.deepcopy(self.catalog) if page == 1 else []

    async def create_repo_label(self, owner, repo, name, color, description):
        self.order.append("post")
        self.writes += 1
        assert (name, color, description) == ("P0", "ff0000", "Critical")
        if self.apply:
            self.catalog.append(LABEL.copy())
        if self.extra:
            self.catalog.append({**LABEL, "id": 8})
        if self.lost:
            raise OSError("private network error")
        return LABEL.copy()


@pytest.fixture(autouse=True)
def private_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))


async def call(**overrides):
    args = dict(owner="owner", repo="repo", name="P0", color="ff0000",
                description="Critical", reason=REASON)
    args.update(overrides)
    return await remote.gitea_create_repo_label(**args)


@pytest.mark.asyncio
async def test_creation_then_read_only_exact_replay(monkeypatch):
    client = Client()
    other = {**LABEL, "id": 8, "name": "P1", "color": "abcdef"}
    client.catalog = [other.copy()]
    audit = configure(monkeypatch, client)
    result = await call()
    assert result["ok"] is True
    assert result["result"]["label"] == LABEL
    assert result["result"]["already_present"] is False
    assert result["result"]["verified"] is True
    assert client.order == ["read", "read", "audit:intent", "post", "read", "audit:success"]
    assert client.writes == 1
    assert other in client.catalog
    assert len(audit.intents) == 1
    again = await call()
    assert again["ok"] is True
    assert again["result"]["already_present"] is True
    assert client.writes == 1


@pytest.mark.asyncio
async def test_existing_exact_definition_needs_no_post(monkeypatch):
    client = Client()
    client.catalog = [LABEL.copy()]
    audit = configure(monkeypatch, client)
    result = await call()
    assert result["ok"] is True
    assert result["result"]["already_present"] is True
    assert client.writes == 0
    assert not audit.intents


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "color", "description", "case", "legacy", "canonical_and_legacy",
    "duplicate_name", "duplicate_id",
    "malformed", "full", "drift", "no_admin", "archived", "audit_failed",
])
async def test_preflight_refuses_without_post(monkeypatch, kind):
    client = Client()
    if kind == "color":
        client.catalog = [{**LABEL, "color": "123456"}]
    elif kind == "description":
        client.catalog = [{**LABEL, "description": "other"}]
    elif kind == "case":
        client.catalog = [{**LABEL, "name": "p0"}]
    elif kind == "legacy":
        client.catalog = [{**LABEL, "name": "priority/P0"}]
    elif kind == "canonical_and_legacy":
        client.catalog = [LABEL.copy(), {**LABEL, "id": 8, "name": "priority/p0"}]
    elif kind == "duplicate_name":
        client.catalog = [LABEL.copy(), {**LABEL, "id": 8}]
    elif kind == "duplicate_id":
        client.catalog = [LABEL.copy(), {**LABEL, "name": "other"}]
    elif kind == "malformed":
        client.catalog = [{"id": True}]
    elif kind == "full":
        async def full_page(owner, repo, *, page, limit):
            return [{"id": page * 50 + i, "name": f"other-{page}-{i}", "color": "abcdef"}
                    for i in range(limit)]
        client.list_repo_labels = full_page
    elif kind == "drift":
        client.drift = True
    elif kind == "no_admin":
        client.admin = False
    elif kind == "archived":
        client.archived = True
    audit = configure(monkeypatch, client, failed=kind == "audit_failed")
    result = await call()
    assert result["ok"] is False
    assert client.writes == 0
    if kind != "audit_failed":
        assert not audit.intents


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lost_absent", "lost_applied", "not_applied", "duplicate"])
async def test_ambiguous_post_never_replayed(monkeypatch, kind):
    client = Client()
    client.lost = kind.startswith("lost")
    client.apply = kind in {"lost_applied", "duplicate"}
    client.extra = kind == "duplicate"
    configure(monkeypatch, client)
    result = await call()
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert client.writes == 1
    client.lost = False
    again = await call()
    assert again["ok"] is (kind == "lost_applied")
    assert client.writes == 1
    # Another caller or changed description cannot create the same name.
    configure(monkeypatch, client, fingerprint="cd" * 32)
    assert (await call(description="changed"))["ok"] is False
    assert client.writes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"owner": "../bad"}, {"name": ""}, {"name": " P0"}, {"name": "P0\n"},
    {"name": "priority/P0"}, {"name": "Priority/p1"}, {"name": "p2"},
    {"color": "red"}, {"color": "abcdef"}, {"description": "x" * 2049},
    {"description": "bad\x00"}, {"reason": "x"},
])
async def test_invalid_input_fails_before_remote(monkeypatch, kwargs):
    client = Client()
    configure(monkeypatch, client)
    result = await call(**kwargs)
    assert result["error"]["code"] == "INVALID_INPUT"
    assert client.reads == client.writes == 0


@pytest.mark.asyncio
async def test_cancellation_after_dispatch_fences_future_creation(monkeypatch):
    client = Client()
    configure(monkeypatch, client)

    async def cancel(*args):
        client.writes += 1
        raise asyncio.CancelledError

    client.create_repo_label = cancel
    with pytest.raises(asyncio.CancelledError):
        await call()
    assert (await call())["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert client.writes == 1


@pytest.mark.asyncio
async def test_deleted_definition_is_not_recreated(monkeypatch):
    client = Client()
    configure(monkeypatch, client)
    assert (await call())["ok"] is True
    client.catalog = []
    assert (await call())["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert client.writes == 1


@pytest.mark.asyncio
async def test_journal_failure_refuses_post(monkeypatch):
    client = Client()
    configure(monkeypatch, client)

    def fail(*args):
        raise OSError("private journal failure")

    monkeypatch.setattr(remote, "save_receipt", fail)
    result = await call()
    assert result["error"]["code"] == "RECEIPT_UNAVAILABLE"
    assert client.writes == 0


@pytest.mark.asyncio
async def test_concurrent_same_name_refuses_second_post(monkeypatch):
    client = Client()
    configure(monkeypatch, client)
    entered, release = asyncio.Event(), asyncio.Event()
    original = client.create_repo_label

    async def blocked(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    client.create_repo_label = blocked
    task = asyncio.create_task(call())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await call())["ok"] is False
    finally:
        release.set()
        assert (await task)["ok"] is True
    assert client.writes == 1


@pytest.mark.asyncio
async def test_transport_fixed_post_only():
    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/api/v1/repos/owner/repo/labels"
        assert request.content == b'{"name":"P0","color":"ff0000","description":"Critical"}'
        return httpx.Response(201, json=LABEL)

    async with GiteaClient("test-token") as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="https://git.example/api/v1",
            transport=httpx.MockTransport(handler),
        )
        assert await client.create_repo_label("owner", "repo", "P0", "ff0000", "Critical") == LABEL


def test_write_only_admin_scope():
    from examples.mcp_server import server, tool_modes, tool_scopes

    name = "gitea_create_repo_label"
    assert tool_scopes.TOOL_SCOPES[name] == ["mcp:repo", "mcp:admin"]
    assert name in tool_modes.get_mcp_client_write_tools()
    assert name not in tool_modes.get_mcp_client_safe_tools()
    assert callable(server.gitea_create_repo_label)
