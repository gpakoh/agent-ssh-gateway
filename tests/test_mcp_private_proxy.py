from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROXY = ROOT / "scripts" / "mcp-private-proxy.py"
ENSURE_ADDRESS = ROOT / "scripts" / "ensure-mcp-private-address.sh"
ORIGIN = "chrome-extension://kngiafgkdnlkgmefdafaibkibegkcaef"

RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"date: Mon, 21 Dec 2026 06:18:56 GMT\r\n"
    b"server: uvicorn\r\n"
    b"cache-control: no-cache, no-transform\r\n"
    b"connection: keep-alive\r\n"
    b"content-type: text/event-stream\r\n"
    b"mcp-session-id: 0235aa7326ea4f95a007347ee66f0f65\r\n"
    b"x-accel-buffering: no\r\n"
    b"access-control-allow-origin: " + ORIGIN.encode() + b"\r\n"
    b"vary: Origin\r\n"
    b"content-length: 0\r\n"
    b"\r\n"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _serve_upstream(port: int) -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(5)
    while True:
        conn, _ = server.accept()
        try:
            conn.recv(65536)
            conn.sendall(RESPONSE)
        finally:
            conn.close()


def _wait_port(port: int, timeout: float = 5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def test_proxy_exposes_mcp_session_headers_to_browser_client():
    upstream_port = _free_port()
    listen_port = _free_port()
    thread = threading.Thread(target=_serve_upstream, args=(upstream_port,), daemon=True)
    thread.start()

    env = os.environ.copy()
    env.update(
        {
            "LISTEN_HOST": "127.0.0.1",
            "LISTEN_PORT": str(listen_port),
            "UPSTREAM_HOST": "127.0.0.1",
            "UPSTREAM_PORT": str(upstream_port),
            "ALLOWED_IP": "127.0.0.1",
            "MCP_STREAMABLE_HTTP_BEARER_TOKEN": "test-token",
            "MCP_TOKEN_FILE": "/dev/null",
        }
    )
    proc = subprocess.Popen([sys.executable, str(PROXY)], env=env)
    try:
        assert _wait_port(listen_port), "proxy did not start"
        with socket.create_connection(("127.0.0.1", listen_port), timeout=3) as sock:
            body = b"{}"
            request = (
                f"POST /mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{listen_port}\r\n"
                f"Origin: {ORIGIN}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n"
                f"\r\n"
            ).encode() + body
            sock.sendall(request)
            data = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk

        headers = data.split(b"\r\n\r\n", 1)[0]
        expose = next(
            (
                line
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"access-control-expose-headers:")
            ),
            b"",
        )
        assert b"mcp-session-id" in expose.lower()
        assert b"mcp-protocol-version" in expose.lower()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_ensure_address_script_brings_interface_up_and_sets_static_address():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        calls = tmp_path / "ip-calls.log"
        fake_ip = tmp_path / "ip"
        fake_ip.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\n'
        )
        fake_ip.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{tmp}{os.pathsep}{env['PATH']}"
        env["MCP_PRIVATE_IFACE"] = "eth9"
        env["MCP_PRIVATE_ADDRESS"] = "192.0.2.3/29"

        result = subprocess.run(
            ["sh", str(ENSURE_ADDRESS)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert calls.read_text().splitlines() == [
            "link set eth9 up",
            "addr replace 192.0.2.3/29 dev eth9",
        ]
