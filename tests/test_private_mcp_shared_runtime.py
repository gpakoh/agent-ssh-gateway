"""Elevated private MCP uses the existing OAuth executor, not a second registry."""
from __future__ import annotations

import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from pydantic import AnyHttpUrl
from starlette.testclient import TestClient

from examples.mcp_client_remote.private_listener import (
    PrivateListenerConfig,
    build_shared_app,
    load_private_listener_config,
    prepare_shared_server,
)
from examples.mcp_server.oauth_provider import GatewayOAuthProvider
from scripts.mcp_streamable_http_route_probe import find_free_port

PEER = "192.168.56.10"
SERVER = "192.168.56.20"
ORIGIN = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
INTERNAL = ("127.0.0.1", 8789)


@pytest.fixture
def shared_env(monkeypatch):
    for key, value in {
        "MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS": PEER,
        "MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP": SERVER,
        "MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS": ORIGIN,
        "MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE": "full",
        "MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED": "true",
        "MCP_GATEWAY_TOOL_MODE": "mcp_client_write",
        "MCP_AUTH_MODE": "oauth",
        "MCP_SCOPE_ENFORCEMENT": "enforce",
        "MCP_ACCESS_PROFILE": "full",
    }.items():
        monkeypatch.setenv(key, value)


def test_config_accepts_only_verified_elevated(shared_env, monkeypatch):
    assert load_private_listener_config() == PrivateListenerConfig(
        frozenset({PEER}), SERVER, 8087, frozenset({ORIGIN}), "full",
    )
    monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED", "false")
    with pytest.raises(ValueError, match="network isolation"):
        load_private_listener_config()


@pytest.mark.parametrize(("key", "value"), [
    ("MCP_AUTH_MODE", "token"),
    ("MCP_SCOPE_ENFORCEMENT", "off"),
    ("MCP_ACCESS_PROFILE", "mcp_client_safe"),
    ("MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP", "8.8.8.8"),
    ("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS", PEER + ",192.168.56.11"),
])
def test_config_rejects_unsafe_settings(shared_env, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        load_private_listener_config()


def test_disabled_without_addresses(monkeypatch):
    monkeypatch.delenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS", raising=False)
    monkeypatch.delenv("MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP", raising=False)
    assert load_private_listener_config() is None


@pytest.fixture
def shared_module():
    @asynccontextmanager
    async def lifespan(_server):
        yield "shared-executor-lifecycle"

    auth = AuthSettings(
        issuer_url=AnyHttpUrl("https://gateway.example.com"),
        resource_server_url=AnyHttpUrl("https://gateway.example.com/mcp"),
        validate_token_resource=False,
    )
    provider = GatewayOAuthProvider()
    provider.register_static_token("public-test-token", profile="full", client_id="public-test")
    primary = FastMCP("primary", auth=auth, auth_server_provider=provider, lifespan=lifespan)
    observed = []

    def project_list() -> dict:
        token = get_access_token()
        context = primary.get_context()
        assert token is not None
        observed.append((token.client_id, context.request_context.lifespan_context, context.session))
        return {"projects": ["registered-project"], "count": 1}

    def list_ssh_targets() -> dict:
        return {"targets": ["approved-target"], "count": 1}

    def gitea_get_repo(owner: str, repo: str) -> dict:
        return {"owner": owner, "repo": repo}

    def workspace_file_write(project_id: str) -> dict:
        # A harmless test callable with the real scope-bearing tool name.
        token = get_access_token()
        assert token is not None
        return {"project": project_id, "caller": token.client_id}

    def docker_rm() -> dict:
        raise AssertionError("not allowed in developer profile")

    for fn in (project_list, list_ssh_targets, gitea_get_repo, workspace_file_write, docker_rm):
        primary.add_tool(fn)
    return SimpleNamespace(mcp=primary, _mcp_lifespan=lifespan, observed=observed)


def _client(app):
    async def asgi(scope, receive, send):
        if scope["type"] == "http":
            # Test-only socket metadata; production obtains this from Uvicorn.
            private = scope["path"] != "/public"
            scope = {
                **scope,
                "path": "/mcp",
                "raw_path": b"/mcp",
                "client": (PEER, 45000),
                "server": (SERVER, 8087) if private else INTERNAL,
            }
        await app(scope, receive, send)

    return TestClient(asgi, base_url=f"http://{SERVER}:8087")


def _rpc(client, headers, method, params=None, *, public=False, request_id=1):
    body = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params is not None:
        body["params"] = params
    return client.post("/public" if public else "/mcp", headers=headers, json=body)


def _decode(response):
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("application/json"):
        return response.json()
    return json.loads(next(
        line.removeprefix("data: ") for line in response.text.splitlines()
        if line.startswith("data: ")
    ))


def _initialize(client, *, public=False):
    headers = {"accept": "application/json, text/event-stream"}
    if public:
        headers.update({"host": "127.0.0.1:8789", "authorization": "Bearer public-test-token"})
    else:
        headers["origin"] = ORIGIN
    response = _rpc(client, headers, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "shared-runtime-test", "version": "1"},
    }, public=public)
    assert "result" in _decode(response)
    headers["mcp-session-id"] = response.headers["mcp-session-id"]
    headers["mcp-protocol-version"] = "2025-06-18"
    assert _rpc(client, headers, "notifications/initialized", public=public, request_id=None).status_code == 202
    return headers


