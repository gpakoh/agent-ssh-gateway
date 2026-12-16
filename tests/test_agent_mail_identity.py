"""Opt-in mail principal: SDK identity plus live durable credential state."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP

from app.agent_mail import MailDenied, MailStore, MailSummary
from examples.mcp_server import mail_identity
from examples.mcp_server.mail_tools import MAIL_TOOLS, register_mail_tools
from examples.mcp_server.oauth_provider import GatewayOAuthProvider, hash_token
from examples.mcp_server.token_store import StoredTokenEntry, TokenStore

READ = "mcp:mail:read"
SEND = "mcp:mail:send"
TOKEN_A = "mcp-mail-v1_synthetic-test-a"
TOKEN_B = "mcp-mail-v1_synthetic-test-b"


def _entry(raw=TOKEN_A, **overrides):
    fields = dict(
        id="synthetic-id-" + raw,
        token_hash=hash_token(raw),
        name="synthetic",
        profile="mail-agent",
        scopes=[READ, SEND],
        created_at=datetime.now(UTC).isoformat(),
    )
    fields.update(overrides)
    return StoredTokenEntry(**fields)


def _access(raw=TOKEN_A, **overrides):
    fields = dict(token=raw, client_id="mcp_static", scopes=[READ, SEND])
    fields.update(overrides)
    return AccessToken(**fields)


def _authenticated(monkeypatch, access):
    monkeypatch.setattr(mail_identity, "get_access_token", lambda: access)


@pytest.fixture
def store(tmp_path):
    result = TokenStore(str(tmp_path / "tokens.json"))
    result.prepare_durable_storage()
    return result


@pytest.mark.parametrize("value", ["", TOKEN_A, "sha256:" + "g" * 64, "sha256:" + "a" * 63])
def test_operator_hash_derivation_rejects_noncanonical_values(value):
    with pytest.raises(MailDenied, match="^Mail access denied$"):
        mail_identity.mail_principal_from_token_hash(value)


@pytest.mark.asyncio
async def test_exact_identity_stable_across_context_and_store_reopen(monkeypatch, store):
    store.add(_entry())
    _authenticated(monkeypatch, _access())
    actor = await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    _authenticated(monkeypatch, _access())
    again = await mail_identity.mail_actor_for_request(
        "project-a", scope=SEND, token_store=TokenStore(store._path)
    )
    assert actor == again
    assert actor.principal == mail_identity.mail_principal_from_token_hash(hash_token(TOKEN_A))
    assert actor.principal.startswith("mail-v1:")
    assert len(actor.principal) == 72
    assert TOKEN_A not in actor.model_dump_json()
    assert hash_token(TOKEN_A) not in actor.model_dump_json()
    # The project is still a requested grant target, not authenticated by
    # this seam: MailStore must verify the (principal, project) grant.
    other = await mail_identity.mail_actor_for_request("project-b", scope=READ, token_store=store)
    assert other.principal == actor.principal and other.project != actor.project


@pytest.mark.asyncio
async def test_shared_static_alias_does_not_alias_principals(monkeypatch, store):
    store.add(_entry(TOKEN_A))
    store.add(_entry(TOKEN_B))
    _authenticated(monkeypatch, _access(TOKEN_A))
    a = await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    _authenticated(monkeypatch, _access(TOKEN_B))
    b = await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    assert a.principal != b.principal


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "no_context", "wrong_client", "sdk_scope_missing", "durable_scope_missing",
    "wrong_profile", "wrong_durable_client", "refresh", "revoked",
    "expired", "invalid_expiry", "sdk_expired", "missing_record", "duplicate",
    "durable_mixed_scope", "sdk_mixed_scope", "malformed_scope", "legacy_token",
])
async def test_identity_fails_closed(monkeypatch, store, kind):
    entry = _entry()
    access = _access()
    if kind == "legacy_token":
        entry = _entry("synthetic-legacy")
        access = _access("synthetic-legacy")
    elif kind == "no_context":
        access = None
    elif kind == "wrong_client":
        access = _access(client_id="same-oauth-client")
    elif kind == "sdk_scope_missing":
        access = _access(scopes=[READ])
    elif kind == "durable_scope_missing":
        entry = replace(entry, scopes=[READ])
    elif kind == "durable_mixed_scope":
        entry = replace(entry, scopes=[READ, SEND, "mcp:admin"])
    elif kind == "sdk_mixed_scope":
        access = _access(scopes=[READ, SEND, "mcp:admin"])
    elif kind == "malformed_scope":
        entry = replace(entry, scopes=SEND)
    elif kind == "wrong_profile":
        entry = replace(entry, profile="full")
    elif kind == "wrong_durable_client":
        entry = replace(entry, client_id="different-client")
    elif kind == "refresh":
        entry = replace(entry, type="refresh")
    elif kind == "revoked":
        entry = replace(entry, revoked_at=datetime.now(UTC).isoformat())
    elif kind == "expired":
        entry = replace(entry, expires_at=(datetime.now(UTC) - timedelta(days=1)).isoformat())
    elif kind == "invalid_expiry":
        entry = replace(entry, expires_at="invalid")
    elif kind == "sdk_expired":
        access = _access(expires_at=1)
    if kind != "missing_record":
        store.add(entry)
    if kind == "duplicate":
        monkeypatch.setattr(store, "load", lambda: [entry, replace(entry, id="duplicate")])
    _authenticated(monkeypatch, access)
    with pytest.raises(MailDenied, match="^Mail access denied$"):
        await mail_identity.mail_actor_for_request("project-a", scope=SEND, token_store=store)


@pytest.mark.asyncio
@pytest.mark.parametrize("sdk_scopes,durable_scopes", [
    ([SEND], [READ, SEND]),
    ([READ, SEND], [SEND]),
    ([SEND], [SEND]),
])
async def test_mail_reply_requires_both_scopes_in_one_observation(
    store, monkeypatch, sdk_scopes, durable_scopes,
):
    store.add(_entry(scopes=durable_scopes))
    _authenticated(monkeypatch, _access(scopes=sdk_scopes))
    db = AsyncMock(spec=MailStore)
    mcp = FastMCP("mail-test")
    await register_mail_tools(mcp, db, store)
    result = await mcp.call_tool("mail_reply", {"request": {
        "project": "project-a",
        "message": {
            "recipient": "project-b", "request_key": "reply",
            "subject": "Re", "body": "Hello", "reply_to": "a" * 32,
        },
    }})
    assert result.isError
    assert result.structuredContent["error"]["code"] == "POLICY_DENIED"
    db.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_mail_toolset_requires_empty_registry_and_fresh_identity(store, monkeypatch):
    store.add(_entry())
    db = AsyncMock(spec=MailStore)
    db.unread_summary.return_value = MailSummary(
        project="project-a", unread=2, senders=("project-b",), senders_truncated=False,
    )
    mcp = FastMCP("mail-test")
    await register_mail_tools(mcp, db, store)
    assert {tool.name for tool in await mcp.list_tools()} == MAIL_TOOLS
    with pytest.raises(ValueError, match="must be empty"):
        await register_mail_tools(mcp, db, store)
    _authenticated(monkeypatch, None)
    denied = await mcp.call_tool("mail_summary", {"request": {"project": "project-a"}})
    assert denied.isError
    db.unread_summary.assert_not_awaited()
    _authenticated(monkeypatch, _access())
    result = await mcp.call_tool("mail_summary", {"request": {"project": "project-a"}})
    assert not result.isError and result.structuredContent["result"]["unread"] == 2
    assert db.unread_summary.await_count == 1
    db.unread_summary.side_effect = RuntimeError("private connection " + TOKEN_A)
    result = await mcp.call_tool("mail_summary", {"request": {"project": "project-a"}})
    assert result.isError and result.structuredContent["error"]["code"] == "SOURCE_UNAVAILABLE"
    assert TOKEN_A not in str(result.structuredContent)
    db.send.side_effect = RuntimeError("private commit failure " + TOKEN_A)
    result = await mcp.call_tool("mail_send", {"request": {
        "project": "project-a", "message": {
            "recipient": "project-b", "request_key": "send",
            "subject": "Subject", "body": "Hello",
        },
    }})
    assert result.isError
    assert result.structuredContent["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert TOKEN_A not in str(result.structuredContent)


@pytest.mark.asyncio
async def test_real_provider_and_sdk_context_with_durable_revocation(store):
    entry = _entry()
    store.add(entry)
    provider = GatewayOAuthProvider()
    provider.set_token_store(store)
    assert provider.load_tokens() == 1
    access = await provider.load_access_token(TOKEN_A)
    assert access is not None
    with pytest.raises(MailDenied):
        await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    reset = auth_context_var.set(AuthenticatedUser(auth_info=access))
    try:
        actor = await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
        assert actor.project == "project-a"
        assert store.revoke(entry.id) is not None
        # The provider still recognizes its cached credential. The mail
        # boundary independently rejects the durable revocation.
        assert await provider.load_access_token(TOKEN_A) is not None
        with pytest.raises(MailDenied):
            await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    finally:
        auth_context_var.reset(reset)


@pytest.mark.asyncio
async def test_cached_sdk_token_denied_after_durable_revocation(monkeypatch, store):
    entry = _entry()
    store.add(entry)
    _authenticated(monkeypatch, _access())
    await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
    assert store.revoke(entry.id) is not None
    with pytest.raises(MailDenied):
        await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)


@pytest.mark.asyncio
async def test_store_error_and_bad_project_do_not_leak_details(monkeypatch, store):
    store.add(_entry())
    _authenticated(monkeypatch, _access())
    with pytest.raises(MailDenied, match="^Mail access denied$"):
        await mail_identity.mail_actor_for_request("../foreign", scope=READ, token_store=store)

    def fail():
        raise OSError("private store path " + TOKEN_A)

    monkeypatch.setattr(store, "load", fail)
    with pytest.raises(MailDenied, match="^Mail access denied$"):
        await mail_identity.mail_actor_for_request("project-a", scope=READ, token_store=store)
