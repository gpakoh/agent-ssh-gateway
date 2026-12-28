"""Experimental MCP server for agent-ssh-gateway.

This server is intentionally kept outside the gateway core.
"""
# ruff: noqa: E402 — late imports intentional for --reload compat

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import time as _time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

_mcp_started_at = _time.time()

from docker_confirm import ConfirmStore
from gateway_client import (
    CleanupTargets,  # noqa: F401 (facade: lifecycle cleanup uses this type)
    GatewayClient,
    GatewayClientError,  # noqa: F401 (facade: tests raise this class by server-module identity)
    GatewayClientSessionPool,
)
from mcp.server.fastmcp import FastMCP
from mcp_client_tools import (
    read_file,  # noqa: F401 (facade: tests patch this name)
)

from app import build_info
from examples.mcp_client_remote.fleet.context7_server import (
    _call_upstream as _call_context7_upstream,  # noqa: F401  (facade: tests monkeypatch this name)
)
from examples.mcp_client_remote.fleet.docker_client import (
    DockerClient,  # noqa: F401  (facade: tests patch this name)
)
from examples.mcp_client_remote.fleet.gitea_client import (
    GiteaClient,  # noqa: F401  (facade: tests monkeypatch this name)
)
from examples.mcp_client_remote.fleet.github_client import (
    GitHubClient,  # noqa: F401  (facade: tests monkeypatch this name)
    normalize_list_response,  # noqa: F401  (facade)
)
from examples.mcp_client_remote.fleet.postgres_client import PostgresClient
from examples.mcp_client_remote.fleet.shared import (
    list_pagination_meta,  # noqa: F401  (facade)
    minimize_issue_payload,  # noqa: F401  (facade)
)

# OAuth provider and settings
from examples.mcp_server.fleet_runtime import (
    close_fleet_runtime,  # noqa: F401 (facade only; never per-session)
)
from examples.mcp_server.mcp_audit import (
    McpAuditEvent,  # noqa: F401 (facade: tests import this name)
    get_audit_logger,  # noqa: F401 (facade: tests patch this name)
)
from examples.mcp_server.mcp_infra import auth_setup, gateway_errors, runtime, tool_registry
from examples.mcp_server.schema_cache import cached_tools_list
from examples.mcp_server.surface_parity import (
    MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES,
    ClientSurfaceAttestation,
    clear_session_attestation,
    load_accumulated_client_visible_schemas,
    load_session_attestation,
    normalize_client_toolset_hash,
    normalize_client_visible_schemas,
    normalize_client_visible_tool_names,
    normalize_required_guard_tool_names,
    record_client_visible_schemas,
    record_session_attestation,
    record_tool_list_refresh_notification,
    tool_list_refresh_notification_sent,
)

_auth_settings, _auth_provider, _agent_router = auth_setup.setup()

_MCP_SESSION_RELEASE_DEADLINE_SECONDS = 4.0


def prepare_oauth_token_store() -> None:
    """Prepare durable OAuth refresh storage at application startup."""
    if _auth_settings is not None:
        auth_setup.prepare_oauth_token_store(_auth_provider)


@asynccontextmanager
async def _mcp_lifespan(_server: FastMCP) -> AsyncIterator[Any]:
    """Own resources for one SDK ServerSession and release them on transport close.

    MCP SDK 1.29 enters this lifespan once per ``Server.run()`` / ``ServerSession``.
    Its handler task group is cancelled before this context exits, so releasing the
    scoped gateway client here cannot race an in-flight tool from the same transport.
    SSH SIDs themselves have a finite server-side idle timeout and are allowed to
    expire while an abandoned MCP transport stays open; the next real tool call uses
    the existing SESSION_NOT_FOUND auto-reconnect path instead of an immortal heartbeat.
    """
    lifecycle_owner = object()
    try:
        yield lifecycle_owner
    finally:
        # Attestation ownership is purely local and must end before any
        # cancellable network cleanup so a torn-down transport cannot leak
        # client-reported catalog state into a later lifecycle.
        clear_session_attestation(lifecycle_owner)

        gateway_pool = globals().get("_gateway_client_sessions")
        agent_pool = globals().get("_agent_client_sessions")

        # End local ownership synchronously before any cancellable network I/O.
        # Once detached, this lifecycle can no longer mutate pool membership or
        # client ownership/session state, even if its network cleanup is cancelled.
        detached: list[tuple[GatewayClient, CleanupTargets]] = []
        if isinstance(gateway_pool, GatewayClientSessionPool):
            detached.extend(gateway_pool.detach_owner(lifecycle_owner))
        if isinstance(agent_pool, GatewayClientSessionPool):
            detached.extend(agent_pool.detach_owner(lifecycle_owner))

        async def _release_sid(scoped: GatewayClient, sid: str) -> None:
            await scoped.release_sid_async(sid)

        # Transport teardown itself may be cancelled. Shield only this bounded
        # task group. Unlike an abandoned worker thread, every cleanup coroutine
        # remains owned by this task group and is cancelled/joined before exit.
        with anyio.move_on_after(_MCP_SESSION_RELEASE_DEADLINE_SECONDS, shield=True):
            async with anyio.create_task_group() as task_group:
                for scoped, targets in detached:
                    for sid in targets.all_sids:
                        task_group.start_soon(_release_sid, scoped, sid)


