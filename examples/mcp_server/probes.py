"""First-class bounded health and HTTP smoke probes (issue #892, P3-02).

Caller-supplied targets are fail-closed: only GET/HEAD over http/https,
only hosts in the ``MCP_PROBE_ALLOWED_HOSTS`` allowlist (default loopback
only), no credentials in URLs, no ``..`` path segments, no redirects
followed, bounded timeout and response body. HTTPS certificates are
verified by default; ``MCP_PROBE_CA_BUNDLE`` may point at a PEM CA bundle
for private/test endpoints (verification is never disabled).
Transport failures are typed ``PROBE_UNAVAILABLE`` errors with a fixed
``error_class``; non-2xx HTTP responses are successful tool calls reporting
``outcome: "failed"``.

Resolved-address pinning (SSRF / DNS-rebinding defence): the allowlist
matches hostnames only, so before connecting the host is resolved once and
every A/AAAA result is checked. Hostnames may only resolve to loopback
addresses; an explicit IP literal in the allowlist is the only way to reach
a non-loopback address. The request then connects to the validated IP
while the ``Host`` header and TLS SNI keep the original hostname, so a
rebinding DNS answer cannot steer the probe at a different target.

Limits (documented, not enforced beyond this): ``probe_http`` has no
overall deadline — each operation is bounded by ``timeout_s`` and the body
by ``max_bytes``. MCP cancellation does not interrupt the synchronous
worker (``abandon_on_cancel=False`` in the tool registry); a cancelled
call may still run to completion in the background.

Audit: every allow/deny decision is recorded best-effort through the
server audit logger (same pattern as gateway diagnostics), in addition to
the existing tool-call audit. Audit failure never changes tool behavior.
"""

from __future__ import annotations

import errno
import ipaddress
import os
import socket
import ssl
import time
import urllib.parse
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx
from tool_results import tool_error, tool_success

from examples.mcp_server.mcp_audit import McpAuditEvent
from examples.mcp_server.mcp_infra._server_ref import server_attr
from examples.mcp_server.mcp_infra.tool_registry import register_tool

_DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1")
_ALLOWED_METHODS = ("GET", "HEAD")
_MIN_TIMEOUT_S = 1
_MAX_TIMEOUT_S = 30
_MIN_MAX_BYTES = 1024
_MAX_MAX_BYTES = 1048576
_MAX_URL_LENGTH = 2048
# Hostnames resolve only to loopback; an explicit IP literal in the
# allowlist is the only way to reach a non-loopback address.
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _allowed_hosts() -> frozenset[str]:
    raw = os.environ.get("MCP_PROBE_ALLOWED_HOSTS")
    if raw is None:
        return frozenset(_DEFAULT_ALLOWED_HOSTS)
    # Exact hostnames only: wildcards and CIDR/range syntax never match.
    return frozenset(
        entry.strip().lower()
        for entry in raw.split(",")
        if entry.strip() and "*" not in entry and "/" not in entry
    )


def _tls_verify() -> ssl.SSLContext:
    """Verification is never disabled; a bad CA bundle fails closed."""
    ca_bundle = os.environ.get("MCP_PROBE_CA_BUNDLE", "").strip()
    if not ca_bundle:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=ca_bundle)


def _invalid(tool: str, field: str, allowed: Any) -> dict[str, Any]:
    return tool_error(
        tool=tool,
        code="INVALID_INPUT",
        message="Invalid probe input",
        details={"field": field, "allowed_values": allowed},
        source="gateway",
    )


def _audit(
    tool: str, decision: str, reason: str, error_code: str, metadata: dict[str, Any]
) -> None:
    try:
        server_attr("get_audit_logger")().append(
            McpAuditEvent(
                event_type="mcp.probe",
                tool=tool,
                action=tool,
                decision=decision,
                reason=reason,
                error_code=error_code,
                metadata=metadata,
            )
        )
    except Exception:
        pass  # audit failure must not change tool behavior


def _validate_timeout(tool: str, timeout_s: Any) -> dict[str, Any] | None:
    if type(timeout_s) is not int or not _MIN_TIMEOUT_S <= timeout_s <= _MAX_TIMEOUT_S:
        return _invalid(tool, "timeout_s", {"min": _MIN_TIMEOUT_S, "max": _MAX_TIMEOUT_S})
    return None


