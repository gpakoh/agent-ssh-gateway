"""Opt-in mail principal: SDK identity plus live durable credential state."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from app.agent_mail import MailDenied
from examples.mcp_server import mail_identity
from examples.mcp_server.oauth_provider import GatewayOAuthProvider, hash_token
from examples.mcp_server.token_store import StoredTokenEntry, TokenStore

READ = "mcp:mail:read"
SEND = "mcp:mail:send"
TOKEN_A = "synthetic-mail-test-a"
TOKEN_B = "synthetic-mail-test-b"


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
    "durable_mixed_scope", "sdk_mixed_scope", "malformed_scope",
])
async def test_identity_fails_closed(monkeypatch, store, kind):
    entry = _entry()
    access = _access()
    if kind == "no_context":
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
