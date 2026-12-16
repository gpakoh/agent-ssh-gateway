"""Real SDK Streamable HTTP admission with synthetic durable credentials."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agent_mail import MailStore, MailSummary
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


@pytest.mark.asyncio
async def test_mail_http_admission_and_revocation(tmp_path):
    token_store = TokenStore(str(tmp_path / "tokens.json"))
    token_store.prepare_durable_storage()
    for record in (
        entry("synthetic-mail", "mail-agent", [READ, SEND]),
        entry("synthetic-general", "full", ["mcp:admin"]),
        entry("synthetic-mixed", "mail-agent", [READ, "mcp:admin"]),
        entry("synthetic-empty", "mail-agent", []),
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
            for token in (None, "unknown", "synthetic-general", "synthetic-mixed", "synthetic-empty"):
                response = await rpc(client, token, "tools/list")
                assert response.status_code == 401
            response = await rpc(client, None, "tools/list", path="/mcp?mcp_token=synthetic-mail")
            assert response.status_code == 401
            response = await rpc(client, "synthetic-mail", "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "mail-test", "version": "1"},
            })
            assert response.status_code == 200
            assert "mcp-session-id" not in response.headers
            assert response.json()["result"]["serverInfo"]["name"] == "py-agent-mail"
            response = await rpc(client, "synthetic-mail", "tools/list")
            assert {item["name"] for item in response.json()["result"]["tools"]} == MAIL_TOOLS
            response = await rpc(client, "synthetic-mail", "tools/call", {
                "name": "mail_summary", "arguments": {"request": {"project": "project-a"}},
            })
            assert response.json()["result"]["structuredContent"]["result"]["unread"] == 2
            assert db.unread_summary.await_count == 1
            response = await rpc(client, "synthetic-mail", "tools/call", {
                "name": "execute_target_argv", "arguments": {},
            })
            assert response.json()["result"]["isError"]
            for headers in ({"Host": "foreign.example.test"}, {"Origin": "https://foreign.example.test"}):
                response = await rpc(client, "synthetic-mail", "tools/list", headers=headers)
                assert response.status_code in (403, 421)
            assert token_store.revoke("synthetic-mail") is not None
            assert await provider.load_access_token("synthetic-mail") is not None
            response = await rpc(client, "synthetic-mail", "tools/list")
            assert response.status_code == 401
            response = await rpc(client, "synthetic-mail", "tools/call", {
                "name": "mail_summary", "arguments": {"request": {"project": "project-a"}},
            })
            assert response.status_code == 401
            assert db.unread_summary.await_count == 1