def _validate_http_url(tool: str, url: Any) -> httpx.URL | dict[str, Any]:
    if not isinstance(url, str) or not url:
        return _invalid(tool, "url", "http/https URL with an allowlisted host")
    if len(url) > _MAX_URL_LENGTH:
        return _invalid(tool, "url", f"URL must be at most {_MAX_URL_LENGTH} characters")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return _invalid(tool, "url", "http/https URL with an allowlisted host")
    if parsed.scheme not in ("http", "https"):
        return _invalid(tool, "scheme", ["http", "https"])
    if parsed.username or parsed.password:
        return _invalid(tool, "url", "URL must not contain credentials")
    host = parsed.host
    if not host or host not in _allowed_hosts():
        return _invalid(tool, "host", sorted(_allowed_hosts()))
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        return _invalid(tool, "port", {"min": 1, "max": 65535})
    # Path check on the raw URL text: httpx normalizes dot segments away
    # ("/a/../b" -> "/b"), so a decoded check on parsed.path would miss
    # traversal that was present in the request as sent. Reject any raw
    # segment whose percent-decoding (repeated, to catch double encoding
    # such as %252e%252e) yields "..", ".", or contains a separator or
    # ".." anywhere.
    raw_path = urllib.parse.urlparse(url).path
    for segment in raw_path.split("/"):
        decoded = segment
        for _ in range(3):
            if decoded in (".", "..") or ".." in decoded or "/" in decoded or "\\" in decoded:
                return _invalid(tool, "path", "path segments must not contain '..'")
            nxt = urllib.parse.unquote(decoded)
            if nxt == decoded:
                break
            decoded = nxt
    return parsed


def _resolve_addresses(host: str, port: int) -> list[tuple[int, tuple[Any, ...]]]:
    """Resolve *host* once; return ``(family, sockaddr)`` pairs.

    Raises ``socket.gaierror`` on DNS failure and ``ValueError`` when the
    host yields no usable addresses.
    """
    results: list[tuple[int, tuple[Any, ...]]] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(
        host, port, proto=socket.IPPROTO_TCP
    ):
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        key = (family, sockaddr)
        if key not in seen:
            seen.add(key)
            results.append(key)
    if not results:
        raise ValueError("no usable addresses")
    return results


def _is_allowable_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Loopback only — unless the allowlist entry is an explicit IP literal."""
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def _validate_resolved_addresses(
    host: str, port: int
) -> list[tuple[int, tuple[Any, ...]]] | dict[str, Any]:
    """Resolve *host* and reject if any result is not allowable.

    Returns the validated ``(family, sockaddr)`` pairs, or a denial error.
    An explicit IP literal in the allowlist may reach any address; a
    hostname may only resolve to loopback.
    """
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        results = _resolve_addresses(host, port)
    except socket.gaierror as exc:
        return exc  # type: ignore[return-value]  # caller maps to unavailable
    except ValueError:
        return _invalid("probe_http", "host", sorted(_allowed_hosts()))
    if literal is None and any(
        not _is_allowable_ip(ipaddress.ip_address(sockaddr[0])) for _family, sockaddr in results
    ):
        return _invalid("probe_http", "host", sorted(_allowed_hosts()))
    return results


def _validate_tcp_host(host: str, port: int) -> list[tuple[int, tuple[Any, ...]]] | dict[str, Any]:
    """Same resolved-address policy as HTTP, for ``probe_tcp``."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        results = _resolve_addresses(host, port)
    except socket.gaierror as exc:
        return exc  # type: ignore[return-value]
    except ValueError:
        return _invalid("probe_tcp", "host", sorted(_allowed_hosts()))
    if literal is None and any(
        not _is_allowable_ip(ipaddress.ip_address(sockaddr[0])) for _family, sockaddr in results
    ):
        return _invalid("probe_tcp", "host", sorted(_allowed_hosts()))
    return results


