"""Tests for scripts/mcp_streamable_http_serve.py — private Streamable
HTTP MCP transport entrypoint (Phase 18B PR2).

Mirrors tests/test_mcp_sse_serve.py's structure: config parsing/
fail-fast with this entrypoint's own env var names, reuse of
BearerAuthMiddleware/OriginValidationMiddleware from mcp_sse_serve.py
(imported, not duplicated), empirical route (/mcp, per Phase 18B PR1)
protection by both auth and Origin validation, that FastMCP's own auth
stays unwired, and that neither the bearer token nor the Origin header
value is ever printed.

Success paths (correct bearer, no/loopback/allowed-custom Origin) are
tested against a trivial inner app, not the real Streamable HTTP app —
Starlette's TestClient sends a synthetic "testserver" Host header,
which the mcp SDK's own TransportSecurityMiddleware rejects with a 421
deep inside the session manager (confirmed by direct reproduction: a
real subprocess + real HTTP client, as used by
scripts/mcp_streamable_http_route_probe.py, does not hit this — it is
a TestClient-only artifact, the same class of limitation already
documented in tests/test_mcp_sse_serve.py for SSE's connect_sse()).
Rejection paths (wrong bearer, disallowed Origin) are tested against
the real 84-tool app, since those are rejected by this script's own
middleware before ever reaching the deep SDK-level Host check.
"""

from __future__ import annotations

