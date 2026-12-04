"""Tests for examples.mcp_server.server._gateway_error_message/_gateway_error_hint.

Regression coverage for a real bug found via a live GPT self-test report:
job_status (and every other tool going through run_tool's GatewayClientError
branch) put str(exc) straight into tool_error()'s message -- and str(exc)
is "GET {path} failed: {status} {response.text}" (see GatewayClient._get),
i.e. the raw HTTP method+path plus the *entire serialized JSON response
body* crammed into one string. tool_error()'s own redaction then mangles
the leading "GET {path}" into "[API]", producing something like
'[API] failed: 404 {"detail": {"code": "JOB_NOT_FOUND", "message": "Job
xyz not found", ...}}' instead of a clean "Job xyz not found". The gateway
already computes a clean message/hint inside the structured body; this
just wasn't being used.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
for _p in (str(MCP_SERVER_DIR), str(EXAMPLES_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@pytest.fixture(autouse=True)
def _set_auth_mode():
    with patch.dict(os.environ, {"MCP_AUTH_MODE": "oauth"}, clear=False):
        yield


def _make_job_not_found_exc():
    from examples.mcp_server.gateway_client import GatewayClientError

    raw_text = '{"detail": {"message": "Job xyz not found", "code": "JOB_NOT_FOUND", "retryable": false, "hint": "Use GET /api/jobs to list active jobs", "http_status": 404}}'
    return GatewayClientError(
        f"GET /api/jobs/xyz/status failed: 404 {raw_text}",
        status_code=404,
        body={
            "detail": {
                "message": "Job xyz not found",
                "code": "JOB_NOT_FOUND",
                "retryable": False,
                "hint": "Use GET /api/jobs to list active jobs",
                "http_status": 404,
            }
        },
    )


def test_gateway_error_message_prefers_structured_detail_message():
    from examples.mcp_server.server import _gateway_error_message

    exc = _make_job_not_found_exc()
    assert _gateway_error_message(exc) == "Job xyz not found"
    # Regression: the old str(exc)-based message embedded the raw JSON body.
    assert "detail" not in _gateway_error_message(exc)
    assert "GET /api/jobs" not in _gateway_error_message(exc)


def test_gateway_error_message_handles_flat_body():
    """SSHManagerError's handler returns a flat {message, code, ...} body
    with no "detail" wrapper -- must still extract the clean message."""
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.server import _gateway_error_message

    exc = GatewayClientError(
        "POST /api/ssh/execute failed: 404 {...}",
        status_code=404,
        body={"message": "Session not found", "code": "SESSION_NOT_FOUND", "retryable": False},
    )
    assert _gateway_error_message(exc) == "Session not found"


def test_gateway_error_message_falls_back_to_str_when_no_body():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.server import _gateway_error_message

    exc = GatewayClientError("GET /health failed: 502 Bad Gateway", status_code=502, body=None)
    assert _gateway_error_message(exc) == "GET /health failed: 502 Bad Gateway"


def test_gateway_error_hint_prefers_structured_detail_hint():
    from examples.mcp_server.server import _gateway_error_hint

    exc = _make_job_not_found_exc()
    # Regression: the gateway's REST hint ("Use GET /api/jobs...") must NOT
    # leak into the MCP surface — there is no such MCP command. JOB_NOT_FOUND
    # gets an MCP-native hint instead.
    hint = _gateway_error_hint(exc, "JOB_NOT_FOUND")
    assert "GET /api/jobs" not in hint
    assert "job_status" in hint


def test_cancel_agent_task_job_not_found_hint_preserves_worker_identity():
    from examples.mcp_server.server import _gateway_error_hint

    hint = _gateway_error_hint(
        _make_job_not_found_exc(), "JOB_NOT_FOUND", tool="cancel_agent_task"
    )
    assert "inspect_agent_task" in hint
    assert "do not" in hint.lower()
    assert "new job" not in hint.lower()


def test_gateway_error_hint_falls_back_for_file_not_found_with_no_body_hint():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.server import _gateway_error_hint

    exc = GatewayClientError("cannot read file: nope", status_code=404, body=None)
    assert (
        _gateway_error_hint(exc, "FILE_NOT_FOUND")
        == "The requested file does not exist at the specified path"
    )


def test_gateway_error_hint_none_when_nothing_available():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.server import _gateway_error_hint

    exc = GatewayClientError("boom", status_code=500, body=None)
    assert _gateway_error_hint(exc, "INTERNAL_ERROR") is None


def test_gateway_error_details_preserves_validation_errors():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_details

    exc = GatewayClientError(
        "POST /api/ssh/execute failed: 422 {...}",
        status_code=422,
        body={
            "message": "Request validation failed",
            "code": "VALIDATION_ERROR",
            "retryable": False,
            "errors": [{"field": "session_id", "error": "required", "type": "missing"}],
            "total_errors": 1,
        },
    )

    assert _gateway_error_details(exc) == {
        "errors": [{"field": "session_id", "error": "required", "type": "missing"}],
        "total_errors": 1,
    }


def test_gateway_error_details_preserves_rate_limit_retry_metadata():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_details

    exc = GatewayClientError(
        "POST /api/ssh/execute failed: 429 {...}",
        status_code=429,
        body={
            "detail": {
                "message": "Rate limit exceeded: 180 per 1 minute",
                "code": "RATE_LIMIT_EXCEEDED",
                "retryable": True,
                "details": {
                    "retry_after_seconds": 42,
                    "bucket_class": "master",
                    "operation_class": "execute",
                    "limit": "180 per 1 minute",
                },
            }
        },
    )

    assert _gateway_error_details(exc) == {
        "gateway_code": "RATE_LIMIT_EXCEEDED",
        "retry_after_seconds": 42,
        "bucket_class": "master",
        "operation_class": "execute",
        "limit": "180 per 1 minute",
    }


def test_flat_non_rate_limit_rest_hint_is_not_propagated():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_hint

    exc = GatewayClientError(
        "POST /api/ssh/execute failed: 404 {...}",
        status_code=404,
        body={
            "message": "Session not found",
            "code": "SESSION_NOT_FOUND",
            "retryable": False,
            "hint": "Create a session first via POST /api/ssh/connect",
        },
    )

    assert _gateway_error_hint(exc, "SESSION_NOT_FOUND") is None


def test_flat_rate_limit_error_gets_mcp_native_retry_hint_and_details():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import (
        _gateway_error_details,
        _gateway_error_hint,
    )

    exc = GatewayClientError(
        "POST /api/ssh/execute failed: 429 {...}",
        status_code=429,
        body={
            "message": "Rate limit exceeded: 600 per 1 minute",
            "code": "RATE_LIMIT_EXCEEDED",
            "retryable": True,
            "hint": "Reduce request frequency or batch/coalesce polling before retrying.",
            "details": {
                "retry_after_seconds": 60,
                "bucket_class": "master",
                "operation_class": "execute",
                "limit": "600 per 1 minute",
            },
        },
    )

    details = _gateway_error_details(exc)
    hint = _gateway_error_hint(exc, "RATE_LIMIT_EXCEEDED")

    assert details == {
        "gateway_code": "RATE_LIMIT_EXCEEDED",
        "retry_after_seconds": 60,
        "bucket_class": "master",
        "operation_class": "execute",
        "limit": "600 per 1 minute",
    }
    assert hint is not None
    assert "retry_after_seconds" in hint
    assert "agent_status" in hint
    assert "inspect_agent_task" in hint
    assert "schema discovery" in hint


@pytest.mark.parametrize(
    ("details", "has_numeric_wait"),
    [
        (None, False),
        ({}, False),
        ({"retry_after_seconds": True}, False),
        ({"retry_after_seconds": 86401}, False),
        ({"retry_after_seconds": 45}, True),
    ],
)
def test_rate_limit_hint_requires_verified_bounded_wait(details, has_numeric_wait):
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_hint

    body = {"code": "RATE_LIMIT_EXCEEDED", "retryable": True}
    if details is not None:
        body["details"] = details
    exc = GatewayClientError("throttled", status_code=429, body=body)

    hint = _gateway_error_hint(exc, "RATE_LIMIT_EXCEEDED")
    assert hint is not None
    assert ("error.details.retry_after_seconds" in hint) is has_numeric_wait
    assert "agent_status" in hint
    assert "schema discovery" in hint
    assert "PRIVATE-API-TOKEN" not in hint


def test_nonretryable_429_does_not_advertise_a_retry_even_with_numeric_hint():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_hint

    exc = GatewayClientError(
        "denied",
        status_code=429,
        body={
            "code": "RATE_LIMIT_EXCEEDED",
            "retryable": False,
            "hint": "secret=PRIVATE-API-TOKEN-NEVER-ECHO",
            "details": {"retry_after_seconds": 20},
        },
    )
    hint = _gateway_error_hint(exc, "RATE_LIMIT_EXCEEDED")
    assert hint is not None
    assert "do not retry" in hint.lower()
    assert "error.details.retry_after_seconds" not in hint
    assert "PRIVATE-API-TOKEN" not in hint


def test_session_capacity_hint_is_not_request_rate_retry_guidance():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_hint

    exc = GatewayClientError(
        "session capacity full",
        status_code=429,
        body={
            "code": "SESSION_LIMIT_EXCEEDED",
            "retryable": True,
            # A capacity estimate is not an HTTP request-rate lease.
            "details": {"retry_after_seconds": 180, "bucket_class": "session"},
        },
    )
    hint = _gateway_error_hint(exc, "SESSION_LIMIT_EXCEEDED")
    assert hint is not None
    assert "retry_after_seconds" not in hint
    assert "session" in hint.lower()
    assert "reuse" in hint.lower()
    assert "own" in hint.lower()


def test_capacity_tool_error_keeps_distinct_recovery_hint():
    from examples.mcp_server.mcp_infra.adapters import gateway as adapter

    def raise_capacity():
        raise adapter.GatewayClientError(
            "session capacity full",
            status_code=429,
            body={"code": "SESSION_LIMIT_EXCEEDED", "retryable": True},
        )

    result = adapter._run_gateway("connect", raise_capacity)
    assert result["ok"] is False
    assert result["error"]["code"] == "SESSION_LIMIT_EXCEEDED"
    hint = result["error"]["hint"]
    assert "retry_after_seconds" not in hint
    assert "reuse" in hint.lower()


def test_run_gateway_preserves_rate_limit_guidance(monkeypatch):
    from examples.mcp_server.mcp_infra.adapters import gateway as gateway_adapter

    def _raise():
        raise gateway_adapter.GatewayClientError(
            "GET /api/workspace/info failed: 429 {...}",
            status_code=429,
            body={
                "message": "Rate limit exceeded: 600 per 1 minute",
                "code": "RATE_LIMIT_EXCEEDED",
                "retryable": True,
                "hint": "Reduce request frequency before retrying.",
                "details": {
                    "retry_after_seconds": 60,
                    "bucket_class": "master",
                    "operation_class": "request",
                    "limit": "600 per 1 minute",
                },
            },
        )

    result = gateway_adapter._run_gateway("info", _raise)

    assert result["ok"] is False
    assert result["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert result["error"]["retryable"] is True
    assert result["error"]["details"] == {
        "gateway_code": "RATE_LIMIT_EXCEEDED",
        "retry_after_seconds": 60,
        "bucket_class": "master",
        "operation_class": "request",
        "limit": "600 per 1 minute",
    }
    assert "retry_after_seconds" in result["error"]["hint"]
    assert "agent_status" in result["error"]["hint"]


def test_gateway_transport_errors_get_recovery_hints():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import (
        _classify_gateway_error,
        _gateway_error_hint,
    )

    exc = GatewayClientError(
        "Gateway transport unavailable",
        body={"message": "Gateway transport unavailable", "code": "REMOTE_UNAVAILABLE", "retryable": True},
    )

    code, retryable = _classify_gateway_error(exc)

    assert code == "REMOTE_UNAVAILABLE"
    assert retryable is True
    assert _gateway_error_hint(exc, code)


def test_gateway_timeout_errors_get_recovery_hints():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import (
        _classify_gateway_error,
        _gateway_error_hint,
    )

    exc = GatewayClientError(
        "Gateway request timed out",
        body={"message": "Gateway request timed out", "code": "TIMEOUT", "retryable": True},
    )

    code, retryable = _classify_gateway_error(exc)

    assert code == "TIMEOUT"
    assert retryable is True
    assert _gateway_error_hint(exc, code)


def test_gateway_error_details_preserves_nested_job_status():
    from examples.mcp_server.gateway_client import GatewayClientError
    from examples.mcp_server.mcp_infra.gateway_errors import _gateway_error_details

    exc = GatewayClientError(
        "timeout",
        body={
            "detail": {
                "code": "TIMEOUT",
                "retryable": True,
                "details": {"attempt": 2},
                "job_id": "job-1",
                "status": "running",
                "wait_timed_out": True,
            }
        },
    )

    assert _gateway_error_details(exc) == {
        "attempt": 2,
        "job_id": "job-1",
        "status": "running",
        "wait_timed_out": True,
    }


@pytest.mark.asyncio
async def test_job_cancel_protocol_preserves_gateway_error(monkeypatch):
    from gateway_client import GatewayClientError

    from examples.mcp_server.mcp_infra.adapters import gateway as gateway_adapter

    class Client:
        def cancel_job(self, job_id: str) -> dict[str, str]:
            raise GatewayClientError(
                "POST /api/jobs/job-1/cancel failed: 404 {...}",
                status_code=404,
                body={
                    "detail": {
                        "code": "JOB_NOT_FOUND",
                        "message": "Job job-1 not found",
                        "retryable": False,
                    }
                },
            )

    monkeypatch.setattr(gateway_adapter, "_server_client", lambda: Client())

    result = await gateway_adapter.gateway_job_cancel_protocol("job-1")

    assert result["ok"] is False
    assert result["error"]["message"] == "Job job-1 not found"
    assert "POST /api" not in result["error"]["message"]


@pytest.mark.asyncio
async def test_job_cancel_protocol_returns_cancel_status(monkeypatch):
    from examples.mcp_server.mcp_infra.adapters import gateway as gateway_adapter

    class Client:
        def cancel_job(self, job_id: str) -> dict[str, str]:
            return {"status": "cancelling", "job_id": job_id}

    async def reconcile(job_id, data):
        return data

    monkeypatch.setattr(gateway_adapter, "_server_client", lambda: Client())
    monkeypatch.setattr(gateway_adapter, "_reconcile_fleet_result", reconcile)

    result = await gateway_adapter.gateway_job_cancel_protocol("job-1")

    assert result["ok"] is True
    assert result["result"] == {"status": "cancelling", "job_id": "job-1"}


@pytest.mark.asyncio
async def test_job_cancel_protocol_preserves_not_cancellable_conflict(monkeypatch):
    from gateway_client import GatewayClientError

    from examples.mcp_server.mcp_infra.adapters import gateway as gateway_adapter

    class Client:
        def cancel_job(self, job_id: str) -> dict[str, str]:
            raise GatewayClientError(
                "POST /api/jobs/job-1/cancel failed: 409 {...}",
                status_code=409,
                body={
                    "detail": {
                        "code": "JOB_NOT_CANCELLABLE",
                        "message": "Cannot cancel job with status: ambiguous",
                        "retryable": False,
                    }
                },
            )

    monkeypatch.setattr(gateway_adapter, "_server_client", lambda: Client())

    result = await gateway_adapter.gateway_job_cancel_protocol("job-1")

    assert result["ok"] is False
    assert result["error"]["code"] == "JOB_NOT_CANCELLABLE"
    assert result["error"]["message"] == "Cannot cancel job with status: ambiguous"


class TestJobStatusEndToEnd:
    """Feeds a realistic GatewayClientError through the real run_tool()
    path (via gateway_job_status) to prove the fix reaches an actual tool,
    not just the two helper functions in isolation.
    """

    def test_job_status_not_found_produces_clean_contract_v1_error(self, monkeypatch):
        from examples.mcp_server import server as mcp_server_mod

        # server.py's own except-clause does `isinstance(exc, GatewayClientError)`
        # against its own bare top-level import (`from gateway_client import
        # GatewayClientError`, since examples/mcp_server is on sys.path) --
        # constructing the exception via the `examples.mcp_server.gateway_client`
        # dotted path instead loads a second, distinct class object with the
        # same name, and the isinstance check would silently fail. Use the
        # class object server.py itself imported, to match its real identity.
        def _raise(job_id):
            raise mcp_server_mod.GatewayClientError(
                'GET /api/jobs/xyz/status failed: 404 {"detail": {"message": "Job xyz not found", "code": "JOB_NOT_FOUND", "retryable": false, "hint": "Use GET /api/jobs to list active jobs", "http_status": 404}}',
                status_code=404,
                body={
                    "detail": {
                        "message": "Job xyz not found",
                        "code": "JOB_NOT_FOUND",
                        "retryable": False,
                        "hint": "Use GET /api/jobs to list active jobs",
                        "http_status": 404,
                    }
                },
            )

        monkeypatch.setattr(mcp_server_mod.client, "job_status", _raise)

        result = mcp_server_mod.gateway_job_status("xyz")
        assert result["ok"] is False
        assert result["error"]["code"] == "JOB_NOT_FOUND"
        assert result["error"]["message"] == "Job xyz not found"
        # Regression: MCP hint must not leak the REST endpoint (no such MCP
        # command exists).
        assert result["error"]["hint"] != "Use GET /api/jobs to list active jobs"
        assert "job_status" in result["error"]["hint"]
        assert result["error"]["retryable"] is False
        # Regression: no transport garbage (raw JSON blob, [API] placeholder).
        assert "detail" not in result["error"]["message"]
        assert "[API]" not in result["error"]["message"]


class TestRunTestsAsyncSubmit:
    """run_tests must submit the pytest job and return its job_id
    immediately (async) instead of synchronously waiting out the full
    suite (audit finding: run_tests unusable for a full suite — it
    blocks and times out with neither result nor job_id). The caller
    then polls with gateway_job_status / gateway_job_result. The
    targeted run_pytest path keeps its synchronous wait; run_tests is
    the full-suite tool.
    """

    @pytest.mark.asyncio
    async def test_registered_run_tests_schema_accepts_optional_selected_targets(self, monkeypatch):
        """Check the FastMCP contract, not only direct Python adapter calls."""
        from mcp.server.fastmcp import FastMCP

        from examples.mcp_server.mcp_infra.adapters import gateway

        mcp = FastMCP("run-tests-target-schema")

        def register(name):
            def decorator(fn):
                if name == "run_tests":
                    mcp.add_tool(fn, name=name)
                return fn
            return decorator

        monkeypatch.setattr(gateway, "register_tool", register)
        gateway.register_all()
        tools = await mcp.list_tools()
        schema = next(tool.inputSchema for tool in tools if tool.name == "run_tests")
        assert schema["required"] == ["project"]
        assert schema["properties"]["target"]["default"] is None
        variants = schema["properties"]["target"]["anyOf"]
        assert {variant["type"] for variant in variants} == {"string", "array", "null"}
        assert next(variant for variant in variants if variant["type"] == "array")["items"] == {
            "type": "string",
        }
        args = mcp._tool_manager.get_tool("run_tests").fn_metadata.arg_model
        assert args.model_validate({"project": "demo"}).target is None
        for target in ("tests/test_example.py::test_case", ["tests/test_example.py", "tests/test_other.py"]):
            assert args.model_validate({"project": "demo", "target": target}).target == target

    def test_run_tests_returns_job_id_immediately(self, monkeypatch):
        from pathlib import Path

        import mcp_client_tools

        from examples.mcp_server import server as mcp_server_mod

        monkeypatch.setattr(mcp_client_tools, "_resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr(mcp_client_tools, "_project_has_uv_lock", lambda _: True)

        calls = {"n": 0}

        def _execute_raw(cmd, **kw):
            calls["n"] += 1
            return {"job_id": f"j{calls['n']}"}

        def _wait_job(job_id, **kw):
            # Only the quick "command -v uv" probe may be waited on in this
            # locked-project path; the pytest job must never be synchronously
            # waited on by run_tests.
            if job_id == "j1":
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
            raise AssertionError(f"run_tests must not wait_job on {job_id}")

        monkeypatch.setattr(mcp_server_mod.client, "execute_raw", _execute_raw)
        monkeypatch.setattr(mcp_server_mod.client, "wait_job", _wait_job)

        result = mcp_server_mod.gateway_run_tests("proj")

        assert result["ok"] is True
        assert result["result"]["job_id"] == "j2"
        assert result["result"]["status"] == "running"
        assert "job_status" in result["meta"]["warnings"][0]

    @pytest.mark.parametrize("target", ["tests/test_example.py::test_case", ["tests/test_example.py::test_case", "tests/test_other.py"]])
    @pytest.mark.parametrize("locked", [True, False])
    def test_run_tests_targets_only_requested_checks(self, monkeypatch, tmp_path, target, locked):
        import mcp_client_tools

        from examples.mcp_server import server as mcp_server_mod

        (tmp_path / "tests").mkdir()
        for name in ("test_example.py", "test_other.py"):
            (tmp_path / "tests" / name).touch()
        monkeypatch.setattr(mcp_client_tools, "_resolve_project", lambda _: tmp_path)
        monkeypatch.setattr(mcp_client_tools, "_project_has_uv_lock", lambda _: locked)
        submitted = []

        def execute_raw(cmd, **kw):
            if cmd == "command -v uv":
                return {"job_id": "precheck"}
            assert locked
            submitted.append(kw["stdin"])
            return {"job_id": "selected"}

        def execute_fallback(project, script):
            assert not locked
            submitted.append(script)
            return {"job_id": "selected"}

        def wait_job(job_id, **kw):
            assert job_id == "precheck", "must not wait for the test job"
            return {"exit_code": 0}

        monkeypatch.setattr(mcp_server_mod.client, "execute_raw", execute_raw)
        monkeypatch.setattr(mcp_server_mod.client, "execute_project_script_async", execute_fallback)
        monkeypatch.setattr(mcp_server_mod.client, "wait_job", wait_job)
        result = mcp_server_mod.gateway_run_tests("proj", target=target)
        assert result["ok"] is True
        assert result["result"]["job_id"] == "selected"
        assert len(submitted) == 1
        assert "tests/test_example.py::test_case" in submitted[0]
        assert ("tests/test_other.py" in submitted[0]) == isinstance(target, list)

    @pytest.mark.parametrize(("target", "code"), [
        ("../outside.py", "POLICY_DENIED"),
        ("tests/missing.py", "INVALID_INPUT"),
        ("--help", "INVALID_INPUT"),
        ("/--help", "INVALID_INPUT"),
        ("/tests/test_example.py", "INVALID_INPUT"),
        ("", "INVALID_INPUT"),
        ([], "INVALID_INPUT"),
        (["tests", "-k"], "INVALID_INPUT"),
        ([" "], "INVALID_INPUT"),
    ])
    def test_run_tests_invalid_target_never_submits(self, monkeypatch, tmp_path, target, code):
        import mcp_client_tools

        from examples.mcp_server import server as mcp_server_mod

        monkeypatch.setattr(mcp_client_tools, "_resolve_project", lambda _: tmp_path)

        def unexpected(*args, **kwargs):
            raise AssertionError("invalid target reached the execution plane")

        monkeypatch.setattr(mcp_server_mod.client, "execute_raw", unexpected)
        monkeypatch.setattr(mcp_server_mod.client, "execute_project_script_async", unexpected)
        result = mcp_server_mod.gateway_run_tests("proj", target=target)
        assert result["ok"] is False
        assert result["error"]["code"] == code

    @pytest.mark.parametrize("async_run", [True, False])
    def test_pytest_node_id_cannot_follow_source_symlink_outside_project(
        self, monkeypatch, tmp_path, async_run,
    ):
        import mcp_client_tools

        from examples.mcp_server import server as mcp_server_mod

        project = tmp_path / "project"
        project.mkdir()
        outside = tmp_path / "test_outside.py"
        outside.touch()
        (project / "test_link.py").symlink_to(outside)
        monkeypatch.setattr(mcp_client_tools, "_resolve_project", lambda _: project)

        def unexpected(*args, **kwargs):
            raise AssertionError("out-of-project node ID reached the execution plane")

        monkeypatch.setattr(mcp_server_mod.client, "execute_raw", unexpected)
        monkeypatch.setattr(mcp_server_mod.client, "execute_project_script_async", unexpected)
        runner = mcp_server_mod.gateway_run_tests if async_run else mcp_server_mod.gateway_run_pytest
        result = runner("proj", target="test_link.py::test_case")
        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"

    def test_run_pytest_keeps_sync_wait_timeout_surface(self, monkeypatch):
        """The targeted run_pytest path keeps waiting; a suite that
        outlives the window still surfaces a job_id-bearing WAIT_TIMEOUT
        error (regression guard for the previous fix)."""
        from pathlib import Path

        import mcp_client_tools

        from examples.mcp_server import server as mcp_server_mod

        monkeypatch.setattr(mcp_client_tools, "_resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr(mcp_client_tools, "_project_has_uv_lock", lambda _: True)

        calls = {"n": 0}

        def _execute_raw(cmd, **kw):
            calls["n"] += 1
            return {"job_id": f"j{calls['n']}"}

        def _wait_job(job_id, **kw):
            if job_id == "j1":
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
            raise mcp_server_mod.GatewayClientError(
                f"Job {job_id} did not finish before timeout",
                body={"job_id": job_id, "status": "running", "wait_timed_out": True},
            )

        monkeypatch.setattr(mcp_server_mod.client, "execute_raw", _execute_raw)
        monkeypatch.setattr(mcp_server_mod.client, "wait_job", _wait_job)

        result = mcp_server_mod.gateway_run_pytest("proj", "tests/test_x.py")

        assert result["ok"] is False
        assert result["error"]["code"] == "WAIT_TIMEOUT"
        assert result["error"]["retryable"] is True
        assert result["error"]["details"]["job_id"] == "j2"
        assert "job_status" in result["error"]["hint"]


class TestExecuteArgvGatewayErrorContract:
    def test_execute_argv_preserves_session_not_found_contract(self, monkeypatch):
        """Regression: gateway_execute_argv used to bypass run_tool's
        GatewayClientError classifier and returned TOOL_EXECUTION_FAILED with
        a redacted raw REST JSON blob instead of SESSION_NOT_FOUND.
        """
        from examples.mcp_server import server as mcp_server_mod

        def _raise(**_kwargs):
            raise mcp_server_mod.GatewayClientError(
                'POST /api/ssh/execute-argv failed: 404 {"message":"Session not found"}',
                status_code=404,
                body={
                    "message": "Session not found",
                    "code": "SESSION_NOT_FOUND",
                    "retryable": False,
                    "hint": "Create a session first via /api/ssh/connect",
                    "http_status": 404,
                },
            )

        monkeypatch.setattr(mcp_server_mod.client, "execute_argv", _raise)

        result = mcp_server_mod.gateway_execute_argv("dead-session", ["git", "status"])

        assert result["ok"] is False
        assert result["error"]["code"] == "SESSION_NOT_FOUND"
        assert result["error"]["message"] == "Session not found"
        assert result["error"]["retryable"] is False
        assert "TOOL_EXECUTION_FAILED" not in result["error"]["message"]
        assert "[API]" not in result["error"]["message"]
        assert "detail" not in result["error"]["message"]

    def test_execute_argv_preserves_wait_timeout_job_id(self, monkeypatch):
        from examples.mcp_server import server as mcp_server_mod

        def _raise(**_kwargs):
            raise mcp_server_mod.GatewayClientError(
                "Job j-timeout did not finish before timeout",
                body={"job_id": "j-timeout", "status": "running", "wait_timed_out": True},
            )

        monkeypatch.setattr(mcp_server_mod.client, "execute_argv", _raise)

        result = mcp_server_mod.gateway_execute_argv("sid", ["sleep", "60"], timeout_s=1)

        assert result["ok"] is False
        assert result["error"]["code"] == "WAIT_TIMEOUT"
        assert result["error"]["retryable"] is True
        assert result["error"]["details"]["job_id"] == "j-timeout"
        assert "job_status" in result["error"]["hint"]


class TestManualGatewayAdapterErrorPropagation:
    """Manual GatewayClientError catch blocks must preserve structured codes.

    These adapters cannot rely on run_tool() to classify GatewayClientError,
    so they must use the same shared helper instead of emitting generic
    TOOL_EXECUTION_FAILED with a redacted REST JSON blob.
    """

    def test_execute_argv_preserves_session_not_found(self, monkeypatch):
        from examples.mcp_server import server as mcp_server_mod

        def _raise(**kwargs):
            raise mcp_server_mod.GatewayClientError(
                'POST /api/ssh/execute failed: 404 {"message":"Session not found"}',
                status_code=404,
                body={
                    "message": "Session not found",
                    "code": "SESSION_NOT_FOUND",
                    "retryable": False,
                },
            )

        monkeypatch.setattr(mcp_server_mod.client, "execute_argv", _raise)

        result = mcp_server_mod.gateway_execute_argv("old-session", ["pwd"])

        assert result["ok"] is False
        assert result["error"]["code"] == "SESSION_NOT_FOUND"
        assert result["error"]["message"] == "Session not found"
        assert "[API]" not in result["error"]["message"]
        assert "POST /api" not in result["error"]["message"]

    def test_apply_patch_preserves_structured_gateway_error(self, monkeypatch):
        from examples.mcp_server import server as mcp_server_mod

        def _raise(**kwargs):
            raise mcp_server_mod.GatewayClientError(
                'POST /api/projects/apply-patch failed: 403 {"detail":{"message":"Workspace is read-only"}}',
                status_code=403,
                body={
                    "detail": {
                        "message": "Workspace is read-only",
                        "code": "WORKSPACE_READONLY",
                        "retryable": False,
                    }
                },
            )

        monkeypatch.setattr(mcp_server_mod.client, "apply_patch", _raise)

        result = mcp_server_mod.gateway_apply_patch(
            session_id="sid",
            project="proj",
            patch="diff --git a/a b/a\n",
            expected_hashes={},
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "PERMISSION_DENIED"
        assert result["error"]["message"] == "Workspace is read-only"
        assert "[API]" not in result["error"]["message"]
        assert "POST /api" not in result["error"]["message"]

    def test_job_wait_preserves_clean_wait_timeout_message_and_details(self, monkeypatch):
        from examples.mcp_server import server as mcp_server_mod

        def _raise(job_id, **kwargs):
            raise mcp_server_mod.GatewayClientError(
                f"GET /api/jobs/{job_id}/wait failed: 504 {{...}}",
                status_code=504,
                body={
                    "message": "Job j1 did not finish before timeout",
                    "code": "GATEWAY_TIMEOUT",
                    "retryable": True,
                    "job_id": "j1",
                    "wait_timed_out": True,
                },
            )

        monkeypatch.setattr(mcp_server_mod.client, "wait_job", _raise)

        result = mcp_server_mod.gateway_job_wait("j1", timeout_sec=1)

        assert result["ok"] is False
        assert result["error"]["code"] == "WAIT_TIMEOUT"
        assert result["error"]["message"] == "Job j1 did not finish before timeout"
        assert result["error"]["details"]["job_id"] == "j1"
        assert result["error"]["retryable"] is True