class _TlsPreservingStream(httpcore.NetworkStream):
    """``SyncStream`` wrapper that keeps TLS errors as ``ssl.SSLError``.

    ``httpcore``'s ``SyncStream.start_tls`` wraps every ``OSError`` —
    including certificate verification failures — in ``ConnectError``.
    That would mask TLS failures as ``transport_unavailable``; here the
    original ``ssl.SSLError`` propagates unchanged so ``_error_class``
    can report ``tls``.
    """

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            self._sock.settimeout(timeout)
            return self._sock.recv(max_bytes)
        except TimeoutError as exc:
            raise httpcore.ReadTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ReadError(str(exc)) from exc

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        try:
            while buffer:
                self._sock.settimeout(timeout)
                sent = self._sock.send(buffer)
                buffer = buffer[sent:]
        except TimeoutError as exc:
            raise httpcore.WriteTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.WriteError(str(exc)) from exc

    def close(self) -> None:
        self._sock.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        try:
            self._sock.settimeout(timeout)
            sock = ssl_context.wrap_socket(self._sock, server_hostname=server_hostname)
        except ssl.SSLError:
            self.close()
            raise
        except TimeoutError as exc:
            self.close()
            raise httpcore.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            self.close()
            raise httpcore.ConnectError(str(exc)) from exc
        return _TlsPreservingStream(sock)

    def get_extra_info(self, info: str) -> Any:
        if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket):
            # SSLSocket exposes the underlying SSL object only via the
            # private ``_sslobj`` attribute (typeshed has no public
            # accessor); httpcore's own SyncStream uses it the same way.
            # ``getattr`` keeps mypy from flagging the private access and
            # degrades to None if a future CPython renames it.
            return getattr(self._sock, "_sslobj", None)
        if info == "client_addr":
            return self._sock.getsockname()
        if info == "server_addr":
            return self._sock.getpeername()
        if info == "socket":
            return self._sock
        if info == "is_readable":
            return not self._sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        return None


