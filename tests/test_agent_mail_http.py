"""Real SDK Streamable HTTP admission with synthetic durable credentials."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agent_mail import MailStore, MailSummary
from examples.mcp_server import mail_runtime
from examples.mcp_server.mail_http import build_mail_http_app
from examples.mcp_server.mail_tools import MAIL_TOOLS
from examples.mcp_server.oauth_provider import GatewayOAuthProvider, hash_token
from examples.mcp_server.token_store import StoredTokenEntry, TokenStore

READ = "mcp:mail:read"
SEND = "mcp:mail:send"


def entry(token, profile, scopes):
    return StoredTokenEntry(
        id=token, token_hash=hash_token(token), name="synthetic", profile=profile,
        scopes=scopes, created_at=datetime.now(UTC).isoformat(),
    )


async def rpc(client, token, method, params=None, *, path="/mcp", headers=None):
    request_headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    if token is not None:
        request_headers["Authorization"] = "Bearer " + token
    request_headers.update(headers or {})
    return await client.post(path, headers=request_headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
    })


@pytest.fixture
def configured_provider(tmp_path):
    store = TokenStore(str(tmp_path / "tokens.json"))
    store.prepare_durable_storage()
    provider = GatewayOAuthProvider()
    provider.set_token_store(store)
    return provider


WRITER_DSN = "postgresql://writer:synthetic@db.example.test/gateway"
READER_DSN = "postgresql://reader:synthetic@db.example.test/gateway"


@pytest.mark.parametrize("env", [{}, {"MCP_AGENT_MAIL_ENABLED": "false"}])
def test_mail_runtime_disabled_does_not_require_credentials(env):
    assert mail_runtime.configured_mail_runtime(
        env, auth_mode="token", public_url="", query_dsn=None, provider=None,
    ) is None


@pytest.mark.parametrize("defect", [
    "invalid_flag", "token_mode", "missing_reader", "empty_reader", "missing_writer",
    "same_login", "no_provider", "no_store", "http_origin", "userinfo", "url_path",
    "url_query", "url_fragment", "wildcard_host",
])
def test_mail_runtime_config_refuses_invalid_activation(configured_provider, defect):
    env = {"MCP_AGENT_MAIL_ENABLED": "true", "MCP_AGENT_MAIL_DSN": WRITER_DSN}
    options = dict(
        auth_mode="oauth", public_url="https://mail.example.test",
        query_dsn=READER_DSN, provider=configured_provider,
    )
    if defect == "invalid_flag":
        env["MCP_AGENT_MAIL_ENABLED"] = "treu"
    elif defect == "token_mode":
        options["auth_mode"] = "token"
    elif defect in ("missing_reader", "empty_reader"):
        options["query_dsn"] = None if defect == "missing_reader" else ""
    elif defect == "missing_writer":
        del env["MCP_AGENT_MAIL_DSN"]
    elif defect == "same_login":
        options["query_dsn"] = WRITER_DSN
    elif defect == "no_provider":
        options["provider"] = None
    elif defect == "no_store":
        options["provider"] = GatewayOAuthProvider()
    else:
        options["public_url"] = {
            "http_origin": "http://mail.example.test",
            "userinfo": "https://synthetic@mail.example.test",
            "url_path": "https://mail.example.test/unexpected",
            "url_query": "https://mail.example.test?x=1",
            "url_fragment": "https://mail.example.test#x",
            "wildcard_host": "https://*.example.test",
        }[defect]
    with pytest.raises(mail_runtime.MailRuntimeUnavailable) as exc:
        mail_runtime.configured_mail_runtime(env, **options)
    assert "synthetic" not in str(exc.value)


@pytest.mark.asyncio
async def test_configured_runtime_uses_actual_query_identity_and_explicit_origin(
    configured_provider, monkeypatch,
):
    events = []
    child = object()

    @asynccontextmanager
    async def runtime(writer, reader, provider, store, **options):
        assert writer == WRITER_DSN
        assert reader == READER_DSN
        assert provider is configured_provider
        assert store is configured_provider._token_store
        assert options == {
            "issuer_url": "https://mail.example.test:8443",
            "resource_url": "https://mail.example.test:8443/agent-mail/mcp",
            "allowed_hosts": ("mail.example.test:8443",),
            "allowed_origins": (),
        }
        events.append("enter")
        try:
            yield child
        finally:
            events.append("exit")

    monkeypatch.setattr(mail_runtime, "mail_runtime", runtime)
    factory = mail_runtime.configured_mail_runtime(
        {"MCP_AGENT_MAIL_ENABLED": "true", "MCP_AGENT_MAIL_DSN": WRITER_DSN,
         "MCP_POSTGRES_QUERY_DSN": "ignored-alias"},
        auth_mode="oauth", public_url="https://mail.example.test:8443/",
        query_dsn=READER_DSN, provider=configured_provider,
    )
    assert factory is not None
    assert events == []
    async with factory() as actual:
        assert actual is child
        assert events == ["enter"]
    assert events == ["enter", "exit"]


@pytest.mark.asyncio
async def test_mail_http_admission_and_revocation(tmp_path):
    token_store = TokenStore(str(tmp_path / "tokens.json"))
    token_store.prepare_durable_storage()
    for record in (
        entry("mcp-mail-v1_synthetic-mail", "mail-agent", [READ, SEND]),
        entry("synthetic-general", "full", ["mcp:admin"]),
        entry("mcp-mail-v1_synthetic-mixed", "mail-agent", [READ, "mcp:admin"]),
        entry("mcp-mail-v1_synthetic-empty", "mail-agent", []),
    ):
        token_store.add(record)
    provider = GatewayOAuthProvider()
    provider.set_token_store(token_store)
    assert provider.load_tokens() == 4
    db = AsyncMock(spec=MailStore)
    db.unread_summary.return_value = MailSummary(
        project="project-a", unread=2, senders=("project-b",), senders_truncated=False,
    )
    app = await build_mail_http_app(
        db, provider, token_store, issuer_url="https://mail.example.test",
        resource_url="https://mail.example.test/mcp", allowed_hosts=("mail.example.test",),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://mail.example.test",
        ) as client:
            for token in (None, "unknown", "synthetic-general", "mcp-mail-v1_synthetic-mixed", "mcp-mail-v1_synthetic-empty"):
                response = await rpc(client, token, "tools/list")
                assert response.status_code == 401
            response = await rpc(client, None, "tools/list", path="/mcp?mcp_token=mcp-mail-v1_synthetic-mail")
            assert response.status_code == 401
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "mail-test", "version": "1"},
            })
            assert response.status_code == 200
            assert "mcp-session-id" not in response.headers
            assert response.json()["result"]["serverInfo"]["name"] == "py-agent-mail"
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/list")
            assert {item["name"] for item in response.json()["result"]["tools"]} == MAIL_TOOLS
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/call", {
                "name": "mail_summary", "arguments": {"request": {"project": "project-a"}},
            })
            assert response.json()["result"]["structuredContent"]["result"]["unread"] == 2
            assert db.unread_summary.await_count == 1
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/call", {
                "name": "execute_target_argv", "arguments": {},
            })
            assert response.json()["result"]["isError"]
            for headers in ({"Host": "foreign.example.test"}, {"Origin": "https://foreign.example.test"}):
                response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/list", headers=headers)
                assert response.status_code in (403, 421)
            assert token_store.revoke("mcp-mail-v1_synthetic-mail") is not None
            assert await provider.load_access_token("mcp-mail-v1_synthetic-mail") is not None
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/list")
            assert response.status_code == 401
            response = await rpc(client, "mcp-mail-v1_synthetic-mail", "tools/call", {
                "name": "mail_summary", "arguments": {"request": {"project": "project-a"}},
            })
            assert response.status_code == 401
            assert db.unread_summary.await_count == 1
