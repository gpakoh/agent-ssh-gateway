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

Audit: every allow/deny decision is recorded best-effort through the
server audit logger (same pattern as gateway diagnostics), in addition to
the existing tool-call audit. Audit failure never changes tool behavior.
"""

from __future__ import annotations

import errno
import os
import socket
import ssl
import time
import urllib.parse
from typing import Any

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


def _tls_verify() -> bool | ssl.SSLContext:
    ca_bundle = os.environ.get("MCP_PROBE_CA_BUNDLE", "").strip()
    if not ca_bundle:
        return True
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


def _validate_http_url(tool: str, url: Any) -> urllib.parse.ParseResult | dict[str, Any]:
    if not isinstance(url, str) or not url:
        return _invalid(tool, "url", "http/https URL with an allowlisted host")
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port  # raises ValueError on an out-of-range port
    except ValueError:
        return _invalid(tool, "url", "http/https URL with an allowlisted host")
    if parsed.scheme not in ("http", "https"):
        return _invalid(tool, "scheme", ["http", "https"])
    if parsed.username or parsed.password:
        return _invalid(tool, "url", "URL must not contain credentials")
    host = parsed.hostname
    if not host or host not in _allowed_hosts():
        return _invalid(tool, "host", sorted(_allowed_hosts()))
    for segment in parsed.path.split("/"):
        if urllib.parse.unquote(segment) == "..":
            return _invalid(tool, "path", "path segments must not contain '..'")
    return parsed


def _error_class(exc: BaseException) -> str:
    """Only fixed categories; never leak exception strings or raw args."""
    seen: set[int] = set()
    candidate: BaseException | None = exc
    for _ in range(5):
        if candidate is None or id(candidate) in seen:
            break
        seen.add(id(candidate))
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
    _audit(tool, "allow", "probe allowlisted", "", {"host": parsed.hostname, "method": method})

    provenance = {"tool": tool, "url": url}
    started = time.monotonic()
    body = b""
    truncated = False
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            trust_env=False,
            verify=_tls_verify(),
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
    except (httpx.HTTPError, OSError) as exc:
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
    _audit(tool, "allow", "probe allowlisted", "", {"host": host, "port": port})

    provenance = {"tool": tool, "host": host, "port": port}
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            pass  # Connect only; no data sent.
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
