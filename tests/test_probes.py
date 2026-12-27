"""Tests for first-class bounded HTTP/TCP probes (issue #892, P3-02).

Uses a real ``http.server`` on 127.0.0.1 (ephemeral port) for allow tests and
asserts the hit counter stays at zero for every denial.
"""

from __future__ import annotations

import inspect
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from tool_modes import should_register_tool
from tool_scopes import get_required_scopes

from examples.mcp_server import probes


class _Handler(BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, *args):  # keep test output clean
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
        elif self.path == "/redirect":
            self._respond(302, b"", {"Location": f"http://127.0.0.1:{self.server.server_port}/ok"})
        elif self.path == "/error":
            self._respond(503, b"upstream-down")
        elif self.path == "/big":
            self._respond(200, b"x" * 5000)
        elif self.path == "/slow":
            import time

            time.sleep(2.5)
            self._respond(200, b"slow")
        else:
            self._respond(404, b"not-found")

    do_HEAD = do_GET


@pytest.fixture()
def server():
    _Handler.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _clean_probe_env(monkeypatch):
    monkeypatch.delenv("MCP_PROBE_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MCP_PROBE_CA_BUNDLE", raising=False)


# ---------------------------------------------------------------------------
# Allow tests
# ---------------------------------------------------------------------------


def test_http_get_ok_returns_metadata_and_body(server):
    result = probes.probe_http(f"{server}/ok")
    assert result["ok"] is True
    value = result["result"]
    assert value["outcome"] == "ok"
    assert value["status"] == 200
    assert value["method"] == "GET"
    assert value["body"] == '{"ready":true}'
    assert value["body_bytes"] == len(b'{"ready":true}')
    assert value["content_type"] == "application/json"
    assert value["redirect"] is False
    assert value["location"] is None
    assert value["truncated"] is False
    assert value["elapsed_ms"] >= 0
    assert value["provenance"] == {"tool": "probe_http", "url": f"{server}/ok"}
    assert _Handler.hits == ["/ok"]


def test_http_head_ok_has_no_body(server):
    result = probes.probe_http(f"{server}/ok", method="HEAD")
    assert result["ok"] is True
    assert result["result"]["status"] == 200
    assert result["result"]["body"] == ""
    assert result["result"]["outcome"] == "ok"


def test_http_redirect_reported_not_followed(server):
    result = probes.probe_http(f"{server}/redirect")
    assert result["ok"] is True
    value = result["result"]
    assert value["outcome"] == "failed"
    assert value["status"] == 302
    assert value["redirect"] is True
    assert value["location"] == f"{server}/ok"
    assert _Handler.hits == ["/redirect"]


def test_http_non_2xx_is_failed_outcome_not_error(server):
    result = probes.probe_http(f"{server}/error")
    assert result["ok"] is True
    assert result["result"]["outcome"] == "failed"
    assert result["result"]["status"] == 503
    assert result["result"]["body"] == "upstream-down"


def test_http_body_truncated_to_max_bytes(server):
    result = probes.probe_http(f"{server}/big", max_bytes=1024)
    assert result["ok"] is True
    assert result["result"]["truncated"] is True
    assert len(result["result"]["body"]) == 1024
    assert result["result"]["body_bytes"] == 1024
    assert result["meta"]["truncated"] is True


def test_http_custom_allowlist(monkeypatch, server):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "127.0.0.1")
    assert probes.probe_http(f"{server}/ok")["ok"] is True
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "localhost")
    result = probes.probe_http(f"{server}/ok")
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == ["/ok"]  # only the first, allowed call


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9/%2e%2e%2fsecret",
        "http://127.0.0.1:9/..%2fsecret",
        "http://127.0.0.1:9/..%5csecret",
        "http://127.0.0.1:9/a%2fb",
        "http://127.0.0.1:9/a%5cb",
        "http://127.0.0.1:9/%252e%252e/secret",
        "http://127.0.0.1:9/ok%2f..",
        "http://127.0.0.1:9/ok%5c..",
        "http://127.0.0.1:9/%2e/ok",
        "http://127.0.0.1:9/./ok",
        "http://127.0.0.1:9/a/../b",
    ],
)
def test_http_path_traversal_encodings_denied_no_request(server, url):
    result = probes.probe_http(url)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:0/health",
        "http://127.0.0.1:65536/health",
        "http://127.0.0.1:99999999999999999999/health",
        "http://127.0.0.1:-1/health",
    ],
)
def test_http_port_out_of_range_denied_no_request(server, url):
    result = probes.probe_http(url)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1",
        "http://127.0.0.1:9/ok\x00",
        "http://127.0.0.1:9/ok\n",
        "http://127.0.0.1:9/ok\x7f",
    ],
)
def test_http_invalid_url_is_invalid_input_not_exception(server, url):
    result = probes.probe_http(url)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


def test_http_url_too_long_denied_no_request(server):
    url = f"{server}/" + "a" * 2048
    assert len(url) > 2048
    result = probes.probe_http(url)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


