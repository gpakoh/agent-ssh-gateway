"""Independent acceptance tests for PR #1304 (issue #1119).

Goes through the REAL router -> validate_diagnostic_argv -> real access gate
-> real command policy (diagnostic=True) path via TestClient. Only the SSH
manager transport is stubbed (get_session / execute_argv); no mocking of the
router, policy, gate or validator.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

HEADERS = {"X-API-Key": "secret-42"}
SESSION = "sid-1304"


@pytest.fixture()
def client(monkeypatch):
    from app import state as _state
    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "api_auth_enabled", True)
    monkeypatch.setattr(settings, "api_key", "secret-42")
    monkeypatch.setattr(settings, "allowed_client_cidrs", "0.0.0.0/0,::1/128")
    monkeypatch.setattr(settings, "command_policy_mode", "enforce")
    # readonly: python/jq/uv are NOT readonly roots, so only the diagnostic
    # bypass (Gate 2 + Gate 3) can let these through.
    monkeypatch.setattr(settings, "command_policy_profile", "readonly")
    monkeypatch.setattr(settings, "access_control_enabled", False)
    monkeypatch.setattr(
        "app.auth_middleware.get_client_ip", lambda req, trusted: "127.0.0.1"
    )

    _state.audit_logger = MagicMock()
    _state.event_audit_logger = MagicMock()
    _state.audit_log_store = None
    _state.access_control_store = None
    _state.manager = MagicMock()
    session = MagicMock()
    session.owner_type = "master"
    session.owner_token_fingerprint = None
    _state.manager.get_session = AsyncMock(return_value=session)
    _state.manager.execute_argv = AsyncMock(
        return_value={"stdout": "4\n", "stderr": "", "exit_code": 0, "duration": 0.01}
    )
    return TestClient(app), _state


def _diag(client, argv, **kwargs):
    payload = {"session_id": SESSION, "argv": argv}
    payload.update(kwargs)
    return client[0].post("/api/ssh/execute-diagnostic", json=payload, headers=HEADERS)


def _assert_allowed(resp, state, *, timeout=5, command_str=None):
    assert resp.status_code == 200, (resp.status_code, resp.text)
    assert resp.json()["exit_code"] == 0
    state.manager.execute_argv.assert_awaited_once()
    call = state.manager.execute_argv.await_args
    assert call.kwargs["session_id"] == SESSION
    assert call.kwargs["stdin_data"] == b""
    assert call.kwargs["timeout"] == timeout
    if command_str is not None:
        assert call.kwargs["command_str"] == command_str


def _assert_denied(resp, state):
    assert resp.status_code in (403, 422), (resp.status_code, resp.text)
    state.manager.execute_argv.assert_not_awaited()


# ---------------------------------------------------------------------------
# ALLOW
# ---------------------------------------------------------------------------


def test_allow_python_c_print4_executes(client):
    resp = _diag(client, ["python", "-c", "print(4)"])
    _assert_allowed(resp, client[1], command_str="python -c 'print(4)'")


def test_allow_python_c_print_ok(client):
    resp = _diag(client, ["python3", "-c", "print('ok')"])
    _assert_allowed(resp, client[1], command_str="python3 -c 'print('\"'\"'ok'\"'\"')'")


def test_allow_python_c_1_plus_1_denied_by_ast(client):
    # AST is fail-closed: BinOp/Add is not in the allowed expression set.
    resp = _diag(client, ["python", "-c", "print(1+1)"])
    assert resp.status_code == 403, resp.text
    assert "denied" in resp.text.lower()
    client[1].manager.execute_argv.assert_not_awaited()


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "--version"],
        ["python3", "--version"],
        ["python3", "-V"],
        ["uv", "--version"],
        ["ruff", "--version"],
        ["mypy", "--version"],
        ["pytest", "--version"],
    ],
)
def test_allow_version_probes(client, argv):
    resp = _diag(client, argv)
    _assert_allowed(resp, client[1], command_str=" ".join(argv))


def test_allow_test_x(client):
    resp = _diag(client, ["test", "-x", "scripts/run.sh"])
    _assert_allowed(resp, client[1], command_str="test -x scripts/run.sh")


def test_allow_json_extract_python(client):
    resp = _diag(
        client,
        ["python", "-c", "import json; print(json.load(open('data/config.json'))['key'])"],
    )
    _assert_allowed(resp, client[1])


def test_allow_json_extract_jq(client):
    resp = _diag(client, ["jq", ".name", "pyproject.json"])
    _assert_allowed(resp, client[1], command_str="jq .name pyproject.json")


def test_allow_json_extract_jq_raw_flag(client):
    resp = _diag(client, ["jq", "-r", ".name", "data/config.json"])
    _assert_allowed(resp, client[1])


def test_allow_timeout_boundaries(client):
    for timeout in (1, 10):
        client[1].manager.execute_argv.reset_mock()
        resp = _diag(client, ["python", "-c", "print(4)"], timeout_s=timeout)
        _assert_allowed(resp, client[1], timeout=timeout)


# ---------------------------------------------------------------------------
# DENY — python -c AST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "import os; os.system('id')",
        "import subprocess",
        "import subprocess; subprocess.run(['ls'])",
        "eval('1')",
        "exec('print(1)')",
        "open('/etc/passwd').read()",
        "__import__('os')",
        "print(__builtins__)",
        "x = 1; print(x.__class__)",
        "print((x := 4))",
        "print([x for x in [1]])",
        "print(2+2)",
        "print('x'[1:2])",
        "import os; print(os.getcwd())",
        "import os; os.system('id')",
    ],
)
def test_deny_python_c_dangerous(client, code):
    resp = _diag(client, ["python", "-c", code])
    assert resp.status_code == 403, (code, resp.status_code, resp.text)
    assert "denied" in resp.text.lower()
    client[1].manager.execute_argv.assert_not_awaited()


def test_deny_python3_c_dangerous(client):
    resp = _diag(client, ["python3", "-c", "import os; os.system('id')"])
    assert resp.status_code == 403, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-u", "-c", "print(4)"],
        ["python", "-X", "dev", "-c", "print(4)"],
        ["python", "-m", "pytest", "--version"],
        ["python", "-m", "json.tool", "data/config.json"],
        ["python", "-c", "print(4)", "extra"],
        ["python", "script.py"],
    ],
)
def test_deny_python_extra_flags(client, argv):
    resp = _diag(client, argv)
    assert resp.status_code == 403, (argv, resp.status_code, resp.text)
    client[1].manager.execute_argv.assert_not_awaited()


# ---------------------------------------------------------------------------
# DENY — non-python roots, metachars, heredoc, redirect, caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "/tmp/x"],
        ["curl", "http://example.com"],
        ["pip", "install", "requests"],
        ["uv", "pip", "install", "requests"],
        ["bash", "-c", "ls"],
        ["python", "--version", "|", "cat"],
        ["python", "--version; rm -rf /"],
        ["python", "--version > /tmp/out"],
        ["python", "-c", "print(4) << EOF"],
        ["python", "-c", "print(4) > /tmp/out"],
        ["test", "-x", "a;b"],
        ["test", "-x", "/usr/bin/python"],
        ["jq", ".name", "/etc/passwd"],
        ["jq", ".name", "../secret.json"],
        ["./python", "--version"],
    ],
)
def test_deny_shell_and_non_allowlist(client, argv):
    resp = _diag(client, argv)
    _assert_denied(resp, client[1])


def test_deny_stdin_non_empty(client):
    resp = _diag(client, ["python", "-c", "print(4)"], stdin="payload")
    assert resp.status_code == 422, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


@pytest.mark.parametrize("timeout_s", [0, 11, 30])
def test_deny_timeout_out_of_range(client, timeout_s):
    resp = _diag(client, ["python", "-c", "print(4)"], timeout_s=timeout_s)
    assert resp.status_code == 422, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


def test_deny_argv_more_than_8(client):
    resp = _diag(client, ["test", "-x", "a", "b", "c", "d", "e", "f", "g"])
    assert resp.status_code == 422, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


def test_deny_argv_more_than_4096_bytes(client):
    resp = _diag(client, ["python", "-c", "print('" + "x" * 4100 + "')"])
    assert resp.status_code == 422, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


# ---------------------------------------------------------------------------
# REGRESSION — generic execute-argv must stay blocked
# ---------------------------------------------------------------------------


def test_regression_generic_execute_argv_blocks_python_c(client):
    resp = client[0].post(
        "/api/ssh/execute-argv",
        json={"session_id": SESSION, "argv": ["python", "-c", "print(4)"]},
        headers=HEADERS,
    )
    assert resp.status_code == 403, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


def test_regression_generic_execute_argv_blocks_uv_version(client):
    resp = client[0].post(
        "/api/ssh/execute-argv",
        json={"session_id": SESSION, "argv": ["uv", "--version"]},
        headers=HEADERS,
    )
    assert resp.status_code == 403, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


# ---------------------------------------------------------------------------
# REGRESSION — defect probes from the independent review of PR #1304 (#1119)
# ---------------------------------------------------------------------------


def test_regression_python_os_environ_denied(client):
    resp = _diag(client, ["python", "-c", "import os; print(os.environ)"])
    assert resp.status_code == 403, resp.text
    client[1].manager.execute_argv.assert_not_awaited()


def test_regression_jq_env_filter_denied(client):
    resp = _diag(client, ["jq", "-r", "env", "pyproject.json"])
    assert resp.status_code == 403, resp.text
    client[1].manager.execute_argv.assert_not_awaited()