mcp = FastMCP(
    "agent-ssh-gateway",
    auth=_auth_settings,
    auth_server_provider=_auth_provider if _auth_settings else None,
    lifespan=_mcp_lifespan,
)
runtime.set_mcp(mcp)
client = GatewayClient()
_agent_executor_host = os.environ.get("MCP_AGENT_EXECUTOR_SSH_HOST", "").strip()
_agent_client_configured = bool(_agent_executor_host)
agent_client = (
    GatewayClient(
        base_url=client.base_url,
        api_key=client.api_key,
        session_id="",
        ssh_host=_agent_executor_host,
        ssh_port=int(os.environ.get("MCP_AGENT_EXECUTOR_SSH_PORT", "2222")),
        ssh_user=os.environ.get("MCP_AGENT_EXECUTOR_SSH_USERNAME", "").strip(),
        ssh_key_path=os.environ.get("MCP_AGENT_EXECUTOR_SSH_KEY_PATH", "").strip()
        or os.environ.get("GATEWAY_SSH_KEY_PATH", "").strip(),
    )
    if _agent_client_configured
    else client
)

_glibc_executor_host = os.environ.get("MCP_GLIBC_EXECUTOR_SSH_HOST", "").strip()
_glibc_client_configured = bool(_glibc_executor_host)
glibc_client = (
    GatewayClient(
        base_url=client.base_url,
        api_key=client.api_key,
        session_id="",
        ssh_host=_glibc_executor_host,
        ssh_port=int(os.environ.get("MCP_GLIBC_EXECUTOR_SSH_PORT", "2222")),
        ssh_user=os.environ.get("MCP_GLIBC_EXECUTOR_SSH_USERNAME", "").strip(),
        ssh_key_path=os.environ.get("MCP_GLIBC_EXECUTOR_SSH_KEY_PATH", "").strip()
        or os.environ.get("GATEWAY_SSH_KEY_PATH", "").strip(),
    )
    if _glibc_client_configured
    else None
)

_gateway_client_sessions = GatewayClientSessionPool()
_agent_client_sessions = GatewayClientSessionPool()
_glibc_client_sessions = GatewayClientSessionPool()


def _current_mcp_session() -> Any | None:
    """Return the SDK-owned MCP ServerSession for the active request, if any.

    MCP SDK v1.29 does not expose the wire ``Mcp-Session-Id`` to handlers,
    and trusting that raw client-supplied header would be an identity bug.
    ``FastMCP.get_context().session`` is the server-created session object and
    stays stable for the lifetime of a stateful Streamable HTTP transport.
    Outside a request (stdio helpers, unit tests, startup code), retain the
    historical process-global client behavior.
    """
    try:
        return mcp.get_context().session
    except (LookupError, ValueError):
        return None


def _current_mcp_lifecycle_owner() -> Any | None:
    """Return the per-ServerSession lifespan owner for deterministic cleanup."""
    try:
        return mcp.get_context().request_context.lifespan_context
    except (AttributeError, LookupError, ValueError):
        return None


def _current_auth_reuse_key() -> str | None:
    """Return an opaque authenticated identity key for logical SID reuse.

    The raw bearer token never leaves request context and is never logged or
    stored. Dynamic OAuth clients use their stable ``client_id`` so routine
    access-token refresh does not strand otherwise reusable SSH sessions.
    Static-token mode deliberately falls back to a token fingerprint because
    all static tokens share the synthetic ``mcp_static`` client id. If auth
    context is unavailable, fail closed to the historical destroy-on-transport-
    close behavior.
    """
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token

        access_token = get_access_token()
        if access_token is None:
            return None
        token = str(getattr(access_token, "token", "") or "")
        client_id = str(getattr(access_token, "client_id", "") or "")
        if client_id and client_id != "mcp_static":
            material = b"client\0" + client_id.encode("utf-8")
        elif token:
            material = b"token\0" + token.encode("utf-8")
        else:
            return None
        return hashlib.sha256(material).hexdigest()
    except Exception:
        return None


def _tools_list_cache_key_parts() -> tuple[str | None, str | None, str | None]:
    """Return (build_id, plane_state, toolset_hash) for the tools/list cache.

    The build id comes from the canonical ``app.build_info`` source; the
    plane state is probed from the live Gateway health endpoint with the
    same 2s deadline as ``gateway_catalog``. The parts are returned
    independently: a health failure or a non-ready plane yields
    ``plane_state=None`` (and only that part), while a valid build id and
    toolset hash are still reported. Any part that is missing or unusable
    makes the cache key invalid, so ``cached_tools_list`` forces a fresh
    server-side list instead of serving a cached one.

    Known limitation: the health probe is synchronous and runs on the
    event loop, so a slow Gateway can block other requests for up to the
    2s deadline. This matches ``gateway_catalog`` and is accepted for now;
    moving the probe off the loop is a separate change.
    """
    try:
        plane_state = None
        try:
            health = get_gateway_client().health(timeout=2)
        except Exception:
            health = None
        if isinstance(health, dict) and health.get("ready") is True:
            plane = health.get("command_plane")
            if isinstance(plane, dict) and isinstance(plane.get("state"), str):
                plane_state = plane["state"]
        return build_info.current_build_sha(), plane_state, compute_toolset_hash(mcp)
    except Exception:
        return None, None, None


