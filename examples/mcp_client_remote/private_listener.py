"""Direct private MCP listener sharing the OAuth runtime, not its public sessions.

Only the operator-selected macvlan address is bound. The existing direct-peer
gate runs before an in-process credential is inserted. Neither the OAuth
provider nor the public proxy recognizes that credential; no secret is sent
over the private network. The SDK's separate session manager owns its own
transport lifecycles on the same executor event loop as the OAuth app.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import socket
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from examples.mcp_server.oauth_provider import GatewayOAuthProvider, hash_token
from examples.mcp_server.tool_scopes import get_profile_scopes, has_required_scope
from scripts.mcp_streamable_http_route_probe import (
    PRIVATE_DEVELOPER_TOOLS,
    _configure_transport,
)
from scripts.mcp_streamable_http_serve import PrivateClientAuthMiddleware
from scripts.private_mcp_network_preflight import (
    private_address,
    resolve_private_client_profile,
)


@dataclass(frozen=True)
class PrivateListenerConfig:
    clients: frozenset[str]
    server: str
    port: int
    origins: frozenset[str]
    profile: str


def load_private_listener_config() -> PrivateListenerConfig | None:
    raw_clients = os.environ.get("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS", "").strip()
    raw_server = os.environ.get("MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP", "").strip()
    if not raw_clients and not raw_server:
        return None
    if not raw_clients or not raw_server:
        raise ValueError("private shared MCP requires both client and server addresses")
    clients = frozenset(str(private_address(value)) for value in raw_clients.split(","))
    server = str(private_address(raw_server))
    if server in clients:
        raise ValueError("private shared MCP requires distinct client and server addresses")
    origins = frozenset(
        value.strip()
        for value in os.environ.get("MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS", "").split(",")
        if value.strip()
    )
    profile, origins = resolve_private_client_profile(
        len(clients), origins, os.environ.get("MCP_GATEWAY_TOOL_MODE", "").strip().lower()
    )
    if profile not in {"developer", "full"}:
        raise ValueError("shared runtime is only enabled for explicit elevated private profiles")
    if (
        os.environ.get("MCP_AUTH_MODE", "oauth").strip().lower() != "oauth"
        or os.environ.get("MCP_SCOPE_ENFORCEMENT", "enforce").strip().lower() != "enforce"
        or os.environ.get("MCP_ACCESS_PROFILE") != "full"
    ):
        raise ValueError("private shared MCP requires the enforced OAuth runtime")
    return PrivateListenerConfig(clients, server, 8087, origins, profile)


def build_shared_app(
    module: Any, config: PrivateListenerConfig, internal_host: str, internal_port: int
) -> Any:
    """Build two independent SDK session managers on one execution plane."""
    if not ipaddress.IPv4Address(internal_host).is_loopback:
        raise ValueError("shared runtime requires a loopback-only internal OAuth listener")
    primary = module.mcp
    if primary.settings.auth is None:
        raise ValueError("shared runtime requires an authenticated primary MCP app")

    # An ephemeral, private-provider-only credential makes the ordinary SDK
    # auth context (including caller identity and scope checks) available to
    # the existing audited tool functions. It is not a public OAuth grant.
    token = secrets.token_urlsafe(32)
    identity = hashlib.sha256(next(iter(config.clients)).encode("ascii")).hexdigest()[:24]
    scopes = get_profile_scopes("full")
    if config.profile == "developer":
        scopes = [scope for scope in scopes if scope in {
            "mcp:read", "mcp:project", "mcp:repo", "mcp:docs", "mcp:handoff", "mcp:admin",
        }]
    provider = GatewayOAuthProvider()
    provider.register_hashed_token(
        hash_token(token), scopes, client_id=f"private-lan-{identity}",
    )
    private = FastMCP(
        f"agent-ssh-gateway-private-{config.profile}",
        auth=primary.settings.auth,
        auth_server_provider=provider,
        lifespan=module._mcp_lifespan,
    )
    for tool in primary._tool_manager.list_tools():
        if config.profile == "developer" and tool.name not in PRIVATE_DEVELOPER_TOOLS:
            continue
        if not has_required_scope(scopes, tool.name):
            continue
        private.add_tool(
            tool.fn, name=tool.name, description=tool.description,
            annotations=tool.annotations,
        )
    _configure_transport(private, config.origins, frozenset({f"{config.server}:{config.port}"}))
    primary_app = primary.streamable_http_app()
    private_app = private.streamable_http_app()

    async def rejected(scope: dict, receive: Any, send: Any) -> None:
        await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)

    async def authorized(scope: dict, receive: Any, send: Any) -> None:
        # The existing gate rejected any caller-supplied Authorization or
        # forwarding headers before reaching this function.
        headers = [*scope["headers"], (b"authorization", f"Bearer {token}".encode("ascii"))]
        await private_app({**scope, "headers": headers}, receive, send)

    private_gate = PrivateClientAuthMiddleware(
        rejected,
        token,
        private_app=authorized,
        clients=config.clients,
        server=config.server,
        port=config.port,
        allowed_origins=config.origins,
        profile=config.profile,
    )

    @asynccontextmanager
    async def lifespan(_app: Any):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(primary_app.router.lifespan_context(primary_app))
            await stack.enter_async_context(private_app.router.lifespan_context(private_app))
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def dispatch(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await lifecycle(scope, receive, send)
        elif scope.get("server") == (config.server, config.port):
            await private_gate(scope, receive, send)
        elif scope.get("server") == (internal_host, internal_port):
            await primary_app(scope, receive, send)
        else:
            await rejected(scope, receive, send)

    return dispatch


def prepare_shared_server(
    module: Any, config: PrivateListenerConfig, internal_host: str, internal_port: int
) -> tuple[uvicorn.Server, list[socket.socket]]:
    """Bind both exact addresses before announcing service readiness."""
    app = build_shared_app(module, config, internal_host, internal_port)
    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, ws="none"))
    sockets: list[socket.socket] = []
    try:
        for address in ((internal_host, internal_port), (config.server, config.port)):
            sockets.append(socket.create_server(address))
    except BaseException:
        for sock in sockets:
            sock.close()
        raise
    return server, sockets
