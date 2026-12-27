"""Tests for the bounded read-only MCP ``execute_diagnostic`` tool (#1119).

The diagnostic validator runs locally in the gateway adapter before any
network call: an allowlisted argv is forwarded to the dedicated
``/api/ssh/execute-diagnostic`` endpoint with a capped timeout; anything
else returns a typed ``DIAGNOSTIC_DENIED`` error and never reaches the
server. The server re-validates with the same SSOT (app/diagnostic_policy.py).
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# server.py / adapter imports need sys.path set up for their internal imports
EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))


@pytest.fixture(autouse=True)
def _set_auth_mode():
    with patch.dict(os.environ, {"MCP_AUTH_MODE": "oauth"}, clear=False):
        os.environ.pop("MCP_GATEWAY_TOOL_MODE", None)
        yield


@pytest.fixture()
def fake_client():
    client = MagicMock()
    client.execute_diagnostic.return_value = {
        "exit_code": 0,
        "stdout": "3.12.2",
        "stderr": "",
        "duration": 0.05,
    }
    return client


@pytest.fixture()
def fake_audit_logger():
    logger = MagicMock()
    logger.append = MagicMock()
    return logger


@pytest.fixture()
def wired(monkeypatch, fake_client, fake_audit_logger):
    from examples.mcp_server.mcp_infra.adapters import gateway as gateway_adapter

    monkeypatch.setattr(gateway_adapter, "_server_client", lambda: fake_client)
    monkeypatch.setattr(gateway_adapter, "_server_audit_logger", lambda: fake_audit_logger)
    return gateway_adapter


def _diagnostic(adapter, argv, **kwargs):
    return adapter.gateway_execute_diagnostic("sid-1", argv, **kwargs)


# ---------------------------------------------------------------------------
# Allow list
# ---------------------------------------------------------------------------

ALLOW_CASES = [
    ["python", "--version"],
    ["python3", "--version"],
    ["python3", "-V"],
    ["uv", "--version"],
    ["ruff", "--version"],
    ["mypy", "--version"],
    ["pytest", "--version"],
    ["python", "-c", "print('ok')"],
    ["python3", "-c", "import sys; print(sys.version)"],
    ["python", "-c", "import importlib.metadata; print(importlib.metadata.version('pytest'))"],
    ["python", "-c", "import pytest; print(pytest.__version__)"],
    ["python", "-c", "import json; print(json.load(open('pyproject.json'))['name'])"],
    [
        "python",
        "-c",
        "import json; data = json.load(open('data/config.json')); print(data['key'])",
    ],
    # Aliased module import: the json.load(open(...)) pattern must work
    # through an `as` alias too (the SSOT resolves aliases, not spellings).
    ["python", "-c", "import json as j; print(j.load(open('pyproject.json'))['name'])"],
    ["python", "-c", "import importlib.metadata as md; print(md.version('pytest'))"],
    ["test", "-x", "scripts/run.sh"],
    ["test", "-e", "pyproject.toml"],
    ["test", "-f", "pyproject.toml"],
    ["test", "-d", "data"],
    ["jq", ".name", "pyproject.json"],
    ["jq", "-r", ".name", "data/config.json"],
    ["jq", "-c", ".items[]", "data/items.json"],
    ["jq", ".", "pyproject.json"],
    ["jq", ".a.b[0]", "data/config.json"],
    ["jq", ".a[] | .b", "data/config.json"],
]


@pytest.mark.parametrize("argv", ALLOW_CASES)
def test_allowlist_forwards_to_execute_diagnostic(wired, fake_client, argv):
    result = _diagnostic(wired, argv)

    assert result["ok"] is True, result
    assert result["tool"] == "execute_diagnostic"
    assert result["result"]["exit_code"] == 0
    assert result["result"]["stdout"] == "3.12.2"
    fake_client.execute_diagnostic.assert_called_once_with(
        argv=argv,
        timeout_s=5,
        session_id="sid-1",
    )


def test_allowlist_honours_capped_timeout(wired, fake_client):
    result = _diagnostic(wired, ["uv", "--version"], timeout_s=10)

    assert result["ok"] is True
    fake_client.execute_diagnostic.assert_called_once_with(
        argv=["uv", "--version"], timeout_s=10, session_id="sid-1"
    )


def test_allowlist_audits_invocation(wired, fake_audit_logger):
    result = _diagnostic(wired, ["pytest", "--version"])

    assert result["ok"] is True
    assert fake_audit_logger.append.call_count == 1
    event = fake_audit_logger.append.call_args.args[0]
    assert event.tool == "execute_diagnostic"
    assert event.decision == "allow"
    assert event.metadata["argv_root"] == "pytest"


def test_audit_failure_does_not_block_allow(wired, monkeypatch, fake_client):
    def _boom():
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(wired, "_server_audit_logger", _boom)

    result = _diagnostic(wired, ["uv", "--version"])

    assert result["ok"] is True
    fake_client.execute_diagnostic.assert_called_once()


# ---------------------------------------------------------------------------
# Deny list
# ---------------------------------------------------------------------------

DENY_CASES = [
    (["rm", "-rf", "/tmp/x"], {}),
    (["curl", "http://example.com"], {}),
    (["pip", "install", "requests"], {}),
    (["uv", "pip", "install", "requests"], {}),
    (["bash", "-c", "ls"], {}),
    (["sh", "-c", "ls"], {}),
    (["python", "-m", "pytest", "--version"], {}),
    (["python", "script.py"], {}),
    (["python", "-c", "open('x.txt', 'w').write('hi')"], {}),
    # AST audit fixes (#1119): non-version attribute reads and bare module
    # references must not leak environment/state from imported modules.
    (["python", "-c", "import os; print(os.environ)"], {}),
    (["python", "-c", "import os; print(os.environ.get('HOME'))"], {}),
    (["python", "-c", "import subprocess; print(subprocess)"], {}),
    (["python", "-c", "import socket; print(socket)"], {}),
    (["python", "-c", "import sys; print(sys.argv)"], {}),
    (["python", "-c", "import sys; print(sys.path)"], {}),
    (["python", "-c", "import sys; print(sys.executable)"], {}),
    (["python", "-c", "import os as o; print(o.environ)"], {}),
    (["python", "-c", "import json; print(json)"], {}),
    (["python", "-c", "import json; print(json.dumps('x'))"], {}),
    (["python", "-c", "import json; print(json.loads('{}'))"], {}),
    (["python", "-c", "import sys; print(sys.version_info())"], {}),
    (["python", "-c", "import subprocess; subprocess.run(['ls']) "], {}),
    (["python", "-c", "import os; os.system('ls')"], {}),
    (["python", "-c", "__import__('os').system('ls')"], {}),
    (["python", "-c", "print(__builtins__)"], {}),
    (["python", "-c", "import os; print(os.getcwd())"], {}),
    (["python", "-c", "import socket"], {}),
    (["python", "-c", "eval('1')"], {}),
    (["python", "-c", "while True: pass"], {}),
    (["python", "-c", "x = 1; print(x.__class__.__mro__)"], {}),
    (["python", "-c", ""], {}),
    (["python", "-c", "import json; print(json.load(open('/etc/passwd')))"], {}),
    (["python", "-c", "import json; print(json.load(open('../x.json')))"], {}),
    (["python", "-c", "import json; print(json.load(open('x.json', 'w')))"], {}),
    # `open` is only the sole argument of json.load: every other use is denied.
    (["python", "-c", "open('x.json')"], {}),
    (["python", "-c", "import json; f = open('x.json'); print(json.load(f))"], {}),
    (["python", "-c", "import json; print(json.load(open('x.json', mode='r')))"], {}),
    # ImportFrom / alias spellings of the json.load pattern are not the
    # sanctioned form: only a module attribute rooted at an imported name.
    (["python", "-c", "from json import load; print(load(open('x.json')))"], {}),
    (["python", "-c", "from json import load as L; print(L(open('x.json')))"], {}),
    (["python", "-c", "from importlib import metadata; print(metadata.version('pytest'))"], {}),
    # Version attribute access must root at an imported name, not a call.
    (["python", "-c", "print(__import__('sys').version_info)"], {}),
    (["python", "--version", "|", "cat"], {}),
    (["python", "--version; rm -rf /"], {}),
    (["python", "--version > /tmp/out"], {}),
    (["test", "-x", "/usr/bin/python"], {}),
    (["test", "-x", "../secret"], {}),
    (["test", "-x"], {}),
    (["jq", ".name", "/etc/passwd"], {}),
    (["jq", ".name", "../secret.json"], {}),
    (["jq", "-r", ".name"], {}),
    # jq filter allowlist (#1119): only path expressions are allowed.
    (["jq", "-r", "env", "pyproject.json"], {}),
    (["jq", "$ENV.HOME", "pyproject.json"], {}),
    (["jq", ". | env", "pyproject.json"], {}),
    (["jq", "to_entries", "pyproject.json"], {}),
    (["jq", '.a // "x"', "pyproject.json"], {}),
    (["jq", ".a?", "pyproject.json"], {}),
    (["jq", "input", "pyproject.json"], {}),
    (["jq", ".a | @csv", "pyproject.json"], {}),
    (["jq", ".a[0] | .b | length", "pyproject.json"], {}),
    (["jq", "-r", "pyproject.json"], {}),
    (["./python", "--version"], {}),
    (["python"], {}),
    ([], {}),
    (["uv", "--version", "extra"], {}),
    (["python", "-c", "print(1)"], {"timeout_s": 11}),
    (["python", "-c", "print(1)"], {"timeout_s": 0}),
    (["python", "-c", "print(1)"], {"timeout_s": 30}),
    (["python", "-c", "print(1)"], {"timeout_s": 5.0}),
    (["python", "-c", "print(1)"], {"stdin": "payload"}),
    (["test", "-x", "a", "b", "c", "d", "e", "f", "g"], {}),  # 9 args > cap of 8
    (["python", "-c", "print('" + "x" * 4100 + "')"], {}),  # > 4096 bytes total
]


@pytest.mark.parametrize("argv,kwargs", DENY_CASES)
def test_denylist_returns_typed_denial_without_network_call(wired, fake_client, argv, kwargs):
    result = _diagnostic(wired, argv, **kwargs)

    assert result["ok"] is False, result
    assert result["tool"] == "execute_diagnostic"
    assert result["error"]["code"] == "DIAGNOSTIC_DENIED"
    assert result["error"]["retryable"] is False
    assert "reason" in result["error"]["details"]
    expected_root = (
        argv[0] if isinstance(argv, list) and argv and isinstance(argv[0], str) else None
    )
    assert result["error"]["details"]["argv_root"] == expected_root
    fake_client.execute_diagnostic.assert_not_called()


def test_denial_audits_invocation(wired, fake_audit_logger):
    result = _diagnostic(wired, ["rm", "-rf", "/tmp/x"])

    assert result["error"]["code"] == "DIAGNOSTIC_DENIED"
    assert fake_audit_logger.append.call_count == 1
    event = fake_audit_logger.append.call_args.args[0]
    assert event.tool == "execute_diagnostic"
    assert event.decision == "deny"
    assert event.error_code == "DIAGNOSTIC_DENIED"
    assert event.metadata["argv_root"] == "rm"


def test_audit_failure_does_not_change_denial(wired, monkeypatch, fake_client):
    def _boom():
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(wired, "_server_audit_logger", _boom)

    result = _diagnostic(wired, ["curl", "http://example.com"])

    assert result["error"]["code"] == "DIAGNOSTIC_DENIED"
    fake_client.execute_diagnostic.assert_not_called()


def test_gateway_client_error_is_classified(wired, fake_client):
    from gateway_client import GatewayClientError

    def _raise(**_kwargs):
        raise GatewayClientError(
            'POST /api/ssh/execute-diagnostic failed: 404 {"message":"Session not found"}',
            status_code=404,
            body={
                "message": "Session not found",
                "code": "SESSION_NOT_FOUND",
                "retryable": False,
            },
        )

    fake_client.execute_diagnostic.side_effect = _raise

    result = _diagnostic(wired, ["uv", "--version"])

    assert result["ok"] is False
    assert result["error"]["code"] == "SESSION_NOT_FOUND"


# ---------------------------------------------------------------------------
# Scope / mode / registration wiring
# ---------------------------------------------------------------------------


def test_execute_diagnostic_requires_execute_scope():
    from examples.mcp_server.tool_scopes import get_required_scopes, has_required_scope

    assert get_required_scopes("execute_diagnostic") == ["mcp:execute"]
    assert not has_required_scope(["mcp:read"], "execute_diagnostic")
    assert has_required_scope(["mcp:execute"], "execute_diagnostic")


@pytest.mark.parametrize("mode", ["standard", "full", "mcp_client_write"])
def test_execute_diagnostic_registered_in_execute_modes(monkeypatch, mode):
    from examples.mcp_server.tool_modes import should_register_tool

    monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", mode)
    assert should_register_tool("execute_diagnostic")


@pytest.mark.parametrize("mode", ["minimal", "mcp_client"])
def test_execute_diagnostic_absent_from_readonly_modes(monkeypatch, mode):
    from examples.mcp_server.tool_modes import should_register_tool

    monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", mode)
    assert not should_register_tool("execute_diagnostic")


@patch.dict(os.environ, {"MCP_GATEWAY_TOOL_MODE": "mcp_client_write"}, clear=False)
def test_execute_diagnostic_registered_in_live_write_server():
    import importlib

    import examples.mcp_server.server as srv

    importlib.reload(srv)
    names = {tool.name for tool in srv.mcp._tool_manager.list_tools()}
    assert "execute_diagnostic" in names
    assert srv.gateway_execute_diagnostic is srv.gateway.gateway_execute_diagnostic


# ---------------------------------------------------------------------------
# End-to-end: real router + real access gate / command policy (#1119)
# ---------------------------------------------------------------------------
# Unlike the MCP-side tests above (which mock the gateway client), these hit
# POST /api/ssh/execute-diagnostic through TestClient with the real
# evaluate_with_access_gate -> evaluate_command_policy(diagnostic=True) chain.
# Only the SSH manager is stubbed: get_session returns a session and
# execute_argv returns a canned result. No mock of execute_argv on the
# client side and no patch of the policy gate.


@pytest.fixture()
def diag_client(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "api_auth_enabled", True)
    monkeypatch.setattr(settings, "api_key", "secret-42")
    monkeypatch.setattr(settings, "allowed_client_cidrs", "0.0.0.0/0,::1/128")
    monkeypatch.setattr(settings, "command_policy_mode", "enforce")
    # readonly: python/jq are NOT readonly roots, so only the diagnostic
    # bypass (Gate 2 + Gate 3) can let these through.
    monkeypatch.setattr(settings, "command_policy_profile", "readonly")
    monkeypatch.setattr(settings, "access_control_enabled", False)
    monkeypatch.setattr(
        "app.auth_middleware.get_client_ip", lambda req, trusted: "127.0.0.1"
    )

    from app import state as _app_state

    _app_state.audit_logger = MagicMock()
    _app_state.event_audit_logger = MagicMock()
    _app_state.audit_log_store = None
    _app_state.access_control_store = None
    _app_state.manager = MagicMock()
    session = MagicMock()
    session.owner_type = "master"
    session.owner_token_fingerprint = None
    _app_state.manager.get_session = AsyncMock(return_value=session)
    _app_state.manager.execute_argv = AsyncMock(
        return_value={"stdout": "4\n", "stderr": "", "exit_code": 0, "duration": 0.01}
    )
    return TestClient(app), _app_state


def _diag_headers():
    return {"X-API-Key": "secret-42"}


def test_e2e_python_c_print4_allowed_via_real_router(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "sid", "argv": ["python", "-c", "print(4)"], "timeout_s": 5},
        headers=_diag_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["stdout"] == "4\n"
    assert resp.json()["exit_code"] == 0
    _app_state.manager.execute_argv.assert_awaited_once_with(
        session_id="sid",
        command_str="python -c 'print(4)'",
        stdin_data=b"",
        timeout=5,
    )


def test_e2e_python_c_print4_allowed_with_default_timeout(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "sid", "argv": ["python3", "-c", "print(4)"]},
        headers=_diag_headers(),
    )
    assert resp.status_code == 200, resp.text
    _app_state.manager.execute_argv.assert_awaited_once_with(
        session_id="sid",
        command_str="python3 -c 'print(4)'",
        stdin_data=b"",
        timeout=5,
    )


def test_e2e_version_tool_allowed_via_real_router(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "sid", "argv": ["uv", "--version"]},
        headers=_diag_headers(),
    )
    assert resp.status_code == 200, resp.text
    _app_state.manager.execute_argv.assert_awaited_once_with(
        session_id="sid",
        command_str="uv --version",
        stdin_data=b"",
        timeout=5,
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "/tmp/x"],
        ["curl", "http://example.com"],
        ["pip", "install", "requests"],
        ["python", "-c", "import os; os.system('ls')"],
        ["python", "-c", "print(2+2)"],
        ["python", "-c", "print('x'[1:2])"],
        ["python", "-c", "import os; print(os.environ)"],
        ["python", "-c", "import subprocess; print(subprocess)"],
        ["python", "-c", "import sys; print(sys.argv)"],
        ["python", "-c", "import json; print(json.dumps('x'))"],
        ["python", "-c", "open('x.txt', 'w').write('hi')"],
        ["python", "-c", "import subprocess; subprocess.run(['ls'])"],
        ["python", "--version", "|", "cat"],
        ["python", "--version; rm -rf /"],
        ["bash", "-c", "ls"],
        ["jq", ".name", "/etc/passwd"],
    ],
)
def test_e2e_deny_cases_never_reach_manager(diag_client, argv):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "sid", "argv": argv, "timeout_s": 5},
        headers=_diag_headers(),
    )
    assert resp.status_code in (403, 422), (argv, resp.status_code, resp.text)
    _app_state.manager.execute_argv.assert_not_awaited()


@pytest.mark.parametrize("timeout_s", [0, 11, 30])
def test_e2e_timeout_out_of_range_rejected(diag_client, timeout_s):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={
            "session_id": "sid",
            "argv": ["python", "-c", "print(4)"],
            "timeout_s": timeout_s,
        },
        headers=_diag_headers(),
    )
    assert resp.status_code == 422, resp.text
    _app_state.manager.execute_argv.assert_not_awaited()


def test_e2e_stdin_rejected(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={
            "session_id": "sid",
            "argv": ["python", "-c", "print(4)"],
            "stdin": "payload",
        },
        headers=_diag_headers(),
    )
    assert resp.status_code == 422, resp.text
    _app_state.manager.execute_argv.assert_not_awaited()


def test_e2e_too_many_args_rejected(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={
            "session_id": "sid",
            "argv": ["test", "-x", "a", "b", "c", "d", "e", "f", "g"],
        },
        headers=_diag_headers(),
    )
    assert resp.status_code == 422, resp.text
    _app_state.manager.execute_argv.assert_not_awaited()


def test_e2e_requires_auth(diag_client):
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "sid", "argv": ["python", "-c", "print(4)"]},
    )
    assert resp.status_code == 401
    _app_state.manager.execute_argv.assert_not_awaited()


def test_e2e_session_not_found(diag_client):
    from unittest.mock import AsyncMock

    client, _app_state = diag_client
    _app_state.manager.get_session = AsyncMock(return_value=None)
    resp = client.post(
        "/api/ssh/execute-diagnostic",
        json={"session_id": "missing", "argv": ["python", "-c", "print(4)"]},
        headers=_diag_headers(),
    )
    assert resp.status_code == 404
    _app_state.manager.execute_argv.assert_not_awaited()


def test_e2e_generic_execute_argv_still_blocks_python_c(diag_client):
    """Regression: the diagnostic bypass must not leak into execute-argv."""
    client, _app_state = diag_client
    resp = client.post(
        "/api/ssh/execute-argv",
        json={"session_id": "sid", "argv": ["python", "-c", "print(4)"]},
        headers=_diag_headers(),
    )
    assert resp.status_code == 403, resp.text
    _app_state.manager.execute_argv.assert_not_awaited()