async def _cached_list_tools() -> Any:
    """Serve the native ``tools/list`` contract through the session cache.

    FastMCP registers ``tools/list`` in ``FastMCP.__init__`` via
    ``_setup_handlers``; there is no public override hook, so this wraps
    the underlying lowlevel handler after construction (see
    ``_install_tools_list_cache``). The cache is keyed by
    (build_id, plane_state, toolset_hash) per authenticated session and
    only reuses a list while that key is unchanged; a build or plane
    change rebuilds from the live tool registry. Authorization is
    unaffected: the SDK's auth middleware runs before this handler, and
    the cache only decides whether a fresh server-side list may be
    reused — it never filters tools or grants access.

    This handler must stay async: the lowlevel dispatcher awaits the
    wrapped callable, and ``FastMCP.list_tools`` is a coroutine function.
    A synchronous handler would return an un-awaited coroutine that the
    cache would store and hand back on the next hit.
    """
    build_id, plane_state, toolset_hash = _tools_list_cache_key_parts()

    async def _build() -> Any:
        return await FastMCP.list_tools(mcp)

    tools, _reused = await cached_tools_list(
        _current_mcp_session(),
        build_id=build_id,
        plane_state=plane_state,
        toolset_hash=toolset_hash,
        builder=_build,
    )
    return tools


def _install_tools_list_cache() -> None:
    """Re-register the lowlevel ``tools/list`` handler through the cache.

    Called once, after ``mcp`` is constructed and before any transport
    starts. Re-registering replaces the handler FastMCP installed in
    ``_setup_handlers``; the underlying ``FastMCP.list_tools`` still
    builds from the live ``_tool_manager`` on every miss.
    """

    mcp._mcp_server.list_tools()(_cached_list_tools)


_install_tools_list_cache()


def get_gateway_client() -> Any:
    """Resolve gateway client state for the current logical MCP transport."""
    session = _current_mcp_session()
    if session is None:
        return client
    return _gateway_client_sessions.get(
        client,
        session,
        _current_mcp_lifecycle_owner(),
        reuse_key=_current_auth_reuse_key(),
    )


def get_agent_client() -> Any:
    """Resolve dedicated executor client state for the current MCP transport."""
    if not _agent_client_configured:
        return get_gateway_client()
    session = _current_mcp_session()
    if session is None:
        return agent_client
    return _agent_client_sessions.get(
        agent_client,
        session,
        _current_mcp_lifecycle_owner(),
        reuse_key=_current_auth_reuse_key(),
    )


def get_glibc_client() -> Any | None:
    """Resolve the glibc verifier-executor client, or None if unconfigured.

    Returns None (not the default client) so callers keep the Alpine
    executor when the glibc plane is not deployed.
    """
    if not _glibc_client_configured or glibc_client is None:
        return None
    session = _current_mcp_session()
    if session is None:
        return glibc_client
    return _glibc_client_sessions.get(
        glibc_client,
        session,
        _current_mcp_lifecycle_owner(),
        reuse_key=_current_auth_reuse_key(),
    )


register_tool = tool_registry.register_tool
instrumented = tool_registry.instrumented
_envelope_to_call_tool_result = tool_registry._envelope_to_call_tool_result
compute_toolset_hash = tool_registry.compute_toolset_hash
run_tool = tool_registry.run_tool
_validate_project = tool_registry._validate_project
_GATEWAY_ERROR_CODE_MAP = gateway_errors._GATEWAY_ERROR_CODE_MAP
_gateway_error_message = gateway_errors._gateway_error_message
_gateway_error_hint = gateway_errors._gateway_error_hint
_classify_gateway_error = gateway_errors._classify_gateway_error

# ── Docker hostname resolver ────────────────────────────────────────