def test_http_hostname_resolving_to_non_loopback_denied(monkeypatch):
    # Pinning: a hostname in the allowlist must only resolve to loopback.
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "example.com")
    result = probes.probe_http("http://example.com/health", timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


def test_tcp_hostname_resolving_to_non_loopback_denied(monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "example.com")
    result = probes.probe_tcp("example.com", 80, timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


def test_http_missing_ca_bundle_is_typed_unavailable(monkeypatch, server):
    monkeypatch.setenv("MCP_PROBE_CA_BUNDLE", "/nonexistent/ca-bundle.pem")
    result = probes.probe_http(f"{server}/ok", timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "PROBE_UNAVAILABLE"
    assert result["error"]["details"]["error_class"] == "transport_unavailable"


def test_http_timeout_is_typed_unavailable(server):
    result = probes.probe_http(f"{server}/slow", timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "PROBE_UNAVAILABLE"
    assert result["error"]["details"]["error_class"] == "timeout"


def test_http_dns_failure_is_typed(monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "nonexistent.invalid")
    result = probes.probe_http("http://nonexistent.invalid/health", timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "PROBE_UNAVAILABLE"
    assert result["error"]["details"]["error_class"] == "dns_resolution"


def test_tcp_connect_to_live_server(server):
    port = int(server.rsplit(":", 1)[1])
    result = probes.probe_tcp("127.0.0.1", port)
    assert result["ok"] is True
    value = result["result"]
    assert value["outcome"] == "ok"
    assert value["connected"] is True
    assert value["data_sent"] is False
    assert value["elapsed_ms"] >= 0
    assert value["provenance"]["tool"] == "probe_tcp"


def test_tcp_refused_is_typed_unavailable():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    result = probes.probe_tcp("127.0.0.1", port, timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "PROBE_UNAVAILABLE"
    assert result["error"]["details"]["error_class"] == "connection_refused"


def test_tcp_dns_failure_is_typed(monkeypatch):
    monkeypatch.setenv("MCP_PROBE_ALLOWED_HOSTS", "nonexistent.invalid")
    result = probes.probe_tcp("nonexistent.invalid", 80, timeout_s=1)
    assert result["ok"] is False
    assert result["error"]["code"] == "PROBE_UNAVAILABLE"
    assert result["error"]["details"]["error_class"] == "dns_resolution"


# ---------------------------------------------------------------------------
# Deny tests — no request may be made
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "post"])
def test_http_method_denied_no_request(server, method):
    result = probes.probe_http(f"{server}/ok", method=method)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/health",
        "http://example.com/health",
        "ftp://127.0.0.1/health",
        "http://127.0.0.1:9/../secret",
        "http://127.0.0.1:9/%2e%2e/secret",
        "http://user:pass@127.0.0.1:9/ok",
        "http://user@127.0.0.1:9/ok",
        "not-a-url",
        "",
    ],
)
def test_http_url_denied_no_request(server, url):
    result = probes.probe_http(url)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize("timeout_s", [0, 31, True, 1.5, "5"])
def test_http_timeout_denied_no_request(server, timeout_s):
    result = probes.probe_http(f"{server}/ok", timeout_s=timeout_s)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize("max_bytes", [1023, 1048577, True, 0])
def test_http_max_bytes_denied_no_request(server, max_bytes):
    result = probes.probe_http(f"{server}/ok", max_bytes=max_bytes)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert _Handler.hits == []


@pytest.mark.parametrize("port", [0, 65536, True, -1])
def test_tcp_port_denied_no_connect(port):
    result = probes.probe_tcp("127.0.0.1", port)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize("host", ["example.com", "", "127.0.0.1:8080"])
def test_tcp_host_denied_no_connect(host):
    result = probes.probe_tcp(host, 80)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize("timeout_s", [0, 31, True])
def test_tcp_timeout_denied_no_connect(timeout_s):
    result = probes.probe_tcp("127.0.0.1", 1, timeout_s=timeout_s)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


# ---------------------------------------------------------------------------
# Registration / scopes / signatures
# ---------------------------------------------------------------------------


def test_registration_modes_and_scopes():
    for name in ("probe_http", "probe_tcp"):
        assert get_required_scopes(name) == ["mcp:read"]
        for mode in ("standard", "full", "mcp_client", "mcp_client_write"):
            assert should_register_tool(name, mode=mode), (name, mode)
        assert not should_register_tool(name, mode="minimal")


def test_signatures_match_contract():
    assert list(inspect.signature(probes.probe_http).parameters) == [
        "url",
        "method",
        "timeout_s",
        "max_bytes",
    ]
    assert inspect.signature(probes.probe_http).parameters["method"].default == "GET"
    assert inspect.signature(probes.probe_http).parameters["timeout_s"].default == 5
    assert inspect.signature(probes.probe_http).parameters["max_bytes"].default == 65536
    assert list(inspect.signature(probes.probe_tcp).parameters) == ["host", "port", "timeout_s"]
    assert inspect.signature(probes.probe_tcp).parameters["timeout_s"].default == 5
