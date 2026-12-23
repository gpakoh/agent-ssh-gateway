"""Tests for the bounded read-only MCP ``execute_diagnostic`` tool (#1119).

The diagnostic validator runs locally in the gateway adapter before any
network call: an allowlisted argv is forwarded to the existing
``execute_argv`` path with a capped timeout; anything else returns a typed
``DIAGNOSTIC_DENIED`` error and never reaches the server.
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
    client.execute_argv.return_value = {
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
]


@pytest.mark.parametrize("argv", ALLOW_CASES)
def test_allowlist_forwards_to_execute_argv(wired, fake_client, argv):
    result = _diagnostic(wired, argv)

    assert result["ok"] is True, result
    assert result["tool"] == "execute_diagnostic"
    assert result["result"]["exit_code"] == 0
    assert result["result"]["stdout"] == "3.12.2"
    fake_client.execute_argv.assert_called_once_with(
        argv=argv,
        stdin="",
        timeout_s=5,
        session_id="sid-1",
    )


def test_allowlist_honours_capped_timeout(wired, fake_client):
    result = _diagnostic(wired, ["uv", "--version"], timeout_s=10)

    assert result["ok"] is True
    fake_client.execute_argv.assert_called_once_with(
        argv=["uv", "--version"], stdin="", timeout_s=10, session_id="sid-1"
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
    fake_client.execute_argv.assert_called_once()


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
    fake_client.execute_argv.assert_not_called()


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
    fake_client.execute_argv.assert_not_called()


def test_gateway_client_error_is_classified(wired, fake_client):
    from gateway_client import GatewayClientError

    def _raise(**_kwargs):
        raise GatewayClientError(
            'POST /api/ssh/execute-argv failed: 404 {"message":"Session not found"}',
            status_code=404,
            body={
                "message": "Session not found",
                "code": "SESSION_NOT_FOUND",
                "retryable": False,
            },
        )

    fake_client.execute_argv.side_effect = _raise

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
