"""MCP dispatch-level tests for bounded probes (issue #892).

Probes are intentionally MCP-only: a public HTTP REST endpoint would bypass
MCP authentication, ``mcp:read`` scope enforcement, tool-mode gating and the
MCP audit path. These tests invoke the registered tools through the live
FastMCP server's ``call_tool`` path, the same dispatch an MCP client uses.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class _Handler(BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, *args):
        pass

    def _respond(self, status, body=b"", extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def do_GET(self):
        type(self).hits.append(self.path)
        if self.path == "/ok":
            self._respond(200, b'{"ready":true}')
        elif self.path == "/error":
            self._respond(503, b"upstream-down")
        elif self.path == "/redirect":
            self._respond(302, b"", {"Location": f"http://127.0.0.1:{self.server.server_port}/ok"})
        elif self.path == "/slow":
            import time

            time.sleep(2.5)
            self._respond(200, b"slow")
        else:
            self._respond(404, b"not-found")

    do_HEAD = do_GET


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


@pytest.fixture(autouse=True)
def _clean_probe_env(monkeypatch):
    monkeypatch.delenv("MCP_PROBE_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MCP_PROBE_CA_BUNDLE", raising=False)
    _Handler.hits = []


@pytest.fixture(scope="module")
def live_mcp():
    from examples.mcp_server import server

    return server


def _serve(host: str = "127.0.0.1", *, tls_context: ssl.SSLContext | None = None):
    _Handler.hits = []
    httpd = _QuietServer((host, 0), _Handler)
    if tls_context is not None:
        httpd.socket = tls_context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


@pytest.fixture()
def http_server():
    httpd, thread = _serve()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _write_tls_material(tmp_path: Path, host: str) -> tuple[Path, Path, Path]:
    now = dt.datetime.now(dt.UTC)
    valid_from = now - dt.timedelta(minutes=5)
    valid_to = now + dt.timedelta(days=1)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "probe-test-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid_from)
        .not_valid_after(valid_to)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    names: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None
        if host != "localhost":
            names.append(x509.DNSName(host))
    else:
        if host_ip not in (ipaddress.ip_address("127.0.0.1"),):
            names.append(x509.IPAddress(host_ip))

    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid_from)
        .not_valid_after(valid_to)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = tmp_path / "ca.pem"
    cert_path = tmp_path / "server.pem"
    key_path = tmp_path / "server.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@pytest.fixture()
def tls_server(tmp_path: Path):
    ca_path, cert_path, key_path = _write_tls_material(tmp_path, "127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    httpd, thread = _serve(tls_context=context)
    try:
        yield f"https://127.0.0.1:{httpd.server_port}", ca_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_probe_http_get_positive_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool("probe_http", {"url": f"{http_server}/ok"})

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    value = envelope["result"]
    assert value["outcome"] == "ok"
    assert value["status"] == 200
    assert value["method"] == "GET"
    assert value["body"] == '{"ready":true}'
    assert value["provenance"] == {"tool": "probe_http", "url": f"{http_server}/ok"}
    assert _Handler.hits == ["/ok"]


@pytest.mark.asyncio
async def test_probe_http_non_2xx_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool("probe_http", {"url": f"{http_server}/error"})

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    assert envelope["result"]["outcome"] == "failed"
    assert envelope["result"]["status"] == 503
    assert envelope["result"]["body"] == "upstream-down"
    assert _Handler.hits == ["/error"]


@pytest.mark.asyncio
async def test_probe_http_dns_failure_via_mcp_dispatch(live_mcp, monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "nonexistent.invalid")

    result = await live_mcp.mcp.call_tool(
        "probe_http",
        {"url": "http://nonexistent.invalid/health", "timeout_s": 1},
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PROBE_UNAVAILABLE"
    assert envelope["error"]["details"]["error_class"] == "dns_resolution"


@pytest.mark.asyncio
async def test_probe_http_https_positive_via_mcp_dispatch(live_mcp, tls_server, monkeypatch):
    https_url, ca_path = tls_server
    monkeypatch.setenv("MCP_PROBE_CA_BUNDLE", str(ca_path))

    result = await live_mcp.mcp.call_tool("probe_http", {"url": f"{https_url}/ok"})

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    value = envelope["result"]
    assert value["outcome"] == "ok"
    assert value["status"] == 200
    assert value["body"] == '{"ready":true}'
    assert value["provenance"] == {"tool": "probe_http", "url": f"{https_url}/ok"}
    assert _Handler.hits == ["/ok"]


@pytest.mark.asyncio
async def test_probe_http_https_self_signed_rejected_by_default(live_mcp, tls_server):
    https_url, _ = tls_server

    result = await live_mcp.mcp.call_tool("probe_http", {"url": f"{https_url}/ok"})

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PROBE_UNAVAILABLE"
    assert envelope["error"]["details"]["error_class"] == "tls"
    assert _Handler.hits == []


@pytest.mark.asyncio
async def test_probe_tcp_connect_via_mcp_dispatch(live_mcp, http_server):
    port = int(http_server.rsplit(":", 1)[1])

    result = await live_mcp.mcp.call_tool("probe_tcp", {"host": "127.0.0.1", "port": port})

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    value = envelope["result"]
    assert value["outcome"] == "ok"
    assert value["connected"] is True
    assert value["data_sent"] is False
    assert value["provenance"] == {"tool": "probe_tcp", "host": "127.0.0.1", "port": port}


@pytest.mark.asyncio
async def test_probe_tcp_refused_via_mcp_dispatch(live_mcp):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    result = await live_mcp.mcp.call_tool(
        "probe_tcp",
        {"host": "127.0.0.1", "port": port, "timeout_s": 1},
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PROBE_UNAVAILABLE"
    assert envelope["error"]["details"]["error_class"] == "connection_refused"


@pytest.mark.asyncio
async def test_probe_http_head_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": f"{http_server}/ok", "method": "HEAD"}
    )

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    value = envelope["result"]
    assert value["outcome"] == "ok"
    assert value["status"] == 200
    assert value["method"] == "HEAD"
    assert value["body"] == ""
    assert _Handler.hits == ["/ok"]


@pytest.mark.asyncio
async def test_probe_http_redirect_reported_not_followed_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool("probe_http", {"url": f"{http_server}/redirect"})

    assert result.isError is False
    envelope = result.structuredContent
    assert envelope["ok"] is True
    value = envelope["result"]
    assert value["outcome"] == "failed"
    assert value["status"] == 302
    assert value["redirect"] is True
    assert value["location"] == f"{http_server}/ok"
    assert _Handler.hits == ["/redirect"]


@pytest.mark.asyncio
async def test_probe_http_timeout_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": f"{http_server}/slow", "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PROBE_UNAVAILABLE"
    assert envelope["error"]["details"]["error_class"] == "timeout"


@pytest.mark.asyncio
async def test_probe_http_method_denied_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": f"{http_server}/ok", "method": "POST"}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.asyncio
async def test_probe_http_host_not_allowlisted_via_mcp_dispatch(live_mcp, monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "localhost")

    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": "http://127.0.0.1:9/health", "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_probe_http_port_out_of_range_via_mcp_dispatch(live_mcp):
    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": "http://127.0.0.1:0/health", "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_probe_http_connection_refused_via_mcp_dispatch(live_mcp):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": f"http://127.0.0.1:{port}/health", "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PROBE_UNAVAILABLE"
    assert envelope["error"]["details"]["error_class"] == "connection_refused"


@pytest.mark.asyncio
async def test_probe_tcp_host_not_allowlisted_via_mcp_dispatch(live_mcp, monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "localhost")

    result = await live_mcp.mcp.call_tool(
        "probe_tcp", {"host": "127.0.0.1", "port": 9, "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_probe_tcp_port_out_of_range_via_mcp_dispatch(live_mcp):
    result = await live_mcp.mcp.call_tool(
        "probe_tcp", {"host": "127.0.0.1", "port": 0, "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_probe_http_path_traversal_denied_via_mcp_dispatch(live_mcp, http_server):
    result = await live_mcp.mcp.call_tool(
        "probe_http", {"url": f"{http_server}/%2e%2e%2fsecret", "timeout_s": 1}
    )

    assert result.isError is True
    envelope = result.structuredContent
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


def test_probes_registered_in_mcp_manifest_only_no_public_rest_bypass(live_mcp):
    manifest = live_mcp.gateway_tools_manifest(name_prefix="probe_", include_descriptions=False)

    assert manifest["ok"] is True
    entries = {entry["name"]: entry for entry in manifest["result"]["tools"]}
    assert set(entries) == {"probe_http", "probe_tcp"}
    for entry in entries.values():
        assert entry["enabled"] is True
        assert entry["available"] is True
        assert entry["scopes"] == ["mcp:read"]

    live_names = {tool.name for tool in live_mcp.mcp._tool_manager.list_tools()}
    assert {"probe_http", "probe_tcp"} <= live_names