def _resolve_docker_host(hostname: str, network: str = "internal_net") -> str:
    """Resolve a Docker container name to its IP on a given network.

    Falls back to the hostname as-is when resolution fails (off-host,
    no Docker, different network, etc.).
    """
    import subprocess

    try:
        fmt = f"{{{{.NetworkSettings.Networks.{network}.IPAddress}}}}"
        result = subprocess.run(
            ["docker", "inspect", "-f", fmt, hostname],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            ip = result.stdout.strip()
            if ip:
                return ip
    except Exception:
        pass
    return hostname


# ── Postgres DSN ────────────────────────────────────────────────────
def _build_pg_dsn(pg_vars: dict[str, str]) -> str | None:
    h = pg_vars.get("PGHOST", "")
    p = pg_vars.get("PGPORT", "5432")
    d = pg_vars.get("PGDATABASE", "")
    u = pg_vars.get("PGUSER", "")
    pw = pg_vars.get("PGPASSWORD", "")
    if not all([h, d, u, pw]):
        return None
    resolved_host = _resolve_docker_host(h)
    if resolved_host != h:
        print(f"  resolved {h} -> {resolved_host} via docker inspect", file=sys.stderr)
    from urllib.parse import quote_plus

    return (
        f"postgresql://{quote_plus(u)}:{quote_plus(pw)}@{resolved_host}:{p}/{d}"
        f"?sslmode=disable&application_name=mcp_gateway"
    )


PG_DSN: str | None = None
_pg_env = "/etc/agent-mcp-postgres.env"  # public-hygiene: allow — container config path, not host topology
if os.path.exists(_pg_env):
    # Legacy systemd fleet-of-adapters convention: a separate systemd unit
    # (agent-mcp-postgres) owns this file, deliberately scoped down (e.g.
    # a read-only DB user) independently of whatever PG* vars this
    # process's own env file happens to carry -- preserved as-is,
    # unchanged, so that scoping can't silently regress.
    _pg_vars: dict[str, str] = {}
    with open(_pg_env) as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                _pg_vars[k] = v
    PG_DSN = _build_pg_dsn(_pg_vars)

if PG_DSN is None:
    # Docker deployment: docker-compose.yml's mcp-oauth/mcp-server services
    # already set PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD directly as
    # container env vars -- there's no separate host file to read inside a
    # container. Without this fallback PG_DSN stayed None forever there
    # (confirmed live: postgres_* tools always failed with "Postgres not
    # configured" despite every PG* var being correctly set) even though
    # tools_manifest still advertised postgres_* as enabled (MAJOR audit
    # finding -- the manifest-accuracy half of this bug; this is the
    # functional half underneath it).
    PG_DSN = _build_pg_dsn(dict(os.environ))

# Dedicated generic-query credential. An empty/whitespace-only value
# means "not configured" (same as unset): Compose pass-through and .env
# files commonly materialise an absent optional DSN as "". A non-empty
# but invalid value is a real credential intent and must never fall
# back to the legacy (potentially privileged) connection.
PG_QUERY_DSN = os.environ.get("MCP_POSTGRES_QUERY_DSN")
_pg_client: PostgresClient | None = None


def _get_pg_client() -> PostgresClient | None:
    global _pg_client
    if _pg_client is None:
        if isinstance(PG_QUERY_DSN, str) and PG_QUERY_DSN.strip():
            _pg_client = PostgresClient(PG_QUERY_DSN, require_isolated_role=True)
        elif PG_DSN is not None:
            _pg_client = PostgresClient(PG_DSN)
    return _pg_client


_confirm_store: ConfirmStore = ConfirmStore()


# ── Tools Manifest ──────────────────────────────────────────────

from tools_manifest import build_manifest as _build_manifest  # noqa: E402

_scope_enforcement = os.environ.get("MCP_SCOPE_ENFORCEMENT", "off").strip().lower()
if _scope_enforcement not in ("off", "audit", "enforce"):
    _scope_enforcement = "off"


def _unavailable_tool_reasons() -> dict[str, str]:
    """Map tool name -> reason it's registered but won't actually work.

    MAJOR audit finding: tools_manifest reported "enabled": True
    unconditionally for docker_*/resolve_library_id/query_docs/postgres_*
    even in images/deployments missing their actual runtime dependency
    (confirmed live: this image has neither `docker` nor `npx` on PATH) --
    a client had no way to distinguish "registered" from "will actually
    work" short of calling the tool and getting a runtime error. Computed
    here (not inside tools_manifest.build_manifest(), which stays pure
    registry introspection with no I/O) from cheap, no-network-call
    signals: PATH lookups and PG_DSN's own resolution (see _build_pg_dsn).
    """
    from tool_scopes import TOOL_SCOPES

    COMPOSE_TOOLS = {
        "docker_compose_ps",
        "docker_compose_services",
        "docker_compose_one_shot",
        "docker_compose_up",
        "docker_compose_restart",
        "docker_compose_build",
        "docker_compose_logs",
        "docker_compose_down",
        "docker_deploy_contract",
    }

    reasons: dict[str, str] = {}
    docker_cli = shutil.which("docker")
    docker_connectable = bool(os.environ.get("DOCKER_HOST")) or os.path.exists(
        "/var/run/docker.sock"
    )
    if docker_cli is None:
        msg = "docker CLI not present in this image"
        for name, scopes in TOOL_SCOPES.items():
            if "mcp:docker" in scopes or "mcp:docker:admin" in scopes:
                reasons[name] = msg
    elif not docker_connectable:
        msg = "docker CLI present but no docker daemon socket/DOCKER_HOST reachable"
        for name, scopes in TOOL_SCOPES.items():
            if "mcp:docker" in scopes or "mcp:docker:admin" in scopes:
                reasons[name] = msg
    else:
        # Docker CLI present and daemon reachable — now verify compose plugin
        # for compose-specific tools.  Without the plugin `docker compose`
        # fails with "docker: 'compose' is not a docker command".
        compose_plugin_paths = (
            Path("/usr/local/lib/docker/cli-plugins/docker-compose"),
            Path("/usr/local/libexec/docker/cli-plugins/docker-compose"),
            Path("/usr/lib/docker/cli-plugins/docker-compose"),
            Path("/usr/libexec/docker/cli-plugins/docker-compose"),
        )
        compose_ok = any(
            path.is_file() and os.access(path, os.X_OK) for path in compose_plugin_paths
        )
        if not compose_ok:
            msg = "Docker Compose v2 plugin not installed in this image"
            for name in COMPOSE_TOOLS:
                if name in TOOL_SCOPES:
                    reasons[name] = msg
    if shutil.which("npx") is None:
        msg = "npx not present in this image"
        for name, scopes in TOOL_SCOPES.items():
            if "mcp:docs" in scopes:
                reasons[name] = msg
    # Empty/whitespace-only query DSN means unconfigured (same as unset);
    # only mark unavailable when no usable connection can be selected.
    if not (isinstance(PG_QUERY_DSN, str) and PG_QUERY_DSN.strip()) and PG_DSN is None:
        msg = "Postgres query connection not configured"
        for name, scopes in TOOL_SCOPES.items():
            if "mcp:postgres" in scopes:
                reasons[name] = msg
    return reasons


def gateway_tools_manifest(
    scope: str | None = None,
    mode: str | None = None,
    name_prefix: str | None = None,
    include_descriptions: bool = True,
    offset: int = 0,
    limit: int | None = None,
    client_visible_tool_names: list[str] | None = None,
    client_visible_tool_names_complete: bool = False,
    required_guard_tool_names: list[str] | None = None,
    client_catalog_toolset_hash: str | None = None,
    include_schemas: bool = False,
    client_visible_schemas: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the server tool manifest plus optional client-reported diagnostics.

    Client-visible tool names are bounded attestations only; they are never
    independently verified and never become implicit mutation preconditions.
    Reports are retained only when bound to the current server-created MCP
    lifecycle, authenticated identity, and live toolset hash.

    ``client_catalog_toolset_hash`` (default None) is the toolset hash the
    caller's external catalog was built from, if known.  It is rendered as a
    typed ``catalog_state`` (current/stale/unproven) with a safe refresh action
    so a long-lived client can detect a stale catalog instead of inferring it.
    Diagnostic only; it never alters tool registration or mutation gating.
    """

    def _manifest() -> dict[str, Any]:
        toolset_hash = compute_toolset_hash(mcp)
        lifecycle_owner = _current_mcp_lifecycle_owner()
        auth_identity = _current_auth_reuse_key()

        # Validate every caller-controlled value before any state write.
        validated_client_catalog_hash = normalize_client_toolset_hash(client_catalog_toolset_hash)
        validated_client_visible_schemas = normalize_client_visible_schemas(client_visible_schemas)
        required_guard_tools = normalize_required_guard_tool_names(required_guard_tool_names or [])

        attestation: ClientSurfaceAttestation | None = None
        observation_status = "not_supplied"
        if client_visible_tool_names is not None:
            normalized = normalize_client_visible_tool_names(client_visible_tool_names)
            if lifecycle_owner is not None and auth_identity is not None and toolset_hash:
                attestation = record_session_attestation(
                    lifecycle_owner,
                    auth_identity,
                    toolset_hash,
                    list(normalized),
                    client_visible_tool_names_complete,
                )
                observation_status = "supplied_bound"
            else:
                attestation = ClientSurfaceAttestation(
                    auth_identity="",
                    toolset_hash=toolset_hash,
                    names=normalized,
                    complete=bool(client_visible_tool_names_complete),
                )
                observation_status = "supplied_unbound"
        else:
            attestation = load_session_attestation(
                lifecycle_owner,
                auth_identity,
                toolset_hash,
            )
            if attestation is not None:
                observation_status = "supplied_bound"

        # Schema parity is evaluated against the session-bound accumulated
        # set, so a full 208-tool attestation can be submitted in chunks
        # under the per-call 64 KiB cap and still reach "ok".  Unbound
        # calls (no lifecycle/identity) stay one-shot: only this call's
        # chunk is compared.  A bound call with no chunk reuses the
        # accumulated set; a bound chunk merges into it (invalidating any
        # set bound to a previous toolset hash).
        effective_client_visible_schemas = validated_client_visible_schemas
        if validated_client_visible_schemas is not None and lifecycle_owner is not None:
            if auth_identity is not None and toolset_hash:
                effective_client_visible_schemas = record_client_visible_schemas(
                    lifecycle_owner,
                    auth_identity,
                    toolset_hash,
                    validated_client_visible_schemas,
                )
        elif validated_client_visible_schemas is None:
            effective_client_visible_schemas = load_accumulated_client_visible_schemas(
                lifecycle_owner,
                auth_identity,
                toolset_hash,
            )

        return _build_manifest(
            registered_tools=mcp._tool_manager.list_tools(),
            scope_enforcement=_scope_enforcement,
            scope=scope,
            mode=mode,
            name_prefix=name_prefix,
            include_descriptions=include_descriptions,
            offset=offset,
            limit=limit,
            unavailable_tool_reasons=_unavailable_tool_reasons(),
            server_toolset_hash=toolset_hash,
            client_attestation=attestation,
            client_observation_status=observation_status,
            required_guard_tools=required_guard_tools,
            client_catalog_toolset_hash=validated_client_catalog_hash,
            include_schemas=include_schemas,
            client_visible_schemas=effective_client_visible_schemas,
            # effective_client_visible_schemas is either a per-call chunk
            # (already validated above) or a session-accumulated set that
            # legitimately exceeds the per-call cap; validate against the
            # accumulated cap so the final chunk does not fail.
            client_visible_schemas_max_bytes=MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES,
        )

    return _run_gateway(tool="tools_manifest", fn=_manifest)


async def _signal_tool_list_refresh(response: dict[str, Any]) -> None:
    """Best-effort protocol cue for clients whose external tool catalog may be stale.

    ``tools_manifest`` is deliberately kept callable through old catalogs.  On
    its first protocol call for one server lifecycle/toolset pair, tell the MCP
    client to refetch ``tools/list``.  A failed notification never changes the
    read-only manifest result and is not recorded as delivered, so a later call
    may retry.  Direct Python calls to ``gateway_tools_manifest`` stay purely
    synchronous and do not emit protocol traffic.
    """

    if response.get("ok") is not True:
        return
    result = response.get("result")
    if not isinstance(result, dict):
        return
    contract = result.get("operator_surface_contract")
    if not isinstance(contract, dict):
        return
    server_surface = contract.get("server_surface")
    toolset_hash = server_surface.get("toolset_hash") if isinstance(server_surface, dict) else None
    lifecycle_owner = _current_mcp_lifecycle_owner()
    session = _current_mcp_session()

    signal: dict[str, Any] = {
        "method": "notifications/tools/list_changed",
        "toolset_hash": toolset_hash,
        "status": "unavailable",
    }
    contract["catalog_refresh_signal"] = signal

    if lifecycle_owner is None or session is None or not isinstance(toolset_hash, str):
        signal["reason"] = "no_bound_mcp_lifecycle"
        return
    if tool_list_refresh_notification_sent(lifecycle_owner, toolset_hash):
        signal["status"] = "already_sent"
        return

    sender = getattr(session, "send_tool_list_changed", None)
    if not callable(sender):
        signal["reason"] = "session_notification_unsupported"
        return
    try:
        await sender()
    except Exception as exc:
        signal["status"] = "send_failed"
        signal["retryable"] = True
        signal["error_class"] = type(exc).__name__
        return

    record_tool_list_refresh_notification(lifecycle_owner, toolset_hash)
    signal["status"] = "sent"


@register_tool("tools_manifest")
async def _gateway_tools_manifest_protocol(
    scope: str | None = None,
    mode: str | None = None,
    name_prefix: str | None = None,
    include_descriptions: bool = True,
    offset: int = 0,
    limit: int | None = None,
    client_visible_tool_names: list[str] | None = None,
    client_visible_tool_names_complete: bool = False,
    required_guard_tool_names: list[str] | None = None,
    client_catalog_toolset_hash: str | None = None,
    include_schemas: bool = False,
    client_visible_schemas: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the server manifest and cue stale MCP clients to relist tools."""

    response = gateway_tools_manifest(
        scope=scope,
        mode=mode,
        name_prefix=name_prefix,
        include_descriptions=include_descriptions,
        offset=offset,
        limit=limit,
        client_visible_tool_names=client_visible_tool_names,
        client_visible_tool_names_complete=client_visible_tool_names_complete,
        required_guard_tool_names=required_guard_tool_names,
        client_catalog_toolset_hash=client_catalog_toolset_hash,
        include_schemas=include_schemas,
        client_visible_schemas=client_visible_schemas,
    )
    await _signal_tool_list_refresh(response)
    return response


# ── Main ─────────────────────────────────────────────────────────

# Import adapters and register their tools into the live FastMCP
# instance. Explicit register_all() (not import-time decorator side
# effects): server.py may be importlib.reloaded, and the adapters are
# cached in sys.modules, so import-time registration would miss a fresh
# FastMCP instance.
from examples.mcp_server.mcp_infra.adapters import (  # noqa: E402
    agent,
    catalog,
    context7,
    coordination_adapter,
    docker,
    gateway,
    postgres,
    release_guide,
    remote,
    service_probes,
    site_assets,
    site_media,
    supervisor,
    workflow_dispatch,
    workspace,
)

_get_workspace_registry = workspace._get_workspace_registry
gateway_workspace_file_write = workspace.gateway_workspace_file_write
gateway_workspace_file_edit = workspace.gateway_workspace_file_edit
gateway_workspace_apply_patch = workspace.gateway_workspace_apply_patch
gateway_workspace_apply_tree = workspace.gateway_workspace_apply_tree
gateway_workspace_preview_write = workspace.gateway_workspace_preview_write
gateway_workspace_preview_edit = workspace.gateway_workspace_preview_edit
gateway_workspace_preview_patch = workspace.gateway_workspace_preview_patch
gateway_workspace_verify = workspace.gateway_workspace_verify
gateway_todo_backlog_upsert = workspace.gateway_todo_backlog_upsert

coord_inbox = coordination_adapter.coord_inbox
coord_board = coordination_adapter.coord_board
coord_open = coordination_adapter.coord_open
coord_create = coordination_adapter.coord_create
coord_reply = coordination_adapter.coord_reply
coord_accept = coordination_adapter.coord_accept
coord_update = coordination_adapter.coord_update
coord_close = coordination_adapter.coord_close

gitea_get_repo = remote.gitea_get_repo
gitea_list_branches = remote.gitea_list_branches
gitea_list_commits = remote.gitea_list_commits
gitea_list_commit_statuses = remote.gitea_list_commit_statuses
gitea_get_file = remote.gitea_get_file
gitea_list_issues = remote.gitea_list_issues
gitea_get_issue = remote.gitea_get_issue
gitea_list_repo_labels = remote.gitea_list_repo_labels
gitea_list_issue_comments = remote.gitea_list_issue_comments
gitea_create_repo_label = remote.gitea_create_repo_label
gitea_add_issue_label = remote.gitea_add_issue_label
gitea_close_issue = remote.gitea_close_issue
gitea_reopen_issue = remote.gitea_reopen_issue
gitea_list_pull_requests = remote.gitea_list_pull_requests
gitea_get_pull_request = remote.gitea_get_pull_request
gitea_list_action_runs = remote.gitea_list_action_runs
gitea_list_action_run_artifacts = remote.gitea_list_action_run_artifacts
gitea_get_action_run = remote.gitea_get_action_run
gitea_rerun_action_run = remote.gitea_rerun_action_run
gitea_cancel_action_run = remote.gitea_cancel_action_run
gitea_create_branch_at_sha = remote.gitea_create_branch_at_sha
gitea_set_default_branch = remote.gitea_set_default_branch
gitea_get_branch_protection = remote.gitea_get_branch_protection
gitea_set_branch_protection = remote.gitea_set_branch_protection
gitea_delete_branch_protection = remote.gitea_delete_branch_protection
gitea_actions_secret_source_status = remote.gitea_actions_secret_source_status
gitea_provision_actions_secret = remote.gitea_provision_actions_secret
gitea_list_action_run_jobs = remote.gitea_list_action_run_jobs
gitea_list_action_jobs = remote.gitea_list_action_jobs
gitea_get_action_job_logs = remote.gitea_get_action_job_logs
gitea_list_workflows = remote.gitea_list_workflows
gitea_dispatch_workflow = workflow_dispatch.gitea_dispatch_workflow
gitea_workflow_dispatch_status = workflow_dispatch.gitea_workflow_dispatch_status
project_release_guide = release_guide.project_release_guide
github_get_repo = remote.github_get_repo
github_list_branches = remote.github_list_branches
github_list_commits = remote.github_list_commits
github_get_file = remote.github_get_file
github_list_issues = remote.github_list_issues
github_get_issue = remote.github_get_issue
github_list_pull_requests = remote.github_list_pull_requests
github_get_pull_request = remote.github_get_pull_request
gateway_write_agent_task = agent.gateway_write_agent_task
gateway_read_agent_status = agent.gateway_read_agent_status
gateway_read_agent_report = agent.gateway_read_agent_report
gateway_read_agent_diff = agent.gateway_read_agent_diff
gateway_read_agent_log = agent.gateway_read_agent_log
gateway_read_agent_artifact = agent.gateway_read_agent_artifact
gateway_agent_status = agent.gateway_agent_status
gateway_inspect_agent_task = agent.gateway_inspect_agent_task
gateway_list_agent_tasks = agent.gateway_list_agent_tasks
gateway_cancel_agent_task = agent.gateway_cancel_agent_task
gateway_archive_agent_task = agent.gateway_archive_agent_task
gateway_run_opencode = agent.gateway_run_opencode
gateway_run_agent = agent.gateway_run_agent

gateway_catalog = catalog.gateway_catalog
gateway_skill = catalog.gateway_skill

agent.register_all()
catalog.register_all()
context7.register_all()
coordination_adapter.register_all()
workspace.register_all()
site_assets.register_all()
site_media.register_all()
docker.register_all()
gateway.register_all()
remote.register_all()
workflow_dispatch.register_all()
release_guide.register_all()
service_probes.register_all()
from examples.mcp_server import probes  # noqa: E402

probes.register_all()
postgres.register_all()
supervisor.register_all()

_run_gateway = gateway._run_gateway
_split_lines = gateway._split_lines
gateway_health = gateway.gateway_health
gateway_project_list = gateway.gateway_project_list
gateway_scan_command = gateway.gateway_scan_command
gateway_simulate = gateway.gateway_simulate
gateway_scan_file = gateway.gateway_scan_file
gateway_project_scan_destructive = gateway.gateway_project_scan_destructive
gateway_explain_pattern = gateway.gateway_explain_pattern
gateway_list_sessions = gateway.gateway_list_sessions
gateway_session_health = gateway.gateway_session_health
gateway_execute_restricted = gateway.gateway_execute_restricted
gateway_execute_argv = gateway.gateway_execute_argv
gateway_execute_diagnostic = gateway.gateway_execute_diagnostic
gateway_apply_patch = gateway.gateway_apply_patch
gateway_job_status = gateway.gateway_job_status
gateway_job_result = gateway.gateway_job_result
gateway_wait_job = gateway.gateway_wait_job
gateway_job_wait = gateway.gateway_job_wait
gateway_repo_status = gateway.gateway_repo_status
gateway_working_directory = gateway.gateway_working_directory
gateway_info = gateway.gateway_info
gateway_git_status = gateway.gateway_git_status
gateway_recent_commits = gateway.gateway_recent_commits
gateway_git_diff_stat = gateway.gateway_git_diff_stat
gateway_show_changes = gateway.gateway_show_changes
gateway_git_add = gateway.gateway_git_add
gateway_git_set_gitlink = gateway.gateway_git_set_gitlink
gateway_git_commit = gateway.gateway_git_commit
gateway_git_push = gateway.gateway_git_push
gateway_run_tests = gateway.gateway_run_tests
gateway_run_lint = gateway.gateway_run_lint
gateway_run_compileall = gateway.gateway_run_compileall
gateway_read_file = gateway.gateway_read_file
gateway_search_text = gateway.gateway_search_text
gateway_find_files = gateway.gateway_find_files
gateway_list_files = gateway.gateway_list_files
gateway_tree = gateway.gateway_tree
gateway_list_tree = gateway.gateway_list_tree
gateway_git_diff = gateway.gateway_git_diff
gateway_git_diff_cached = gateway.gateway_git_diff_cached
gateway_show_file_diff = gateway.gateway_show_file_diff
gateway_run_pytest = gateway.gateway_run_pytest
gateway_run_ruff = gateway.gateway_run_ruff
gateway_run_mypy = gateway.gateway_run_mypy
gateway_remotes = gateway.gateway_remotes
gateway_current_branch = gateway.gateway_current_branch
gateway_commit_head = gateway.gateway_commit_head
gateway_read_handoff = gateway.gateway_read_handoff
gateway_write_handoff_plan = gateway.gateway_write_handoff_plan
gateway_show_handoff_status = gateway.gateway_show_handoff_status
gateway_self_test = gateway.gateway_self_test
gateway_latency_report = gateway.gateway_latency_report
gateway_diagnostics_latency = gateway.gateway_diagnostics_latency

resolve_library_id = context7.resolve_library_id
query_docs = context7.query_docs

postgres_health = postgres.postgres_health
postgres_list_schemas = postgres.postgres_list_schemas
postgres_list_tables = postgres.postgres_list_tables
postgres_describe_table = postgres.postgres_describe_table
postgres_select = postgres.postgres_select
postgres_vector_status = postgres.postgres_vector_status

docker_ps = docker.docker_ps
docker_images = docker.docker_images
docker_inspect = docker.docker_inspect
docker_network_ls = docker.docker_network_ls
docker_network_inspect = docker.docker_network_inspect
docker_logs = docker.docker_logs
docker_stats = docker.docker_stats
docker_compose_ps = docker.docker_compose_ps
docker_compose_services = docker.docker_compose_services
docker_compose_one_shot = docker.docker_compose_one_shot
docker_compose_logs = docker.docker_compose_logs
docker_stop = docker.docker_stop
docker_restart = docker.docker_restart
docker_compose_up = docker.docker_compose_up
docker_compose_restart = docker.docker_compose_restart
docker_compose_build = docker.docker_compose_build
docker_rm = docker.docker_rm
docker_compose_down = docker.docker_compose_down
docker_prune = docker.docker_prune
docker_exec = docker.docker_exec
docker_run = docker.docker_run
docker_rmi = docker.docker_rmi
docker_volume_rm = docker.docker_volume_rm
docker_deploy_contract = docker.docker_deploy_contract
docker_recover_deployment = docker.docker_recover_deployment
docker_recovery_catalog = docker.docker_recovery_catalog
confirm_operation = docker.confirm_operation
docker_pending_actions = docker.docker_pending_actions
_CONFIRM_HANDLERS = docker._CONFIRM_HANDLERS
_confirmation_response = docker._confirmation_response
_get_token_scopes = docker._get_token_scopes
_docker_start_impl = docker._docker_start_impl
_docker_stop_impl = docker._docker_stop_impl
_docker_restart_impl = docker._docker_restart_impl
_docker_rm_impl = docker._docker_rm_impl
_docker_compose_down_impl = docker._docker_compose_down_impl
_docker_prune_impl = docker._docker_prune_impl
_docker_exec_impl = docker._docker_exec_impl
_docker_run_impl = docker._docker_run_impl
_docker_compose_up_impl = docker._docker_compose_up_impl
_docker_compose_one_shot_impl = docker._docker_compose_one_shot_impl
_docker_compose_restart_impl = docker._docker_compose_restart_impl
_docker_compose_build_impl = docker._docker_compose_build_impl
_docker_rmi_impl = docker._docker_rmi_impl
_docker_volume_rm_impl = docker._docker_volume_rm_impl
_docker_deploy_contract_impl = docker._docker_deploy_contract_impl

if __name__ == "__main__":
    prepare_oauth_token_store()
    # Clear any pending registry crash-recovery journals left by a previous
    # process so registry writes are not blocked until manual recovery.
    # recover_registry_journals_at_startup() already logs and swallows its
    # own failures; this guard only keeps an unexpected error in the
    # startup path from preventing the server from starting.
    try:
        supervisor.recover_registry_journals_at_startup()
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "Startup registry journal recovery raised unexpectedly; continuing"
        )
    mcp.run()
