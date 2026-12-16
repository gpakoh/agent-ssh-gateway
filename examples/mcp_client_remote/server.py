"""Remote Streamable HTTP MCP server for ChatGPT Developer Mode.

Architecture:
  public :8788  →  OAuthProxyMiddleware  →  reverse proxy  →  internal MCP :8789

Auth modes (MCP_AUTH_MODE env var):
  oauth  — only Bearer token (default, mcp_token rejected)
  token  — legacy ?mcp_token= query param (rollback only)

OAuth paths (/.well-known/, /oauth/) are always public to enable
the OAuth authorization flow.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import secrets
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, cast

EXAMPLES_DIR = Path(__file__).resolve().parents[1]
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent / ".env")
load_dotenv(MCP_SERVER_DIR / ".env", override=False)

import anyio  # noqa: E402
import httpx  # noqa: E402
import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import (  # noqa: E402
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))

from starlette.routing import Route  # noqa: E402
from tool_modes import is_mcp_client_safe_mode  # noqa: E402
from tool_scopes import (  # noqa: E402
    MAIL_TOKEN_PREFIX,
    check_fleet_route,
    extract_tool_from_body,
    get_profile_scopes,
    get_required_scopes,
    has_required_scope,
)

from examples.mcp_server.mail_http import (  # noqa: E402
    MAIL_PREFIX,
    MailRouteBoundary,
    is_mail_namespace,
)
from examples.mcp_server.mail_runtime import configured_mail_runtime  # noqa: E402

_spec = importlib.util.spec_from_file_location("mcp_server_module", MCP_SERVER_DIR / "server.py")
assert _spec is not None, f"Could not find spec for {MCP_SERVER_DIR / 'server.py'}"
_mcp_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mcp_mod)
mcp = _mcp_mod.mcp

MCP_PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", "").rstrip("/")
prov = getattr(_mcp_mod, "_auth_provider", None)
if prov is not None and MCP_PUBLIC_URL:
    prov.public_base_url = MCP_PUBLIC_URL

MCP_INTERNAL_HOST = os.environ.get("MCP_INTERNAL_HOST", "127.0.0.1")
MCP_INTERNAL_PORT = int(os.environ.get("MCP_INTERNAL_PORT", "8789"))
MCP_INTERNAL_URL = f"http://{MCP_INTERNAL_HOST}:{MCP_INTERNAL_PORT}"

logger = logging.getLogger("mcp_client_remote")

MCP_AUTH_MODE = os.environ.get("MCP_AUTH_MODE", "oauth").strip().lower()
if MCP_AUTH_MODE not in ("token", "oauth"):
    raise ValueError(f"Invalid MCP_AUTH_MODE={MCP_AUTH_MODE!r}; expected one of ('token', 'oauth')")

MCP_PUBLIC_TOKEN = os.environ.get("MCP_PUBLIC_TOKEN", "")

MCP_SCOPE_ENFORCEMENT = os.environ.get("MCP_SCOPE_ENFORCEMENT", "enforce").strip().lower()
if MCP_SCOPE_ENFORCEMENT not in ("off", "audit", "enforce"):
    raise ValueError(
        f"Invalid MCP_SCOPE_ENFORCEMENT={MCP_SCOPE_ENFORCEMENT!r}; expected off|audit|enforce"
    )

MCP_DEFAULT_ACCESS_PROFILE = (
    os.environ.get("MCP_ACCESS_PROFILE")
    or os.environ.get("MCP_DEFAULT_ACCESS_PROFILE")
    or "operator"
)
# Fail fast on a typo'd profile at startup rather than at first request --
# get_profile_scopes() itself raises for an unknown profile (no more
# silent fallback to "operator"), so this would otherwise only surface
# the first time _get_token_scopes() resolved MCP_PUBLIC_TOKEN.
get_profile_scopes(MCP_DEFAULT_ACCESS_PROFILE)
MCP_CLIENT_SAFE_MODE = is_mcp_client_safe_mode()

MCP_AUTHORIZE_PASSWORD = os.environ.get("MCP_AUTHORIZE_PASSWORD", "")

OAUTH_PUBLIC_PREFIXES = (
    "/.well-known/",
    "/oauth/",
)
# Advertised as bare top-level endpoints in openid_configuration()'s
# authorization_endpoint/token_endpoint/registration_endpoint (see below),
# in addition to their /oauth/-nested forms -- both must stay public.
OAUTH_PUBLIC_EXACT_OR_NESTED = (
    "/authorize",
    "/token",
    "/register",
    "/health",
)

# --- Shared upstream AsyncClient (reusable-pool corrective) ----------------
# Keep the active pool bounded while covering the two-hop MCP concurrency envelope.
# max_connections=100 is verified with 80 simultaneously held real streams; keepalive
# stays separately bounded at 10 because idle retention is not active-stream capacity.
_UPSTREAM_MAX_CONNECTIONS = 100
_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS = 10
_UPSTREAM_CLIENT: httpx.AsyncClient | None = None


def _make_upstream_client(timeout: float | httpx.Timeout) -> httpx.AsyncClient:
    """Return the process-shared upstream client.

    Kept a plain sync getter so the per-request timeout is applied on each
    ``send``/``request`` hop (see ``_proxy_upstream``), not baked into a
    fresh client. The client is created once at lifespan startup and reused
    for every upstream hop; it is never closed per-request.
    """
    client = _UPSTREAM_CLIENT
    if client is None:
        raise RuntimeError("shared upstream client not initialized (lifespan startup missing)")
    return client


async def _startup_upstream_client() -> None:
    """Create the shared upstream client once (idempotent)."""
    global _UPSTREAM_CLIENT  # noqa: PLW0603
    if _UPSTREAM_CLIENT is not None:
        return
    _UPSTREAM_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, write=30.0, pool=10.0, read=5.0),
        limits=httpx.Limits(
            max_connections=_UPSTREAM_MAX_CONNECTIONS,
            max_keepalive_connections=_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
        ),
        trust_env=False,
    )
    logger.info(
        "Created shared upstream AsyncClient (max_connections=%d)",
        _UPSTREAM_MAX_CONNECTIONS,
    )


async def _shutdown_upstream_client() -> None:
    """Gracefully close the shared upstream client."""
    global _UPSTREAM_CLIENT  # noqa: PLW0603
    if _UPSTREAM_CLIENT is not None:
        await _UPSTREAM_CLIENT.aclose()
        _UPSTREAM_CLIENT = None
        logger.info("Closed shared upstream AsyncClient")


_PROCESS_SHUTDOWN_TIMEOUT_ENV: str = "MCP_PROCESS_SHUTDOWN_TIMEOUT"
_PROCESS_SHUTDOWN_TIMEOUT_DEFAULT: float = 10.0


def _process_shutdown_timeout() -> float:
    """Bounded deadline for one process-shutdown cleanup step (seconds).

    A FleetRuntime close blocked on an executor worker thread cannot be
    interrupted by asyncio cancellation (see fleet_runtime.close). Without a
    deadline the proxy lifespan would hang forever during process shutdown.
    Env-tunable for operators; tests override it to keep hangs fast.
    """
    raw = os.environ.get(_PROCESS_SHUTDOWN_TIMEOUT_ENV, "").strip()
    if not raw:
        return _PROCESS_SHUTDOWN_TIMEOUT_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{_PROCESS_SHUTDOWN_TIMEOUT_ENV} must be a number") from None
    if value <= 0:
        raise ValueError(f"{_PROCESS_SHUTDOWN_TIMEOUT_ENV} must be positive")
    return value


async def _shutdown_process_resources() -> None:
    """Close process-owned resources in deliberate dependency order.

    Each step is bounded so a never-returning close cannot hold process
    shutdown open forever; an overdue step is logged and abandoned rather
    than blocking the event loop. Dependency order is preserved for the steps
    that do complete.
    """
    deadline = _process_shutdown_timeout()
    try:
        # FleetRuntime may marshal onto the internal FastMCP owner loop and
        # must finish joining its watchers/executor before the public process
        # drops the shared upstream client.
        try:
            await asyncio.wait_for(_mcp_mod.close_fleet_runtime(), timeout=deadline)
        except TimeoutError:
            logger.warning(
                "close_fleet_runtime exceeded %.1fs bounded shutdown deadline; "
                "abandoning FleetRuntime close instead of hanging process shutdown",
                deadline,
            )
    finally:
        try:
            await asyncio.wait_for(_shutdown_upstream_client(), timeout=deadline)
        except TimeoutError:
            logger.warning(
                "upstream client close exceeded %.1fs bounded shutdown deadline; "
                "abandoning upstream aclose instead of hanging process shutdown",
                deadline,
            )


async def _finish_shutdown_despite_cancellation() -> None:
    """Defer AnyIO-scope and raw-task cancellation until cleanup finishes."""
    # Starlette/AnyIO shutdown may enter this function inside an already-
    # cancelled CancelScope. Raw asyncio.Task.cancel() is a separate channel.
    # Shield both: create the cleanup task inside an AnyIO shield so inherited
    # cancel-scope state cannot abort its checkpoints, and use asyncio.shield so
    # cancelling the lifespan task itself does not propagate into cleanup.
    with anyio.CancelScope(shield=True):
        cleanup_task = asyncio.create_task(_shutdown_process_resources())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # _shutdown_process_resources is internally bounded, so joining it
            # here cannot hang even under a second, unrelated cancellation.
            await cleanup_task
            raise


@asynccontextmanager
async def _lifespan(app: Starlette) -> AsyncIterator[dict[str, Any]]:
    """Own process-global MCP resources for the public Starlette process.

    FastMCP ServerSession lifespans are transport-scoped and must never close
    FleetRuntime. The outer process lifespan is the single shutdown owner.
    Shutdown first joins FleetRuntime background coordination on its owning
    event loop, then closes the shared upstream HTTP pool from #117.
    """
    await _startup_upstream_client()
    try:
        yield {}
    finally:
        await _finish_shutdown_despite_cancellation()


def _is_oauth_public_path(path: str) -> bool:
    """OAuth endpoints don't require mcp_token or Bearer.

    Boundary-aware on purpose: a bare `path.startswith(("/authorize",
    "/token", "/register", "/health"))` would silently treat any future
    route merely starting with one of those substrings (e.g.
    /authorized_keys, /tokens-export, /registered-hosts,
    /health-debug-internal) as public too, with no way to notice until it
    ships. Each of these must match exactly or be followed by "/".
    """
    if path.startswith(OAUTH_PUBLIC_PREFIXES):
        return True
    return any(path == p or path.startswith(p + "/") for p in OAUTH_PUBLIC_EXACT_OR_NESTED)


class OAuthProxyMiddleware(BaseHTTPMiddleware):
    """Require Bearer token or mcp_token (token mode only).

    mode=oauth: only Bearer (default, mcp_token rejected)
    mode=token: Bearer or ?mcp_token= with MCP_PUBLIC_TOKEN (rollback)
    """

    async def dispatch(self, request: Request, call_next: Callable):
        path = request.url.path

        # The reserved mail namespace is always handled locally by the
        # dedicated boundary (404 while disabled). Never substitute a
        # shared bearer/query credential or forward to the general proxy.
        if is_mail_namespace(path):
            return await call_next(request)

        # OAuth public paths — always pass through
        if _is_oauth_public_path(path):
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        mcp_token = request.query_params.get("mcp_token", "")
        has_bearer = auth_header.startswith("Bearer ")
        has_mcp_token = bool(mcp_token)

        # Reserved mail credentials must never use the generic proxy,
        # even when the scope resolver is unavailable or legacy mode is on.
        if (
            auth_header.removeprefix("Bearer ").startswith(MAIL_TOKEN_PREFIX)
            or mcp_token.startswith(MAIL_TOKEN_PREFIX)
        ):
            return JSONResponse({"error": "mail_scope_denied"}, status_code=403)

        if MCP_AUTH_MODE == "oauth":
            if has_bearer:
                logger.info(f"AUTH OK path={path}")
                request.state.auth_token = auth_header.removeprefix("Bearer ")
                return await call_next(request)
            if has_mcp_token:
                logger.warning(f"AUTH REJECT mcp_token path={path}")
                return JSONResponse(
                    {"error": "mcp_token is not accepted in oauth mode"},
                    status_code=401,
                    headers={"WWW-Authenticate": f'Bearer realm="mcp", resource="{MCP_PUBLIC_URL}/"'},
                )
            logger.warning(f"AUTH REJECT no_bearer path={path} method={request.method}")
            return JSONResponse(
                {"error": "Missing Authorization: Bearer header"},
                status_code=401,
                headers={"WWW-Authenticate": f'Bearer realm="mcp", resource="{MCP_PUBLIC_URL}/"'},
            )

        # token mode: Bearer or mcp_token query param
        if has_bearer:
            token = auth_header.removeprefix("Bearer ")
            if token == MCP_PUBLIC_TOKEN:
                request.state.auth_token = token
                return await call_next(request)
            return JSONResponse(
                {"error": "invalid Bearer token"},
                status_code=403,
            )
        if has_mcp_token:
            if mcp_token == MCP_PUBLIC_TOKEN:
                request.state.auth_token = mcp_token
                return await call_next(request)
            return JSONResponse(
                {"error": "invalid mcp_token"},
                status_code=403,
            )
        return JSONResponse(
            {"error": "Missing Authorization header or mcp_token"},
            status_code=401,
        )


def _default_access_profile() -> str:
    """Return the effective default access profile.

    Safe mode (MCP_CLIENT_SAFE_MODE=true) forces the ``mcp_client_safe``
    profile, so a misconfigured MCP_ACCESS_PROFILE can never widen the
    default token's scopes beyond the safe bundle.
    """
    if MCP_CLIENT_SAFE_MODE:
        return "mcp_client_safe"
    return MCP_DEFAULT_ACCESS_PROFILE


async def _get_token_scopes(auth_token: str | None) -> list[str]:
    """Resolve token scopes from auth provider or fallback profile."""
    if not auth_token:
        return []

    try:
        prov = getattr(_mcp_mod, "_auth_provider", None)
        if prov and hasattr(prov, "load_access_token"):
            token_info = await prov.load_access_token(auth_token)
            if token_info:
                return getattr(token_info, "scopes", [])
    except Exception:
        pass

    # The shared default token (token mode) resolves to the configured
    # default access profile; any other unknown token stays fail-closed.
    if MCP_PUBLIC_TOKEN and auth_token == MCP_PUBLIC_TOKEN:
        return list(get_profile_scopes(_default_access_profile()))
    return []


async def _check_tool_scope(request: Request, path: str, body: bytes) -> JSONResponse | None:
    """Check scope enforcement for a request. Returns blocking response or None."""
    auth_token = getattr(request.state, "auth_token", None)
    token_scopes = await _get_token_scopes(auth_token)

    # Reserved mail credentials are not yet exposed to any forwarded route.
    # This boundary must run before the optional global scope policy, and
    # must not depend on parsing a tools/call body (batch, malformed, SSE
    # and future fleet paths must not bypass it).
    if any(scope.startswith("mcp:mail:") for scope in token_scopes):
        return JSONResponse({"error": "mail_scope_denied"}, status_code=403)

    if MCP_SCOPE_ENFORCEMENT == "off":
        return None

    # Fleet route check
    allowed, scope = check_fleet_route(path, token_scopes)
    if not allowed:
        msg = f"SCOPE_DENIED fleet_route={path} required={scope} token_scopes={token_scopes}"
        print(msg, file=sys.stderr)
        if MCP_SCOPE_ENFORCEMENT == "enforce":
            return JSONResponse(
                {"error": "insufficient_scope", "required_scope": scope},
                status_code=403,
            )
        return None

    # Tool-level check (JSON-RPC tools/call)
    tool_name = extract_tool_from_body(body)
    if not tool_name:
        return None

    required = get_required_scopes(tool_name)
    if has_required_scope(token_scopes, tool_name):
        if MCP_SCOPE_ENFORCEMENT == "audit":
            print(
                f"SCOPE_ALLOWED tool={tool_name} required={required} token_scopes={token_scopes}",
                file=sys.stderr,
            )
        return None

    # Denied
    msg = f"SCOPE_DENIED tool={tool_name} required={required} token_scopes={token_scopes}"
    print(msg, file=sys.stderr)

    if MCP_SCOPE_ENFORCEMENT == "enforce":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32000,
                    "message": f"insufficient_scope: requires one of {required}",
                },
            },
            status_code=403,
        )

    return None


# The black-box /register client has a hard 20s stage deadline. A proxy
# request waiting for upstream headers for 300s outlives that caller and
# keeps an HTTPX pool slot in use after the client has already failed.
# Reserve a few seconds for downstream response handling and diagnostics.
_DCR_UPSTREAM_WALL_CLOCK_SECONDS = 17.0


def _mcp_proxy_timeout(method: str, target_path: str) -> httpx.Timeout:
    """Per-hop timeout matrix (BLOCKING REVIEW GATE).

    MCP streamable HTTP carries its response as a server-sent event stream
    even for POST tool-call replies: the body stays open (heartbeat pings),
    so a buffered read would block forever. Only the two MCP streamable hops
    (GET /mcp and POST /mcp) get an unbounded read (read=None) with finite
    connect/write/pool so a dead upstream cannot wedge a worker forever.

    DELETE /mcp terminates a session and must stay bounded (finite read) --
    it is not given an unbounded read without separate proof. Non-MCP routes
    (GET/POST/DELETE on any other path) also keep the finite timeout contract
    that the original bounded path used (300s).

    Note: timeout selection happens at request-build time from the request
    method + normalized path. A POST whose upstream replies with plain JSON
    instead of SSE still rides the read=None hop (it simply returns fast); the
    unbounded read only matters if that response were to stream.
    """
    if method in ("GET", "POST") and target_path == "/mcp":
        return httpx.Timeout(connect=10.0, write=30.0, pool=10.0, read=None)
    if method == "POST" and target_path == "/register":
        return httpx.Timeout(
            connect=10.0,
            write=10.0,
            pool=10.0,
            read=_DCR_UPSTREAM_WALL_CLOCK_SECONDS,
        )
    return httpx.Timeout(connect=10.0, write=30.0, pool=10.0, read=300.0)


async def _proxy_upstream(
    request: Request,
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    target_path: str,
    dcr_trace_id: str | None = None,
    dcr_started: float = 0.0,
) -> tuple[httpx.AsyncClient, httpx.Response] | None:
    """Send the request upstream (streaming for GET/POST MCP hops).

    MCP streamable HTTP is SSE even for tool calls/POST: the response body is
    a stream of server-sent events that stays open (heartbeat pings), so it
    can never be buffered with a blocking read. We always use stream=True so
    the upstream status/headers arrive first and event chunks are forwarded
    downstream as they arrive. The per-request timeout (method/path-aware --
    see ``_mcp_proxy_timeout``) is attached to the Request via build_request
    (httpx's AsyncClient.send() takes no `timeout` kwarg but honors the one on
    the Request). Returns None on a pre-header RequestError (caller must build
    the 502 response).
    """
    client = _make_upstream_client(_mcp_proxy_timeout(request.method, target_path))
    per_request_timeout = _mcp_proxy_timeout(request.method, target_path)
    try:
        req = client.build_request(
            method=request.method,
            url=url,
            content=body,
            headers=headers,
            timeout=per_request_timeout,
        )
        if dcr_trace_id is not None and isinstance(req, httpx.Request):
            async def trace_httpcore(event: str, _info: dict[str, Any]) -> None:
                phase = _DCR_HTTP_TRACE_EVENTS.get(event)
                if phase is not None:
                    _log_dcr_http_phase(dcr_trace_id, phase, dcr_started)

            # A request-local hook does not modify the shared AsyncClient or
            # its finite /register timeout. A fake Request has no transport.
            req.extensions["trace"] = trace_httpcore
        if request.method == "POST" and target_path == "/register":
            # Per-socket timeouts restart on each connect/write/read operation.
            # Bound their combined wall-clock time: stalled second DCR requests
            # must not retain a pooled connection after the 20s caller exits.
            async with asyncio.timeout(_DCR_UPSTREAM_WALL_CLOCK_SECONDS):
                resp = await client.send(req, stream=True)
        else:
            resp = await client.send(req, stream=True)
    except TimeoutError:
        if dcr_trace_id is not None:
            _log_dcr_http_phase(dcr_trace_id, "transport_error", dcr_started)
        return None
    except asyncio.CancelledError:
        if dcr_trace_id is not None:
            _log_dcr_http_phase(dcr_trace_id, "cancelled", dcr_started)
        raise
    except httpx.RequestError:
        if dcr_trace_id is not None:
            _log_dcr_http_phase(dcr_trace_id, "transport_error", dcr_started)
        return None
    return client, resp


_DCR_HTTP_TRACE_EVENTS = {
    # httpx/httpcore transport trace events: only names enter the output.
    # The callback's info mapping may hold credentials, headers and sockets.
    "connection.connect_tcp.started": "tcp_start",
    "connection.connect_tcp.complete": "tcp_done",
    "connection.connect_tcp.failed": "tcp_error",
    "http11.send_request_headers.complete": "req_headers_done",
    "http11.send_request_body.complete": "req_body_done",
    "http11.receive_response_headers.started": "resp_headers_wait",
    "http11.receive_response_headers.complete": "resp_headers_done",
    "http11.receive_response_headers.failed": "resp_headers_error",
}
_DCR_HTTP_TRACE_PHASES = frozenset(_DCR_HTTP_TRACE_EVENTS.values()) | {
    "transport_error", "cancelled",
}


def _log_dcr_http_phase(trace_id: str, phase: str, started_at: float) -> None:
    """Emit bounded internal transport timing with the same DCR proxy ID."""
    if phase not in _DCR_HTTP_TRACE_PHASES:
        raise ValueError("unknown DCR HTTP transport phase")
    if len(trace_id) != 12 or any(ch not in "0123456789abcdef" for ch in trace_id):
        raise ValueError("invalid DCR HTTP trace identifier")
    elapsed_ms = min(9_999_999, max(0, int((time.monotonic() - started_at) * 1000)))
    print(
        f"DCR_HTTP_TRACE id={trace_id} phase={phase} elapsed_ms={elapsed_ms}",
        file=sys.stderr,
        flush=True,
    )


def _log_proxy_path_only(request: Request, resp: httpx.Response) -> None:
    # Log the path only, never `url` -- in token rollback mode `url`
    # carries the full query string, including a live ?mcp_token=
    # secret verbatim, straight into the application log at INFO.
    logger.info(f"PROXY {request.method} {request.url.path} -> {resp.status_code}")


async def _proxy_stream_body(
    resp: httpx.Response,
    client: httpx.AsyncClient,
):
    """Stream upstream body chunks downstream.

    The generator's finally closes only the upstream httpx.Response; the
    shared AsyncClient is closed once during lifespan shutdown.
    """
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    finally:
        await resp.aclose()


async def _proxy_401(request: Request, resp: httpx.Response, client: httpx.AsyncClient) -> Response:
    """Build a bounded 401 pass-through and release the upstream response.

    Reads the upstream 401 body, returns a plain Response (NOT streaming) so
    the caller's return annotation must reflect both branches. Never logs the
    body: a raw OAuth 401 payload can embed credentials/token details. The
    upstream response is closed here; the shared client is closed at shutdown.
    """
    try:
        resp_body = await resp.aread()
        return Response(
            content=resp_body,
            status_code=resp.status_code,
            headers=dict(resp.headers),
        )
    finally:
        await resp.aclose()
        logger.warning(f"PROXY 401 method={request.method} path={request.url.path}")


_DCR_PROXY_PHASES = frozenset({
    "received", "body_read", "upstream_send", "upstream_headers", "upstream_error"
})


def _log_dcr_proxy_phase(trace_id: str, phase: str, started_at: float) -> None:
    """Emit fixed, credential-free DCR phases to the container's stderr.

    The application logger may inherit WARNING in the Uvicorn process;
    an INFO-only trace is silently suppressed unless a test configures caplog.
    Direct, flushed stderr keeps evidence available on a hung registration.
    """
    if phase not in _DCR_PROXY_PHASES:
        raise ValueError("unknown DCR transport phase")
    if len(trace_id) != 12 or any(ch not in "0123456789abcdef" for ch in trace_id):
        raise ValueError("invalid DCR trace identifier")
    elapsed_ms = min(9_999_999, max(0, int((time.monotonic() - started_at) * 1000)))
    print(
        f"DCR_TRACE id={trace_id} phase={phase} elapsed_ms={elapsed_ms}",
        file=sys.stderr,
        flush=True,
    )


async def proxy_request(request: Request) -> StreamingResponse | JSONResponse | Response:
    """Proxy an HTTP request to the internal MCP server."""
    target_path = request.url.path
    if target_path == "/":
        target_path = "/mcp"
    dcr_trace = secrets.token_hex(6) if request.method == "POST" and target_path == "/register" else None
    dcr_started = time.monotonic() if dcr_trace else 0.0
    if dcr_trace:
        _log_dcr_proxy_phase(dcr_trace, "received", dcr_started)
    url = f"{MCP_INTERNAL_URL}{target_path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    body = await request.body()
    if dcr_trace:
        _log_dcr_proxy_phase(dcr_trace, "body_read", dcr_started)
    headers = dict(request.headers)
    headers.pop("host", None)

    auth_token = getattr(request.state, "auth_token", None)

    # Scope check
    scope_block = await _check_tool_scope(request, request.url.path, body)
    if scope_block is not None:
        return scope_block

    if auth_token and "authorization" not in {k.lower() for k in headers}:
        headers["Authorization"] = f"Bearer {auth_token}"

    if dcr_trace:
        _log_dcr_proxy_phase(dcr_trace, "upstream_send", dcr_started)
    upstream = await _proxy_upstream(
        request, url, body, headers, target_path=target_path,
        dcr_trace_id=dcr_trace, dcr_started=dcr_started,
    )
    if upstream is None:
        if dcr_trace:
            _log_dcr_proxy_phase(dcr_trace, "upstream_error", dcr_started)
        return JSONResponse(
            {"error": "Upstream unreachable: transport error"},
            status_code=502,
        )
    client, resp = upstream
    if dcr_trace:
        _log_dcr_proxy_phase(dcr_trace, "upstream_headers", dcr_started)

    _log_proxy_path_only(request, resp)

    if resp.status_code == 401:
        return await _proxy_401(request, resp, client)

    return StreamingResponse(
        content=_proxy_stream_body(resp, client),
        status_code=resp.status_code,
        headers=dict(resp.headers),
    )


CONSENT_HTML = """<!DOCTYPE html>
<html lang="ru">
<head><meta charset="utf-8"><title>Authorization — MCP Gateway</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #0f1117; color: #e1e4e8; display: flex; align-items: center;
         justify-content: center; min-height: 100vh; margin: 0; }}
  .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 12px;
          padding: 40px; max-width: 440px; width: 100%; margin: 20px; }}
  h1 {{ font-size: 22px; margin-bottom: 8px; }}
  p {{ color: #8b949e; font-size: 14px; margin-bottom: 24px; line-height: 1.5; }}
  label {{ display: block; font-size: 13px; font-weight: 500; margin-bottom: 6px; color: #c9d1d9; }}
  input[type=password] {{ width: 100%; padding: 10px 12px; background: #0d1117;
         border: 1px solid #30363d; border-radius: 8px; color: #e1e4e8; font-size: 15px;
         outline: none; transition: border-color .2s; }}
  input[type=password]:focus {{ border-color: #58a6ff; }}
  .error {{ color: #f85149; font-size: 13px; margin-top: 12px; display: none; }}
  .error.visible {{ display: block; }}
  .scope-list {{ list-style: none; background: #0d1117; border: 1px solid #30363d;
                 border-radius: 8px; padding: 10px 14px; margin-bottom: 20px;
                 font-family: ui-monospace, monospace; font-size: 13px; color: #c9d1d9; }}
  .scope-list li {{ padding: 2px 0; }}
  button {{ width: 100%; padding: 10px; margin-top: 20px; background: #238636;
           border: none; border-radius: 8px; color: #fff; font-size: 15px; font-weight: 500;
           cursor: pointer; transition: background .2s; }}
  button:hover {{ background: #2ea043; }}
  button:disabled {{ opacity: .6; cursor: not-allowed; }}
</style></head>
<body>
<div class="card">
  <h1>Authorize MCP Gateway</h1>
  <p>Enter the authorization password to connect this MCP server to ChatGPT.</p>
  <label>Requested access:</label>
  <ul class="scope-list">{scope_list}</ul>
  <form method="post" id="auth-form">
    <input type="hidden" name="client_id" value="{client_id}">
    <input type="hidden" name="redirect_uri" value="{redirect_uri}">
    <input type="hidden" name="scope" value="{scope}">
    <input type="hidden" name="state" value="{state}">
    <input type="hidden" name="code_challenge" value="{code_challenge}">
    <input type="hidden" name="resource" value="{resource}">
    <label for="password">Authorization Password</label>
    <input type="password" id="password" name="password"
           placeholder="Enter password" autofocus required>
    <div class="error" id="error-msg">{error}</div>
    <button type="submit" id="submit-btn">Authorize</button>
  </form>
</div>
<script>
  const err = document.getElementById('error-msg');
  if (err.textContent.trim()) err.classList.add('visible');
  document.getElementById('auth-form').addEventListener('submit', function() {{
    document.getElementById('submit-btn').disabled = true;
    document.getElementById('submit-btn').textContent = 'Authorizing…';
  }});
</script>
</body>
</html>"""


async def consent_handler(request: Request):
    import html as html_lib
    from urllib.parse import urlencode, urlparse, urlunparse

    if request.method == "GET":
        # Reflected XSS: these come straight from attacker-controlled query
        # params on a public, unauthenticated endpoint (/oauth/consent is
        # always public — see OAUTH_PUBLIC_PREFIXES) and used to go straight
        # into CONSENT_HTML.format() unescaped. `error` in particular renders
        # in a plain text context (<div id="error-msg">{error}</div>), so
        # e.g. ?error=<script>...</script> executed verbatim in the victim's
        # browser on the real consent page they'd see while authorizing a
        # real MCP client — a crafted link could exfiltrate the password
        # they type into this exact form. html.escape() everything that
        # goes into the template, not just the ones that looked risky.
        client_id = html_lib.escape(request.query_params.get("client_id", ""))
        redirect_uri = html_lib.escape(request.query_params.get("redirect_uri", ""))
        raw_scope = request.query_params.get("scope", "mcp:read mcp:project")
        scope = html_lib.escape(raw_scope)
        # The operator authorizing this client previously never saw which
        # scopes it was requesting -- the scope value only traveled inside
        # a hidden form field. mcp:execute/mcp:admin/etc. are all valid
        # requestable scopes; render each one visibly so "Authorize" isn't
        # a blind click.
        scope_list = "".join(
            f"<li>{html_lib.escape(s)}</li>" for s in raw_scope.split() if s
        ) or "<li>(none)</li>"
        state = html_lib.escape(request.query_params.get("state", ""))
        code_challenge = html_lib.escape(request.query_params.get("code_challenge", ""))
        resource = html_lib.escape(request.query_params.get("resource", ""))
        error = html_lib.escape(request.query_params.get("error", ""))
        page_html = CONSENT_HTML.format(
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            scope_list=scope_list,
            state=state,
            code_challenge=code_challenge,
            resource=resource,
            error=error,
        )
        return HTMLResponse(page_html, status_code=200)

    form = await request.form()
    password = cast(str, form.get("password", ""))
    client_id = cast(str, form.get("client_id", ""))
    redirect_uri = cast(str, form.get("redirect_uri", ""))
    scope_str: str = str(form.get("scope", "mcp:read mcp:project"))
    state = cast(str, form.get("state", ""))
    code_challenge = cast(str, form.get("code_challenge", ""))
    resource = cast(str, form.get("resource", ""))

    if not password or not secrets.compare_digest(str(password), MCP_AUTHORIZE_PASSWORD):
        from urllib.parse import urlencode

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope_str,
            "state": state,
            "code_challenge": code_challenge,
            "resource": resource,
            "error": "Invalid password. Try again.",
        }
        return RedirectResponse(url="/oauth/consent?" + urlencode(params), status_code=303)

    from examples.mcp_server.oauth_provider import _parse_scopes

    prov = getattr(_mcp_mod, "_auth_provider", None)
    if not prov:
        return JSONResponse({"error": "OAuth provider not available"}, status_code=500)

    scopes = _parse_scopes(scope_str)
    try:
        result = prov.create_authorization_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            state=state,
            scopes=scopes,
        )
    except ValueError as exc:
        from urllib.parse import urlencode

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope_str,
            "state": state,
            "code_challenge": code_challenge,
            "resource": resource,
            "error": f"Requested scopes not allowed: {exc}",
        }
        return RedirectResponse(url="/oauth/consent?" + urlencode(params), status_code=303)
    parsed = urlparse(redirect_uri)
    qs = {}
    if parsed.query:
        for part in parsed.query.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                qs[k] = v
    qs["code"] = result["code"]
    qs["state"] = state
    return RedirectResponse(url=urlunparse(parsed._replace(query=urlencode(qs))), status_code=303)


async def openid_configuration(request: Request) -> JSONResponse:
    """Return minimal OpenID Connect discovery metadata."""
    base = MCP_PUBLIC_URL.rstrip("/")
    scopes = getattr(_mcp_mod, "SUPPORTED_SCOPES", None)
    if scopes is None:
        scopes = [
            "mcp:read", "mcp:project", "mcp:handoff", "mcp:agent-run",
            "mcp:execute", "mcp:repo", "mcp:docker", "mcp:docker:admin",
            "mcp:postgres", "mcp:docs", "mcp:admin",
        ]
    return JSONResponse({
        "issuer": f"{base}/",
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "registration_endpoint": f"{base}/register",
        "scopes_supported": scopes,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
        "code_challenge_methods_supported": ["S256"],
    })


def create_proxy_app(
    *, mail_app: Starlette | None = None,
    mail_runtime_factory: Callable[[], AbstractAsyncContextManager[Starlette]] | None = None,
) -> Starlette:
    """Create the proxy with a reserved, opt-in mail-only namespace.

    Default production construction does not supply a mail app. A qualified
    runtime must explicitly supply it; token-mode rollback cannot mount it.
    """
    if (mail_app is not None or mail_runtime_factory is not None) and MCP_AUTH_MODE != "oauth":
        raise ValueError("Mail requires OAuth transport")
    mail_boundary = MailRouteBoundary(mail_app, runtime_factory=mail_runtime_factory)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with _lifespan(app) as state:
            async with mail_boundary.lifespan():
                yield state

    proxy = Starlette(lifespan=lifespan)
    # ASGI endpoints match every HTTP method; unknown nested mail paths
    # are handled by this boundary, never by the catch-all forwarding route.
    proxy.router.routes.extend([
        Route(MAIL_PREFIX, endpoint=mail_boundary),
        Route(MAIL_PREFIX + "/{path:path}", endpoint=mail_boundary),
    ])
    proxy.add_middleware(OAuthProxyMiddleware)
    proxy.add_route("/oauth/consent", consent_handler, methods=["GET", "POST"])
    proxy.add_route("/.well-known/openid-configuration", openid_configuration, methods=["GET"])
    proxy.add_route("/", proxy_request, methods=["GET", "POST", "DELETE"])
    proxy.add_route("/{path:path}", proxy_request, methods=["GET", "POST", "DELETE"])
    return proxy


proxy_app = create_proxy_app()


def run():
    """Start both internal MCP server and public proxy."""
    import threading

    if MCP_AUTH_MODE == "oauth":
        _mcp_mod.prepare_oauth_token_store()

    # Resolve the optional mail configuration before starting the private
    # listener. The actual configured SQL reader comes from the same
    # composition root as the generic postgres tools, not a second alias.
    mail_factory = configured_mail_runtime(
        os.environ, auth_mode=MCP_AUTH_MODE, public_url=MCP_PUBLIC_URL,
        query_dsn=_mcp_mod.PG_QUERY_DSN, provider=_mcp_mod._auth_provider,
    )
    public_app = create_proxy_app(mail_runtime_factory=mail_factory) if mail_factory else proxy_app

    internal_host = MCP_INTERNAL_HOST
    internal_port = MCP_INTERNAL_PORT
    public_host = os.environ.get("MCP_HOST", "127.0.0.1")
    public_port = int(os.environ.get("MCP_PORT", "8788"))

    mcp.settings.host = internal_host
    mcp.settings.port = internal_port

    from examples.mcp_client_remote.private_listener import (  # noqa: PLC0415
        load_private_listener_config,
        prepare_shared_server,
    )

    private_config = load_private_listener_config()
    shared_server = None
    sockets: list[socket.socket] = []
    if private_config is None:
        t = threading.Thread(
            target=mcp.run,
            kwargs={"transport": "streamable-http"},
            daemon=True,
        )
    else:
        shared_server, sockets = prepare_shared_server(
            _mcp_mod, private_config, internal_host, internal_port,
        )
        t = threading.Thread(
            target=shared_server.run,
            kwargs={"sockets": sockets},
            daemon=True,
        )
        print(f"  MCP private  : {private_config.server}:{private_config.port}", file=sys.stderr)
    t.start()

    print(f"  MCP internal : {internal_host}:{internal_port}", file=sys.stderr)
    print(f"  MCP public   : {public_host}:{public_port}", file=sys.stderr)
    print(f"  auth mode    : {MCP_AUTH_MODE}", file=sys.stderr)
    print(f"  scope enforce: {MCP_SCOPE_ENFORCEMENT}", file=sys.stderr)
    print(f"  safe mode    : {MCP_CLIENT_SAFE_MODE}", file=sys.stderr)
    print(f"  default prof : {_default_access_profile()}", file=sys.stderr)
    tok_display = MCP_PUBLIC_TOKEN[:8] + "..." if MCP_PUBLIC_TOKEN else "(not set)"
    print(f"  mcp_token    : {tok_display}", file=sys.stderr)

    try:
        uvicorn.run(public_app, host=public_host, port=public_port, timeout_graceful_shutdown=15)
    finally:
        if shared_server is not None:
            shared_server.should_exit = True
            t.join(timeout=10)
            for sock in sockets:
                sock.close()


if __name__ == "__main__":
    run()