class _PinnedBackend(httpcore.NetworkBackend):
    """httpcore backend that connects only to pre-validated addresses.

    The origin (and therefore the ``Host`` header and TLS SNI) is left
    untouched; only the TCP destination is replaced by a validated
    address. ``connect_tcp`` is called with the origin hostname, so the
    pinned list is keyed by it.
    """

    def __init__(
        self,
        pinned: dict[str, list[tuple[int, tuple[Any, ...]]]],
        delegate: httpcore.NetworkBackend | None = None,
    ) -> None:
        self._pinned = pinned
        self._delegate = delegate if delegate is not None else httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        # httpcore's SyncBackend.connect_tcp takes the hostname as its
        # first argument; the pinned list is keyed by that hostname.
        # Use the first validated address: httpcore's pool retries only
        # on ConnectError/ConnectTimeout with the same backend, so a
        # second address would need a fallback loop here.
        pinned = self._pinned.get(host)
        if not pinned:
            raise httpcore.ConnectError(f"no validated address for {host!r}")
        _family, sockaddr = pinned[0]
        sock = socket.socket(_family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            if local_address:
                sock.bind((local_address, 0))
            sock.connect(sockaddr)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if socket_options:
                for option in socket_options:
                    sock.setsockopt(*option)
        except TimeoutError as exc:
            sock.close()
            raise httpcore.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            sock.close()
            raise httpcore.ConnectError(str(exc)) from exc
        return _TlsPreservingStream(sock)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("unix sockets are not supported for probes")

    def sleep(self, seconds: float) -> None:
        self._delegate.sleep(seconds)


def _pinned_transport(
    pinned: dict[str, list[tuple[int, tuple[Any, ...]]]], ssl_context: ssl.SSLContext
) -> httpx.BaseTransport:
    """An httpx transport that pins connections to validated addresses."""
    from httpx._transports.default import ResponseStream, map_httpcore_exceptions

    pool = httpcore.ConnectionPool(
        ssl_context=ssl_context,
        network_backend=_PinnedBackend(pinned),
        max_connections=1,
        max_keepalive_connections=0,
        keepalive_expiry=0,
        http1=True,
        http2=False,
    )

    class _PinnedTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            httpcore_request = httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
            with map_httpcore_exceptions():
                httpcore_response = pool.handle_request(httpcore_request)
            assert isinstance(httpcore_response.stream, Iterable)
            return httpx.Response(
                status_code=httpcore_response.status,
                headers=httpcore_response.headers,
                stream=ResponseStream(httpcore_response.stream),
                extensions=httpcore_response.extensions,
            )

        def close(self) -> None:
            pool.close()

    return _PinnedTransport()


def _error_class(exc: BaseException) -> str:
    """Only fixed categories; never leak exception strings or raw args."""
    seen: set[int] = set()
    candidate: BaseException | None = exc
    for _ in range(5):
        if candidate is None or id(candidate) in seen:
            break
        seen.add(id(candidate))
        if isinstance(candidate, ssl.SSLError):
            return "tls"
        if isinstance(candidate, socket.gaierror):
            return "dns_resolution"
        if isinstance(candidate, ConnectionRefusedError) or (
            isinstance(candidate, OSError) and candidate.errno == errno.ECONNREFUSED
        ):
            return "connection_refused"
        if isinstance(candidate, (TimeoutError, socket.timeout, httpx.TimeoutException)):
            return "timeout"
        candidate = candidate.__cause__ or candidate.__context__
    return "transport_unavailable"


def _unavailable(
    tool: str,
    exc: BaseException,
    *,
    elapsed_ms: float,
    provenance: dict[str, Any],
) -> dict[str, Any]:
    return tool_error(
        tool=tool,
        code="PROBE_UNAVAILABLE",
        message="Probe could not complete",
        retryable=True,
        details={
            "error_class": _error_class(exc),
            "elapsed_ms": round(elapsed_ms, 1),
            "provenance": provenance,
        },
        source="gateway",
    )


def probe_http(
    url: str, method: str = "GET", timeout_s: int = 5, max_bytes: int = 65536
) -> dict[str, Any]:
    """Bounded, redirect-free GET/HEAD probe of an allowlisted URL."""
    tool = "probe_http"
    if not isinstance(method, str) or method.upper() not in _ALLOWED_METHODS:
        _audit(tool, "deny", "method not allowlisted", "INVALID_INPUT", {"method": method})
        return _invalid(tool, "method", list(_ALLOWED_METHODS))
    method = method.upper()
    invalid = _validate_timeout(tool, timeout_s)
    if invalid is not None:
        _audit(tool, "deny", "timeout_s out of range", "INVALID_INPUT", {})
        return invalid
    if type(max_bytes) is not int or not _MIN_MAX_BYTES <= max_bytes <= _MAX_MAX_BYTES:
        _audit(tool, "deny", "max_bytes out of range", "INVALID_INPUT", {})
        return _invalid(tool, "max_bytes", {"min": _MIN_MAX_BYTES, "max": _MAX_MAX_BYTES})
    parsed = _validate_http_url(tool, url)
    if isinstance(parsed, dict):
        _audit(tool, "deny", "url not allowlisted", "INVALID_INPUT", {})
        return parsed
    port = parsed.port if parsed.port is not None else _DEFAULT_PORTS[parsed.scheme]
    resolved = _validate_resolved_addresses(parsed.host, port)
    if isinstance(resolved, dict):
        _audit(tool, "deny", "resolved address not allowlisted", "INVALID_INPUT", {})
        return resolved
    if isinstance(resolved, socket.gaierror):
        _audit(tool, "deny", "dns resolution failed", "PROBE_UNAVAILABLE", {})
        return _unavailable(
            tool,
            resolved,
            elapsed_ms=0.0,
            provenance={"tool": tool, "url": url},
        )
    try:
        ssl_context = _tls_verify()
    except (OSError, ssl.SSLError, ValueError) as exc:
        _audit(tool, "deny", "ca bundle unavailable", "PROBE_UNAVAILABLE", {})
        return _unavailable(tool, exc, elapsed_ms=0.0, provenance={"tool": tool, "url": url})
    _audit(tool, "allow", "probe allowlisted", "", {"host": parsed.host, "method": method})

    provenance = {"tool": tool, "url": url}
    started = time.monotonic()
    body = b""
    truncated = False
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            trust_env=False,
            transport=_pinned_transport({parsed.host: resolved}, ssl_context),
        ) as client:
            with client.stream(method, url) as response:
                for chunk in response.iter_raw(chunk_size=8192):
                    if len(body) >= max_bytes:
                        truncated = True
                        break
                    take = chunk[: max_bytes - len(body)]
                    body += take
                    if len(chunk) > len(take):
                        truncated = True
                        break
                status = response.status_code
                redirect = 300 <= status < 400
                location = response.headers.get("location") if redirect else None
                content_type = response.headers.get("content-type")
    except (httpx.HTTPError, OSError, httpx.InvalidURL) as exc:
        return _unavailable(
            tool, exc, elapsed_ms=(time.monotonic() - started) * 1000, provenance=provenance
        )
    elapsed_ms = (time.monotonic() - started) * 1000
    return tool_success(
        tool,
        result={
            "outcome": "ok" if 200 <= status < 300 else "failed",
            "status": status,
            "method": method,
            "elapsed_ms": round(elapsed_ms, 1),
            "redirect": redirect,
            "location": location,
            "content_type": content_type,
            "body_bytes": len(body),
            "body": body.decode("utf-8", errors="replace"),
            "truncated": truncated,
            "provenance": provenance,
        },
        source="gateway",
        truncated=truncated,
        duration_ms=elapsed_ms,
    )