import importlib
import io
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_DIR = ROOT / "examples" / "mcp_server"
for _p in (str(MCP_SERVER_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

from scripts.mcp_sse_serve import (  # noqa: E402
    BearerAuthMiddleware,
    ConfigError,
    OriginValidationMiddleware,
)
from scripts.mcp_streamable_http_serve import (  # noqa: E402
    ALLOW_NON_LOOPBACK_ENV_VAR,
    ALLOWED_ORIGINS_ENV_VAR,
    BEARER_TOKEN_ENV_VAR,
    DEFAULT_PORT,
    HOST_ENV_VAR,
    PORT_ENV_VAR,
    build_app,
    build_inner_app,
    is_non_loopback_allowed,
    parse_allowed_origins,
    require_bearer_token,
    resolve_host,
    resolve_port,
)

SAFE_MODE_ENV = {
    "MCP_GATEWAY_TOOL_MODE": "mcp_client",
    "MCP_CLIENT_SAFE_MODE": "true",
    "MCP_ACCESS_PROFILE": "mcp_client_safe",
}


def _reload_gateway_server() -> None:
    import examples.mcp_server.server as srv

    importlib.reload(srv)


def _trivial_app() -> Starlette:
    async def ok(request):
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/probe", ok)])


# ---------------------------------------------------------------------------
# Env var names — distinct from SSE's, distinct default port
# ---------------------------------------------------------------------------


class TestEnvVarNames:
    def test_uses_its_own_env_var_names_not_sse(self):
        assert HOST_ENV_VAR == "MCP_STREAMABLE_HTTP_HOST"
        assert PORT_ENV_VAR == "MCP_STREAMABLE_HTTP_PORT"
        assert ALLOW_NON_LOOPBACK_ENV_VAR == "MCP_STREAMABLE_HTTP_ALLOW_NON_LOOPBACK"
        assert BEARER_TOKEN_ENV_VAR == "MCP_STREAMABLE_HTTP_BEARER_TOKEN"
        assert ALLOWED_ORIGINS_ENV_VAR == "MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS"

    def test_default_port_does_not_collide_with_sse(self):
        from scripts.mcp_sse_serve import DEFAULT_PORT as SSE_DEFAULT_PORT

        assert DEFAULT_PORT != SSE_DEFAULT_PORT
        assert DEFAULT_PORT == 8087


# ---------------------------------------------------------------------------
# Config parsing / fail-fast
# ---------------------------------------------------------------------------


class TestConfigDefaults:
    def test_default_host_is_loopback(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(HOST_ENV_VAR, None)
            assert resolve_host() == "127.0.0.1"

    def test_default_port_is_8087(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PORT_ENV_VAR, None)
            assert resolve_port() == 8087

    def test_port_overridable_via_own_env_var(self):
        with patch.dict(os.environ, {PORT_ENV_VAR: "9999"}):
            assert resolve_port() == 9999


class TestNonLoopbackBind:
    def test_non_loopback_rejected_by_default(self):
        env = dict(SAFE_MODE_ENV)
        env[BEARER_TOKEN_ENV_VAR] = "tok"
        env[HOST_ENV_VAR] = "0.0.0.0"
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop(ALLOW_NON_LOOPBACK_ENV_VAR, None)
            with pytest.raises(ConfigError, match="non-loopback"):
                build_app()

    def test_non_loopback_allowed_only_with_explicit_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ALLOW_NON_LOOPBACK_ENV_VAR, None)
            assert is_non_loopback_allowed() is False
        with patch.dict(os.environ, {ALLOW_NON_LOOPBACK_ENV_VAR: "true"}):
            assert is_non_loopback_allowed() is True
        with patch.dict(os.environ, {ALLOW_NON_LOOPBACK_ENV_VAR: "1"}):
            # Requires the exact string "true", same as SSE's guard.
            assert is_non_loopback_allowed() is False

    def test_non_loopback_error_names_its_own_override_var(self):
        """The error message must point at this entrypoint's own env
        var, not SSE's — otherwise an operator would set the wrong one.
        """
        env = dict(SAFE_MODE_ENV)
        env[BEARER_TOKEN_ENV_VAR] = "tok"
        env[HOST_ENV_VAR] = "0.0.0.0"
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop(ALLOW_NON_LOOPBACK_ENV_VAR, None)
            with pytest.raises(ConfigError, match=ALLOW_NON_LOOPBACK_ENV_VAR):
                build_app()


class TestRequireBearerToken:
    def test_config_error_when_token_missing(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(BEARER_TOKEN_ENV_VAR, None)
            with pytest.raises(ConfigError, match=BEARER_TOKEN_ENV_VAR):
                require_bearer_token()

    def test_missing_token_fails_fast_in_build_app(self):
        env = dict(SAFE_MODE_ENV)
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop(BEARER_TOKEN_ENV_VAR, None)
            with pytest.raises(ConfigError, match=BEARER_TOKEN_ENV_VAR):
                build_app()


class TestSafeModeEnforced:
    def test_config_error_when_safe_mode_off(self):
        env = {
            "MCP_GATEWAY_TOOL_MODE": "mcp_client",
            "MCP_CLIENT_SAFE_MODE": "false",
            BEARER_TOKEN_ENV_VAR: "tok",
        }
        with patch.dict(os.environ, env):
            with pytest.raises(ConfigError, match="MCP_CLIENT_SAFE_MODE"):
                build_app()


class TestParseAllowedOrigins:
    def test_empty_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ALLOWED_ORIGINS_ENV_VAR, None)
            assert parse_allowed_origins() == frozenset()

    def test_parses_comma_separated(self):
        with patch.dict(os.environ, {ALLOWED_ORIGINS_ENV_VAR: "http://a.local, http://b.local"}):
            assert parse_allowed_origins() == frozenset({"http://a.local", "http://b.local"})


# ---------------------------------------------------------------------------
# Middleware reuse — success paths (trivial app, per the TestClient
# Host-header limitation documented above)
# ---------------------------------------------------------------------------


class TestStackedMiddlewareSuccessPaths:
    def _client(self, token: str, extra_allowed: frozenset[str] = frozenset()) -> TestClient:
        app: Any = BearerAuthMiddleware(_trivial_app(), token)
        app = OriginValidationMiddleware(app, extra_allowed)
        return TestClient(app)

    def test_correct_bearer_no_origin_passes(self):
        client = self._client("tok-a")
        resp = client.get("/probe", headers={"Authorization": "Bearer tok-a"})
        assert resp.status_code == 200

    def test_loopback_origin_passes(self):
        client = self._client("tok-b")
        resp = client.get(
            "/probe",
            headers={"Authorization": "Bearer tok-b", "Origin": "http://127.0.0.1:5555"},
        )
        assert resp.status_code == 200

    def test_custom_allowlisted_origin_passes(self):
        client = self._client("tok-c", frozenset({"http://custom.local:1234"}))
        resp = client.get(
            "/probe",
            headers={"Authorization": "Bearer tok-c", "Origin": "http://custom.local:1234"},
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Integration against the real FastMCP instance — rejection paths
# ---------------------------------------------------------------------------


class TestBuildAppIntegration:
    def _build(self, token: str = "integration-token", allowed_origins: str = ""):
        env = dict(SAFE_MODE_ENV)
        env[BEARER_TOKEN_ENV_VAR] = token
        if allowed_origins:
            env[ALLOWED_ORIGINS_ENV_VAR] = allowed_origins
        with patch.dict(os.environ, env):
            _reload_gateway_server()
            return build_app()

    def test_defaults_are_loopback(self):
        _app, host, port = self._build()
        assert host == "127.0.0.1"
        assert port == 8087

    def test_mcp_endpoint_rejects_without_token(self):
        app, _host, _port = self._build(token="secret-xyz")
        client = TestClient(app)
        resp = client.get("/mcp")
        assert resp.status_code == 401

    def test_healthz_does_not_require_token(self):
        """The Docker HEALTHCHECK hits this path specifically so it never
        has to send a bearer token — regression: it used to probe /mcp,
        which always answered 401 and spammed the container's logs with a
        misleading "unauthorized" line every 30s."""
        app, _host, _port = self._build(token="secret-xyz")
        client = TestClient(app)
        resp = client.get("/healthz")
        assert resp.status_code == 200

    def test_mcp_endpoint_rejects_wrong_token(self):
        app, _host, _port = self._build(token="secret-xyz")
        client = TestClient(app)
        resp = client.get("/mcp", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 401

    def test_non_loopback_origin_rejected_with_403_regardless_of_bearer(self):
        app, _host, _port = self._build(token="tok-d")
        client = TestClient(app)
        resp_correct_token = client.get(
            "/mcp",
            headers={"Authorization": "Bearer tok-d", "Origin": "http://evil.example.com"},
        )
        assert resp_correct_token.status_code == 403

        resp_wrong_token = client.get(
            "/mcp",
            headers={"Authorization": "Bearer wrong", "Origin": "http://evil.example.com"},
        )
        assert resp_wrong_token.status_code == 403

    def test_wrong_bearer_with_loopback_origin_still_401(self):
        app, _host, _port = self._build(token="tok-e")
        client = TestClient(app)
        resp = client.get(
            "/mcp",
            headers={"Authorization": "Bearer wrong", "Origin": "http://localhost:5555"},
        )
        assert resp.status_code == 401

    def test_fastmcp_own_auth_is_unwired(self):
        """Same precondition as SSE: FastMCP's own RequireAuthMiddleware
        must not be wired, or a correct MCP_STREAMABLE_HTTP_BEARER_TOKEN
        would still be rejected one layer further in by FastMCP's own
        (OAuth-oriented) auth check.
        """
        env = dict(SAFE_MODE_ENV)
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("MCP_AUTH_MODE", None)
            build_inner_app()
            import examples.mcp_server.server as srv

            assert srv.mcp.settings.auth is None

    def test_forces_token_mode_even_if_caller_set_oauth(self):
        env = {**SAFE_MODE_ENV, "MCP_AUTH_MODE": "oauth"}
        with patch.dict(os.environ, env):
            build_inner_app()
            import examples.mcp_server.server as srv

            assert srv.mcp.settings.auth is None
            assert os.environ["MCP_AUTH_MODE"] == "token"


# ---------------------------------------------------------------------------
# No secrets in output
# ---------------------------------------------------------------------------


class TestNoTokenOrOriginInOutput:
    def test_failure_path_does_not_print_token(self):
        env = {
            "MCP_GATEWAY_TOOL_MODE": "mcp_client",
            "MCP_CLIENT_SAFE_MODE": "false",
            BEARER_TOKEN_ENV_VAR: "must-not-appear-in-output",
        }
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            from scripts.mcp_streamable_http_serve import main

            exit_code = main()

        assert exit_code == 1
        assert "must-not-appear-in-output" not in out.getvalue()
        assert "must-not-appear-in-output" not in err.getvalue()

    def test_success_path_start_message_does_not_print_token(self, monkeypatch):
        env = dict(SAFE_MODE_ENV)
        env[BEARER_TOKEN_ENV_VAR] = "must-not-leak-either"

        called = {}

        def fake_run(app, host, port, timeout_graceful_shutdown):
            called["host"] = host
            called["port"] = port
            called["shutdown_timeout"] = timeout_graceful_shutdown

        monkeypatch.setattr("uvicorn.run", fake_run)

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            _reload_gateway_server()
            from scripts.mcp_streamable_http_serve import main

            exit_code = main()

        assert exit_code == 0
        assert called["host"] == "127.0.0.1"
        assert called["port"] == 8087
        assert called["shutdown_timeout"] == 15
        assert "must-not-leak-either" not in out.getvalue()
        assert "must-not-leak-either" not in err.getvalue()

    def test_rejected_origin_response_body_does_not_echo_the_origin_value(self):
        """OriginValidationMiddleware's 403 body is a fixed
        `{"error": "origin_not_allowed"}` (see mcp_sse_serve.py) — it
        never echoes the request's Origin header back to the caller.
        Confirms this entrypoint's real app still gets that behavior.
        """
        env = dict(SAFE_MODE_ENV)
        env[BEARER_TOKEN_ENV_VAR] = "tok-g"
        with patch.dict(os.environ, env):
            _reload_gateway_server()
            app, _host, _port = build_app()

        client = TestClient(app)
        origin = "http://evil.example.com/should-not-be-echoed"
        resp = client.get(
            "/mcp",
            headers={"Authorization": "Bearer tok-g", "Origin": origin},
        )

        assert resp.status_code == 403
        assert origin not in resp.text
        assert "should-not-be-echoed" not in resp.text

# Network authentication is opt-in and limited to an exact direct peer and
# private destination. The addresses below are test fixtures, not deployment IPs.
PRIVATE_PEER = "192.168.56.10"
PRIVATE_LISTENER = "192.168.56.20"
PRIVATE_HOST = f"{PRIVATE_LISTENER}:8087"
EXTENSION_ORIGIN = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture
def private_env(monkeypatch):
    from scripts import mcp_streamable_http_serve as serve

    env = {
        **SAFE_MODE_ENV,
        HOST_ENV_VAR: "0.0.0.0",
        ALLOW_NON_LOOPBACK_ENV_VAR: "true",
        BEARER_TOKEN_ENV_VAR: "test-bearer",
        serve.TRUSTED_CLIENT_IPS_ENV_VAR: PRIVATE_PEER,
        serve.TRUSTED_SERVER_IP_ENV_VAR: PRIVATE_LISTENER,
        ALLOWED_ORIGINS_ENV_VAR: EXTENSION_ORIGIN,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE", raising=False)
    monkeypatch.delenv("MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED", raising=False)
    return serve


def _direct_client(app, peer=PRIVATE_PEER, destination=PRIVATE_LISTENER):
    async def direct_scope(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (peer, 45000), "server": (destination, 8087)}
        await app(scope, receive, send)

    return TestClient(direct_scope, base_url=f"http://{PRIVATE_HOST}")


class TestFullBearerProfile:
    """Full access is deliberate, and never inherits trusted-peer bypass."""

    @pytest.mark.parametrize(
        ("key", "value", "message"),
        [
            ("MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED", "false", "FULL_ACCESS_ENABLED"),
            ("MCP_GATEWAY_TOOL_MODE", "mcp_client", "mcp_client_write"),
            ("MCP_GATEWAY_WRITE_MODE", "off", "WRITE_MODE=full"),
        ],
    )
    def test_missing_full_access_precondition_fails_closed(
        self, private_env, monkeypatch, key, value, message
    ):
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client_write")
        monkeypatch.setenv("MCP_ACCESS_PROFILE", "full")
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "full")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED", "true")
        monkeypatch.setenv(key, value)
        with pytest.raises(ConfigError, match=message):
            private_env.build_app()

    def test_full_requires_bearer_even_for_trusted_peer(self, private_env, monkeypatch):
        async def ok(request):
            return PlainTextResponse("ok")

        inner = Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST", "DELETE"])])
        monkeypatch.setattr(private_env, "build_inner_app", lambda *args: inner)
        monkeypatch.setattr(
            private_env,
            "build_private_streamable_http_apps",
            lambda *args: pytest.fail("trusted-client app must never be built in full bearer mode"),
        )
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client_write")
        monkeypatch.setenv("MCP_ACCESS_PROFILE", "full")
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "full")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED", "true")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE", "full")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED", "true")

        app, _, _ = private_env.build_app()
        direct = _direct_client(app)
        headers = {"origin": EXTENSION_ORIGIN}
        assert direct.get("/mcp", headers=headers).status_code == 401
        assert direct.get("/mcp", headers={**headers, "authorization": "Bearer wrong"}).status_code == 401
        assert direct.get("/mcp", headers={**headers, "authorization": "Bearer test-bearer"}).status_code == 200
        assert direct.get("/mcp", headers={"authorization": "Bearer test-bearer", "origin": "https://evil.example"}).status_code == 403
        assert _direct_client(app, peer="192.168.56.11").get(
            "/mcp", headers={**headers, "authorization": "Bearer test-bearer"}
        ).status_code == 200

    def test_full_never_starts_without_bearer_token(self, private_env, monkeypatch):
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client_write")
        monkeypatch.setenv("MCP_ACCESS_PROFILE", "full")
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "full")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED", "true")
        monkeypatch.delenv(BEARER_TOKEN_ENV_VAR)
        with pytest.raises(ConfigError, match="BEARER_TOKEN"):
            private_env.build_app()


class TestPrivateNetworkAuthentication:
    def test_disabled_by_default(self, private_env, monkeypatch):
        monkeypatch.delenv(private_env.TRUSTED_CLIENT_IPS_ENV_VAR)
        monkeypatch.delenv(private_env.TRUSTED_SERVER_IP_ENV_VAR)
        assert private_env.resolve_trusted_clients("0.0.0.0") == (frozenset(), "")

    @pytest.mark.parametrize("value", ["0.0.0.0", "127.0.0.1", "8.8.8.8", "192.168.56.0/24", "*", ""])
    def test_invalid_or_partial_client_config_fails_closed(self, private_env, monkeypatch, value):
        monkeypatch.setenv(private_env.TRUSTED_CLIENT_IPS_ENV_VAR, value)
        with pytest.raises(ConfigError):
            private_env.build_app()

    def test_missing_server_fails_closed(self, private_env, monkeypatch):
        monkeypatch.delenv(private_env.TRUSTED_SERVER_IP_ENV_VAR)
        with pytest.raises(ConfigError):
            private_env.build_app()

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("MCP_GATEWAY_TOOL_MODE", "full"),
            ("MCP_ACCESS_PROFILE", "full"),
            ("MCP_CLIENT_SAFE_MODE", "false"),
        ],
    )
    def test_non_readonly_profile_rejected(self, private_env, monkeypatch, key, value):
        monkeypatch.setenv(key, value)
        with pytest.raises(ConfigError):
            private_env.build_app()

    def test_bearer_remains_required_at_startup(self, private_env, monkeypatch):
        monkeypatch.delenv(BEARER_TOKEN_ENV_VAR)
        with pytest.raises(ConfigError):
            private_env.build_app()

    @pytest.fixture
    def app(self, private_env, monkeypatch):
        async def ok(request):
            return PlainTextResponse("ok")

        inner = Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST", "DELETE"]), Route("/other", ok)])
        monkeypatch.setattr(private_env, "build_private_streamable_http_apps", lambda *args: (inner, inner))
        return private_env.build_app()[0]

    @pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
    def test_direct_peer_allowed(self, app, method):
        response = _direct_client(app).request(method, "/mcp", headers={"origin": EXTENSION_ORIGIN})
        assert response.status_code == 200

    def test_no_origin_cli_allowed(self, app):
        assert _direct_client(app).get("/mcp").status_code == 200

    def test_other_peer_requires_bearer(self, app):
        client = _direct_client(app, peer="192.168.56.11")
        assert client.get("/mcp").status_code == 401
        assert client.get("/mcp", headers={"authorization": "Bearer test-bearer"}).status_code == 200

    def test_other_local_address_requires_bearer(self, app):
        assert _direct_client(app, destination="172.20.0.10").get("/mcp").status_code == 401

    def test_wrong_host_requires_bearer(self, app):
        assert _direct_client(app).get("/mcp", headers={"host": "different.local"}).status_code == 401

    def test_other_paths_not_trusted(self, app):
        assert _direct_client(app).get("/other").status_code == 401
        assert _direct_client(app).get("/healthz").status_code == 200

    def test_wrong_token_not_ignored(self, app):
        assert _direct_client(app).get("/mcp", headers={"authorization": "Bearer wrong"}).status_code == 401

    @pytest.mark.parametrize("header", ["x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host"])
    def test_proxy_headers_do_not_grant_trust(self, app, header):
        headers = {header: PRIVATE_PEER}
        assert _direct_client(app).get("/mcp", headers=headers).status_code == 401
        assert _direct_client(app, peer="192.168.56.11").get("/mcp", headers=headers).status_code == 401

    def test_origin_guard_preserved(self, app):
        assert _direct_client(app).get("/mcp", headers={"origin": "https://evil.example"}).status_code == 403
        assert _direct_client(app).get("/mcp", headers={"origin": "http://localhost:3000"}).status_code == 401

    def test_proxy_headers_disabled_in_uvicorn(self, private_env, monkeypatch, app):
        observed = {}
        monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: observed.update(kwargs))
        assert private_env.main() == 0
        assert observed["proxy_headers"] is False
        assert observed["timeout_graceful_shutdown"] == 15

    @pytest.mark.parametrize("profile", ["readonly", "developer", "full"])
    def test_write_mode_keeps_separate_profile_catalogs_and_sessions(self, private_env, monkeypatch, profile):
        import json

        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client_write")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE", profile)
        if profile != "readonly":
            monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED", "true")
        app, _, _ = private_env.build_app()
        with _direct_client(app) as client:
            def rpc(headers, method, params=None, request_id=1):
                body = {"jsonrpc": "2.0", "method": method}
                if request_id is not None:
                    body["id"] = request_id
                if params is not None:
                    body["params"] = params
                return client.post("/mcp", headers=headers, json=body)

            def decode(response):
                assert response.status_code == 200, response.text
                return json.loads(next(
                    line.removeprefix("data: ") for line in response.text.splitlines()
                    if line.startswith("data: ")
                ))

            def initialize(auth):
                headers = {"accept": "application/json, text/event-stream", "origin": EXTENSION_ORIGIN}
                if auth:
                    headers["authorization"] = "Bearer test-bearer"
                response = rpc(headers, "initialize", {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "isolation-test", "version": "1"},
                })
                assert "result" in decode(response)
                headers["mcp-session-id"] = response.headers["mcp-session-id"]
                headers["mcp-protocol-version"] = "2025-06-18"
                assert rpc(headers, "notifications/initialized", request_id=None).status_code == 202
                return headers

            direct = initialize(False)
            bearer = initialize(True)
            direct_tools = decode(rpc(direct, "tools/list"))["result"]["tools"]
            bearer_tools = decode(rpc(bearer, "tools/list"))["result"]["tools"]
            direct_names = {tool["name"] for tool in direct_tools}
            bearer_names = {tool["name"] for tool in bearer_tools}
            from scripts.mcp_streamable_http_route_probe import (
                PRIVATE_DEVELOPER_TOOLS,
                PRIVATE_INSPECTION_TOOLS,
            )
            assert {"health", "read_file", "git_status"} <= direct_names
            write_tools = {"git_commit", "workspace_file_write", "execute_argv", "run_pytest"}
            assert write_tools <= bearer_names
            if profile == "readonly":
                assert direct_names == bearer_names & PRIVATE_INSPECTION_TOOLS
                assert not direct_names.intersection(write_tools)
                denied = decode(rpc(direct, "tools/call", {"name": "git_commit", "arguments": {}}))
                assert denied.get("error") or denied["result"]["isError"]
            elif profile == "developer":
                assert direct_names == bearer_names & PRIVATE_DEVELOPER_TOOLS
                assert {"git_commit", "workspace_file_write", "run_pytest"} <= direct_names
                assert "execute_argv" not in direct_names
                denied = decode(rpc(direct, "tools/call", {"name": "execute_argv", "arguments": {}}))
                assert denied.get("error") or denied["result"]["isError"]
            else:
                assert direct_names == bearer_names
                assert {tool["name"]: tool["inputSchema"] for tool in direct_tools} == {
                    tool["name"]: tool["inputSchema"] for tool in bearer_tools
                }
            if profile != "readonly":
                without_origin = {k: v for k, v in direct.items() if k != "origin"}
                assert rpc(without_origin, "tools/list").status_code == 401
                assert rpc({**direct, "origin": "http://localhost:3000"}, "tools/list").status_code == 401
                assert rpc({**direct, "x-forwarded-for": PRIVATE_PEER}, "tools/list").status_code == 401
                other = _direct_client(app, peer="192.168.56.11")
                assert other.post("/mcp", headers=direct, json={
                    "jsonrpc": "2.0", "id": 5, "method": "tools/list",
                }).status_code == 401
            assert rpc({**direct, "mcp-session-id": bearer["mcp-session-id"]}, "tools/list").status_code == 404
            assert rpc({**bearer, "mcp-session-id": direct["mcp-session-id"]}, "tools/list").status_code == 404

    @pytest.mark.parametrize("profile", ["developer", "full"])
    def test_elevated_profile_requires_operator_network_gate(self, private_env, monkeypatch, profile):
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client_write")
        monkeypatch.setenv("MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE", profile)
        with pytest.raises(ConfigError, match="network isolation"):
            private_env.build_app()

    def test_real_mcp_initialize_on_private_host(self, private_env):
        app, _, _ = private_env.build_app()
        with _direct_client(app) as client:
            response = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "private-network-test", "version": "1"},
                    },
                },
                headers={"accept": "application/json, text/event-stream", "origin": EXTENSION_ORIGIN},
            )
            assert response.status_code == 200, response.text
            assert "protocolVersion" in response.text
