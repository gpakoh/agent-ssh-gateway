#!/usr/bin/env python3
"""Private Streamable HTTP MCP transport entrypoint (Phase 18B PR2).

Serves the existing examples/mcp_server FastMCP tool set over the MCP
spec's current Streamable HTTP transport (protocol version
2025-06-18), bound to loopback by default — a sibling of
scripts/mcp_sse_serve.py, not a replacement for it. SSE is deprecated
at the protocol-spec level, not removed from this repo; this script
adds a second, additive private transport, exactly as designed in
docs/superpowers/specs/2026-07-26-private-streamable-http-mcp-transport.md
and planned in
docs/superpowers/plans/2026-07-26-private-streamable-http-mcp-implementation.md.

Route, methods, and status-code behavior are the ones empirically
discovered by scripts/mcp_streamable_http_route_probe.py (Phase 18B
PR1): a single `/mcp` endpoint, any HTTP method reaches the SDK's own
session manager, and GET/POST/DELETE without a valid MCP payload or
session all return 400 (not 405) — this entrypoint does not change
that behavior, it only adds bearer auth and Origin validation in front
of it.

Does not modify examples/mcp_server/server.py's stdio path (the
module is imported, not edited). Does not add Docker Compose / systemd
wiring. Does not enable public bind by default —
MCP_STREAMABLE_HTTP_ALLOW_NON_LOOPBACK=true is required to relax the
loopback-only guard, and this script does not set it.

This process always forces MCP_AUTH_MODE=token in its own environment
before importing examples.mcp_server.server, for the same reason
mcp_sse_serve.py does (see build_streamable_http_app() in
mcp_streamable_http_route_probe.py, reused here unchanged): without
it, the default MCP_AUTH_MODE=oauth wires a real FastMCP-native auth
layer that rejects MCP_STREAMABLE_HTTP_BEARER_TOKEN with its own error
response, unrelated to this script's own BearerAuthMiddleware.

Env vars:
  MCP_STREAMABLE_HTTP_HOST                default 127.0.0.1
  MCP_STREAMABLE_HTTP_PORT                default 8087 (distinct from
                                           SSE's 8086 — both entrypoints
                                           can run at once)
  MCP_STREAMABLE_HTTP_ALLOW_NON_LOOPBACK  must be exactly "true" to
                                           bind non-loopback
  MCP_STREAMABLE_HTTP_BEARER_TOKEN        required — protects /mcp
  MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS     optional comma-separated
                                           extra Origin allowlist
  MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS  optional exact RFC1918 IPv4 peers
  MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP   required with trusted peers;
                                           exact local private IPv4 address
  MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE  readonly (default), developer, full
  MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED  explicit operator assertion for elevated profiles
  MCP_CLIENT_SAFE_MODE                   must be "true"
  MCP_GATEWAY_TOOL_MODE                   mcp_client or mcp_client_write

MCP_STREAMABLE_HTTP_BEARER_TOKEN is never logged or echoed back in
responses.

Origin validation: per the MCP transport spec's DNS-rebinding guard
("Servers MUST validate the Origin header on all incoming
connections"), every request to /mcp is checked against an Origin
allowlist ahead of the bearer check — identical policy to
mcp_sse_serve.py's OriginValidationMiddleware (reused, not
reimplemented): a missing Origin header is allowed (CLI/curl/local MCP
clients routinely omit it); loopback Origins are allowed by default;
MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS can add exact extra origins — it
is not a path to public exposure; anything else is rejected with 403
regardless of bearer token validity. Only the sanitized Origin *host*
is ever logged on rejection, never the full header value.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_DIR = ROOT / "examples" / "mcp_server"

for _p in (str(MCP_SERVER_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.mcp_sse_serve import (  # noqa: E402
    BearerAuthMiddleware,
    ConfigError,
    OriginValidationMiddleware,
    require_safe_mode,
    validate_bind_host,
)
from scripts.mcp_sse_serve import is_non_loopback_allowed as _is_non_loopback_allowed  # noqa: E402
from scripts.mcp_sse_serve import parse_allowed_origins as _parse_allowed_origins  # noqa: E402
from scripts.mcp_sse_serve import require_bearer_token as _require_bearer_token  # noqa: E402
from scripts.mcp_sse_serve import resolve_host as _resolve_host  # noqa: E402
from scripts.mcp_sse_serve import resolve_port as _resolve_port  # noqa: E402
from scripts.mcp_streamable_http_route_probe import (  # noqa: E402
    build_private_streamable_http_apps,
)
from scripts.mcp_streamable_http_route_probe import (  # noqa: E402
    build_streamable_http_app as _build_streamable_http_app,
)
from scripts.private_mcp_network_preflight import resolve_private_client_profile  # noqa: E402

HEALTH_CHECK_PATH = "/healthz"
HOST_ENV_VAR = "MCP_STREAMABLE_HTTP_HOST"
PORT_ENV_VAR = "MCP_STREAMABLE_HTTP_PORT"
DEFAULT_PORT = 8087
ALLOW_NON_LOOPBACK_ENV_VAR = "MCP_STREAMABLE_HTTP_ALLOW_NON_LOOPBACK"
BEARER_TOKEN_ENV_VAR = "MCP_STREAMABLE_HTTP_BEARER_TOKEN"
ALLOWED_ORIGINS_ENV_VAR = "MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS"
ALLOWED_HOSTS_ENV_VAR = "MCP_STREAMABLE_HTTP_ALLOWED_HOSTS"
TRUSTED_CLIENT_IPS_ENV_VAR = "MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS"
TRUSTED_SERVER_IP_ENV_VAR = "MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP"
_PRIVATE_IPV4_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
TRANSPORT_LABEL = "MCP Streamable HTTP"
FULL_ACCESS_OPT_IN_ENV_VAR = "MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED"


def resolve_host() -> str:
    return _resolve_host(HOST_ENV_VAR)


def resolve_port() -> int:
    return _resolve_port(PORT_ENV_VAR, default=DEFAULT_PORT)


def is_non_loopback_allowed() -> bool:
    return _is_non_loopback_allowed(ALLOW_NON_LOOPBACK_ENV_VAR)


def require_bearer_token() -> str:
    return _require_bearer_token(BEARER_TOKEN_ENV_VAR)


def parse_allowed_origins() -> frozenset[str]:
    return _parse_allowed_origins(ALLOWED_ORIGINS_ENV_VAR)


def parse_allowed_hosts() -> frozenset[str]:
    raw = os.environ.get(ALLOWED_HOSTS_ENV_VAR, "")
    return frozenset(value.strip() for value in raw.split(",") if value.strip())


def _private_ipv4(raw: str, env_var: str) -> str:
    try:
        address = ipaddress.IPv4Address(raw)
    except ValueError as exc:
        raise ConfigError(f"{env_var} requires exact private IPv4 addresses") from exc
    if not any(address in network for network in _PRIVATE_IPV4_NETWORKS):
        raise ConfigError(f"{env_var} requires exact RFC1918 IPv4 addresses")
    return str(address)


def require_full_bearer_access() -> bool:
    """Explicit admin opt-in: never allow trusted-IP bypass for this profile.

    The private HTTP listener is not an OAuth authorization server. Its full
    profile is therefore restricted to a separately authenticated Bearer
    connection, irrespective of private-network peer identity.
    """
    if os.environ.get("MCP_ACCESS_PROFILE", "mcp_client_safe").strip() != "full":
        return False
    if os.environ.get(FULL_ACCESS_OPT_IN_ENV_VAR) != "true":
        raise ConfigError(f"MCP_ACCESS_PROFILE=full requires {FULL_ACCESS_OPT_IN_ENV_VAR}=true")
    if os.environ.get("MCP_GATEWAY_TOOL_MODE", "").strip().lower() != "mcp_client_write":
        raise ConfigError("Full private MCP requires MCP_GATEWAY_TOOL_MODE=mcp_client_write")
    if os.environ.get("MCP_GATEWAY_WRITE_MODE") != "full":
        raise ConfigError("Full private MCP requires MCP_GATEWAY_WRITE_MODE=full")
    return True


def resolve_trusted_clients(host: str) -> tuple[frozenset[str], str]:
    """Opt-in direct network authentication, never valid on public/proxied MCP."""
    raw_clients = os.environ.get(TRUSTED_CLIENT_IPS_ENV_VAR, "").strip()
    raw_server = os.environ.get(TRUSTED_SERVER_IP_ENV_VAR, "").strip()
    if not raw_clients and not raw_server:
        return frozenset(), ""
    if not raw_clients or not raw_server:
        raise ConfigError("Trusted MCP clients require both client and server IP settings")
    clients = frozenset(
        _private_ipv4(value.strip(), TRUSTED_CLIENT_IPS_ENV_VAR)
        for value in raw_clients.split(",")
    )
    server = _private_ipv4(raw_server, TRUSTED_SERVER_IP_ENV_VAR)
    if server in clients or host not in ("0.0.0.0", server) or not is_non_loopback_allowed():
        raise ConfigError("Trusted MCP clients require a distinct private non-loopback listener")
    from tool_modes import get_tool_mode, is_mcp_client_safe_mode  # noqa: PLC0415

    if (
        get_tool_mode() not in {"mcp_client", "mcp_client_write"}
        or not is_mcp_client_safe_mode()
        or os.environ.get("MCP_ACCESS_PROFILE") != "mcp_client_safe"
    ):
        raise ConfigError("Trusted MCP clients require a supported private mode and mcp_client_safe")
    return clients, server


class PrivateClientAuthMiddleware(BearerAuthMiddleware):
    """Authenticate an explicitly configured direct peer on the private listener.

    All other requests retain the original bearer policy. Never use forwarded
    headers as identity; the entrypoint disables Uvicorn proxy-header handling.
    This is network trust, not proof of device/user identity.
    """

    def __init__(
        self,
        app: Any,
        token: str,
        *,
        private_app: Any,
        clients: frozenset[str],
        server: str,
        port: int,
        allowed_origins: frozenset[str],
        profile: str = "readonly",
    ) -> None:
        super().__init__(app, token, exempt_paths=frozenset({HEALTH_CHECK_PATH}))
        self._private_app = private_app
        self._clients = clients
        self._server = (server, port)
        self._host = f"{server}:{port}".encode("ascii")
        self._origins = allowed_origins
        self._profile = profile

    def _trusted(self, scope: dict) -> bool:
        if scope.get("type") != "http" or scope.get("path") != "/mcp":
            return False
        if scope.get("method") not in {"GET", "POST", "DELETE"}:
            return False
        peer = scope.get("client")
        if not peer or peer[0] not in self._clients or scope.get("server") != self._server:
            return False
        headers = scope.get("headers") or []
        if any(
            key in {b"authorization", b"forwarded", b"x-real-ip"}
            or key.startswith(b"x-forwarded-")
            for key, _value in headers
        ):
            return False
        if [value for key, value in headers if key == b"host"] != [self._host]:
            return False
        origins = [value.decode("latin-1") for key, value in headers if key == b"origin"]
        return (not origins and self._profile == "readonly") or (
            len(origins) == 1 and origins[0] in self._origins
        )

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if self._trusted(scope):
            logging.getLogger("uvicorn.error").info(
                "Private MCP network authentication: peer=%s method=%s profile=%s",
                scope["client"][0],
                scope["method"],
                self._profile,
            )
            await self._private_app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def build_inner_app(
    extra_allowed_origins: frozenset[str] = frozenset(),
    extra_allowed_hosts: frozenset[str] = frozenset(),
) -> Any:
    """Build the bare (unauthenticated-at-our-layer) Streamable HTTP
    Starlette app. Thin wrapper over
    mcp_streamable_http_route_probe.build_streamable_http_app() —
    reused, not duplicated, so the exact same safe-mode/auth-unwiring/
    transport-security-extension logic backs both PR1's probe and this
    entrypoint.
    """
    return _build_streamable_http_app(extra_allowed_origins, extra_allowed_hosts)


def build_app() -> tuple[Any, str, int]:
    """Validate the environment and return (asgi_app, host, port).

    Mirrors mcp_sse_serve.py's build_app() exactly: safe mode and
    token checks before the heavier tool-set import, and
    OriginValidationMiddleware wrapping BearerAuthMiddleware (not the
    other way around) so an invalid Origin is rejected with 403 before
    the bearer token is even inspected.
    """
    require_safe_mode()
    full_bearer_only = require_full_bearer_access()
    token = require_bearer_token()
    host = resolve_host()
    port = resolve_port()
    validate_bind_host(
        host,
        is_non_loopback_allowed(),
        override_env_var=ALLOW_NON_LOOPBACK_ENV_VAR,
        transport_label=TRANSPORT_LABEL,
    )
    extra_allowed_origins = parse_allowed_origins()
    extra_allowed_hosts = set(parse_allowed_hosts())
    # Allow configured listen/bind address so private-network clients can connect
    # using the same host:port they are configured to reach.
    bind_host = os.environ.get("MCP_BIND_HOST", "").strip()
    extra_allowed_hosts.add(f"{host}:{port}")
    if bind_host:
        extra_allowed_hosts.add(f"{bind_host}:{port}")
        extra_allowed_hosts.add(bind_host)
    extra_allowed_hosts = frozenset(h for h in extra_allowed_hosts if h)

    # Full/admin mode must *never* inherit the trusted-IP shortcut, even if
    # historical MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS remain configured.
    clients, private_server = (
        (frozenset(), "") if full_bearer_only else resolve_trusted_clients(host)
    )
    if full_bearer_only:
        # No private peer app is created: legacy trusted-client profile
        # settings cannot re-enable network-only administrative access.
        profile, private_origins = "readonly", frozenset()
    else:
        try:
            profile, private_origins = resolve_private_client_profile(
                len(clients), extra_allowed_origins, os.environ.get("MCP_GATEWAY_TOOL_MODE", "").strip().lower()
            )
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    if clients:
        from starlette.applications import Starlette  # noqa: PLC0415

        inner_app, private_app = build_private_streamable_http_apps(
            extra_allowed_origins, frozenset({f"{private_server}:{port}"}) | extra_allowed_hosts, profile
        )

        @asynccontextmanager
        async def lifespan(_app: Any):
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(inner_app.router.lifespan_context(inner_app))
                await stack.enter_async_context(private_app.router.lifespan_context(private_app))
                yield

        lifecycle = Starlette(lifespan=lifespan)

        async def primary(scope: dict, receive: Any, send: Any) -> None:
            if scope["type"] == "lifespan":
                await lifecycle(scope, receive, send)
            else:
                await inner_app(scope, receive, send)

        app: Any = PrivateClientAuthMiddleware(
            primary,
            token,
            private_app=private_app,
            clients=clients,
            server=private_server,
            port=port,
            allowed_origins=private_origins,
            profile=profile,
        )
    else:
        inner_app = build_inner_app(extra_allowed_origins, extra_allowed_hosts)
        app = BearerAuthMiddleware(inner_app, token, exempt_paths=frozenset({HEALTH_CHECK_PATH}))
    app = OriginValidationMiddleware(app, extra_allowed_origins)
    return app, host, port


def main() -> int:
    try:
        app, host, port = build_app()
    except ConfigError as exc:
        print(f"mcp_streamable_http_serve: refusing to start: {exc}", file=sys.stderr)
        return 1

    import uvicorn  # noqa: PLC0415

    print(
        f"mcp_streamable_http_serve: starting on {host}:{port} (bearer auth enabled)",
        file=sys.stderr,
    )
    if os.environ.get(TRUSTED_CLIENT_IPS_ENV_VAR, "").strip():
        uvicorn.run(app, host=host, port=port, proxy_headers=False, timeout_graceful_shutdown=15)
    else:
        uvicorn.run(app, host=host, port=port, timeout_graceful_shutdown=15)
    return 0


if __name__ == "__main__":
    sys.exit(main())