def probe_tcp(host: str, port: int, timeout_s: int = 5) -> dict[str, Any]:
    """Bounded TCP connect probe of an allowlisted host; sends no data."""
    tool = "probe_tcp"
    if (
        not isinstance(host, str)
        or not host
        or any(ch in host for ch in ":/@")
        or host.lower() not in _allowed_hosts()
    ):
        _audit(tool, "deny", "host not allowlisted", "INVALID_INPUT", {})
        return _invalid(tool, "host", sorted(_allowed_hosts()))
    if type(port) is not int or not 1 <= port <= 65535:
        _audit(tool, "deny", "port out of range", "INVALID_INPUT", {})
        return _invalid(tool, "port", {"min": 1, "max": 65535})
    invalid = _validate_timeout(tool, timeout_s)
    if invalid is not None:
        _audit(tool, "deny", "timeout_s out of range", "INVALID_INPUT", {})
        return invalid
    resolved = _validate_tcp_host(host, port)
    if isinstance(resolved, dict):
        _audit(tool, "deny", "resolved address not allowlisted", "INVALID_INPUT", {})
        return resolved
    if isinstance(resolved, socket.gaierror):
        _audit(tool, "deny", "dns resolution failed", "PROBE_UNAVAILABLE", {})
        return _unavailable(
            tool,
            resolved,
            elapsed_ms=0.0,
            provenance={"tool": tool, "host": host, "port": port},
        )
    _audit(tool, "allow", "probe allowlisted", "", {"host": host, "port": port})

    provenance = {"tool": tool, "host": host, "port": port}
    started = time.monotonic()
    try:
        for family, sockaddr in resolved:
            try:
                with socket.socket(family, socket.SOCK_STREAM) as sock:
                    sock.settimeout(timeout_s)
                    sock.connect(sockaddr)
                    break  # Connect only; no data sent.
            except OSError as exc:
                last_exc = exc
                if exc.errno == errno.ECONNREFUSED:
                    continue
                raise
        else:
            raise last_exc  # type: ignore[misc]
    except OSError as exc:
        return _unavailable(
            tool, exc, elapsed_ms=(time.monotonic() - started) * 1000, provenance=provenance
        )
    elapsed_ms = (time.monotonic() - started) * 1000
    return tool_success(
        tool,
        result={
            "outcome": "ok",
            "connected": True,
            "data_sent": False,
            "host": host,
            "port": port,
            "timeout_s": timeout_s,
            "elapsed_ms": round(elapsed_ms, 1),
            "provenance": provenance,
        },
        source="gateway",
        duration_ms=elapsed_ms,
    )


def register_all() -> None:
    # MCP-only by design: a public HTTP REST route would bypass MCP
    # authentication, mcp:read scope enforcement, tool-mode gating and the
    # MCP audit path. See tests/test_probes_mcp_dispatch.py.
    register_tool("probe_http")(probe_http)
    register_tool("probe_tcp")(probe_tcp)