def test_full_executes_same_callable_with_separate_identity_and_session(shared_env, shared_module):
    config = load_private_listener_config()
    assert config is not None
    app = build_shared_app(shared_module, config, *INTERNAL)
    with _client(app) as client:
        direct = _initialize(client)
        public = _initialize(client, public=True)
        for headers, is_public in ((direct, False), (public, True)):
            reply = _decode(_rpc(client, headers, "tools/call", {
                "name": "project_list", "arguments": {},
            }, public=is_public))
            assert not reply["result"].get("isError"), reply
            assert "registered-project" in json.dumps(reply)
        assert shared_module.observed[0][0].startswith("private-lan-")
        assert shared_module.observed[1][0] == "public-test"
        assert shared_module.observed[0][1] == shared_module.observed[1][1] == "shared-executor-lifecycle"
        assert shared_module.observed[0][2] is not shared_module.observed[1][2]
        direct_tools = _decode(_rpc(client, direct, "tools/list"))["result"]["tools"]
        public_tools = _decode(_rpc(client, public, "tools/list", public=True))["result"]["tools"]
        assert {t["name"]: t["inputSchema"] for t in direct_tools} == {
            t["name"]: t["inputSchema"] for t in public_tools
        }
        for name, args, evidence in [
            ("list_ssh_targets", {}, "approved-target"),
            ("gitea_get_repo", {"owner": "example", "repo": "fixture"}, "fixture"),
            ("workspace_file_write", {"project_id": "fixture"}, "private-lan-"),
        ]:
            reply = _decode(_rpc(client, direct, "tools/call", {"name": name, "arguments": args}))
            assert not reply["result"].get("isError"), reply
            assert evidence in json.dumps(reply)
        assert _rpc(client, {**direct, "mcp-session-id": public["mcp-session-id"]}, "tools/list").status_code == 404
        assert _rpc(client, {**public, "mcp-session-id": direct["mcp-session-id"]}, "tools/list", public=True).status_code == 404
        assert _rpc(client, {**direct, "authorization": "Bearer public-test-token"}, "tools/list").status_code == 401
        assert _rpc(client, {**direct, "x-forwarded-for": PEER}, "tools/list").status_code == 401
        assert _rpc(client, {k: v for k, v in direct.items() if k != "origin"}, "tools/list").status_code == 401


def test_developer_does_not_inherit_docker_admin(shared_env, shared_module, monkeypatch):
    monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE", "developer")
    config = load_private_listener_config()
    assert config is not None
    app = build_shared_app(shared_module, config, *INTERNAL)
    with _client(app) as client:
        headers = _initialize(client)
        tools = _decode(_rpc(client, headers, "tools/list"))["result"]["tools"]
        assert "docker_rm" not in {tool["name"] for tool in tools}
        reply = _decode(_rpc(client, headers, "tools/call", {"name": "docker_rm", "arguments": {}}))
        assert reply.get("error") or reply["result"]["isError"]


def test_actual_socket_dispatch_and_no_forwarded_identity(shared_module):
    # Loopback aliases are an isolated test fixture only. Production config
    # requires RFC1918 addresses and the dedicated macvlan preflight.
    internal_port = find_free_port()
    private_port = find_free_port()
    while private_port == internal_port:
        private_port = find_free_port()
    config = PrivateListenerConfig(
        frozenset({"127.0.0.1"}), "127.0.0.2", private_port, frozenset({ORIGIN}), "full",
    )
    server, sockets = prepare_shared_server(shared_module, config, "127.0.0.1", internal_port)
    thread = threading.Thread(target=server.run, kwargs={"sockets": sockets}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        url = f"http://127.0.0.2:{private_port}"
        with httpx.Client(
            base_url=url, transport=httpx.HTTPTransport(local_address="127.0.0.1"),
            timeout=10, trust_env=False,
        ) as client:
            assert client.get("/mcp").status_code == 401
            assert client.get("/register", headers={"origin": ORIGIN}).status_code == 401
            headers = _initialize(client)
            reply = _decode(_rpc(client, headers, "tools/call", {
                "name": "project_list", "arguments": {},
            }))
            assert "registered-project" in json.dumps(reply)
        with httpx.Client(
            base_url=url, transport=httpx.HTTPTransport(local_address="127.0.0.3"),
            timeout=5, trust_env=False,
        ) as client:
            assert client.get("/mcp", headers={
                "origin": ORIGIN, "x-forwarded-for": "127.0.0.1",
            }).status_code == 401
        with httpx.Client(
            base_url=f"http://127.0.0.1:{internal_port}", timeout=5, trust_env=False,
        ) as client:
            assert client.get("/mcp", headers={"origin": ORIGIN}).status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        for sock in sockets:
            sock.close()
    assert not thread.is_alive()
