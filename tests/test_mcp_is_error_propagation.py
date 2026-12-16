"""Regression tests for MCP tool results always reporting isError=false.

FastMCP's own dict/tuple return-value handling (mcp.server.lowlevel
.server.Server.call_tool()'s generic conversion, and FunctionMetadata
.convert_result()) always sets isError=False for a plain dict or
(content, structured) tuple return -- it has no notion of this
codebase's own {"ok": bool, ...} envelope convention. Since every tool
here returns that envelope as a plain dict (via tool_success()/
tool_error()), a confirmed domain error like PROJECT_NOT_FOUND or
POLICY_DENIED (body has "ok": false and a structured "error") was still
reported to the MCP client as isError=false -- indistinguishable from
success without inspecting the body.

Fixed centrally in register_tool() (every tool passes through it): wraps
the function's return value into an actual mcp.types.CallToolResult with
isError explicitly set from the envelope's "ok" field. That's the one
return shape FastMCP passes through completely unchanged.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

MCP_DIR = str(Path(__file__).resolve().parents[1] / "examples" / "mcp_server")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)


class TestEnvelopeToCallToolResult:
    """Unit-level: the conversion helper itself."""

    def test_ok_true_maps_to_is_error_false(self) -> None:
        from examples.mcp_server.server import _envelope_to_call_tool_result

        envelope = {"ok": True, "tool": "t", "result": {"x": 1}, "error": None, "meta": {}}
        result = _envelope_to_call_tool_result(envelope)

        assert result.isError is False
        assert result.structuredContent == envelope

    def test_ok_false_maps_to_is_error_true(self) -> None:
        from examples.mcp_server.server import _envelope_to_call_tool_result

        envelope = {
            "ok": False,
            "tool": "t",
            "result": None,
            "error": {"code": "PROJECT_NOT_FOUND", "message": "x", "retryable": False},
            "meta": {},
        }
        result = _envelope_to_call_tool_result(envelope)

        assert result.isError is True
        assert result.structuredContent == envelope

    def test_delivery_verification_error_is_error_true_with_structured_content(self) -> None:
        """The structured candidate-delivery error envelope must reach the
        MCP client as isError=True with machine-actionable structuredContent
        (phase, contract SHAs, failed check, mutation flag) intact."""
        from examples.mcp_server.server import _envelope_to_call_tool_result
        from examples.mcp_server.tool_results import tool_error

        envelope = tool_error(
            "gitea_push_verified_commit",
            "CANDIDATE_CHECK_FAILED",
            "a required verification check failed with exit code 83",
            retryable=False,
            hint="Fix the failing check and re-issue the candidate delivery.",
            details={
                "phase": "candidate_check",
                "branch": "hardening/runtime-deploy",
                "expected_base_sha": "0" * 40,
                "expected_head_sha": "5" * 40,
                "failed_check": "ruff check .",
                "check_index": 1,
                "mutation_occurred": False,
                "required_checks": ["pytest -q", "ruff check ."],
            },
        )

        result = _envelope_to_call_tool_result(envelope)
        assert result.isError is True
        assert result.structuredContent["ok"] is False
        error = result.structuredContent["error"]
        assert error["code"] == "CANDIDATE_CHECK_FAILED"
        assert error["retryable"] is False
        assert error["hint"] == "Fix the failing check and re-issue the candidate delivery."
        details = error["details"]
        assert details["phase"] == "candidate_check"
        assert details["failed_check"] == "ruff check ."
        assert details["mutation_occurred"] is False
        assert details["expected_head_sha"] == "5" * 40


@pytest.mark.parametrize("phase,code", [
    ("candidate_check", "CANDIDATE_CHECK_FAILED"),
    ("verifier_env", "VERIFIER_ENV_UNAVAILABLE"),
    ("verifier_bootstrap", "VERIFIER_BOOTSTRAP_FAILED"),
])
def test_unproven_verifier_cleanup_never_recommends_retry(phase, code):
    from examples.mcp_server.candidate_verifier import CandidateVerificationError
    from examples.mcp_server.mcp_infra.adapters.remote import _delivery_verification_error

    result = _delivery_verification_error(
        tool="gitea_push_verified_commit", project="demo", owner="owner",
        repo="repo", destination_branch="fix/demo",
        expected_base_sha="a" * 40, expected_head_sha="b" * 40,
        allowed=["app.py"], checks=["true"],
        exc=CandidateVerificationError(
            "verification denied", code=code, phase=phase, retryable=False,
            details={"cleanup_observation": "unproven", "mutation_occurred": False},
        ),
    )
    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == code
    assert error["retryable"] is False
    assert error["details"]["cleanup_observation"] == "unproven"
    assert error["hint"] == "Reconcile the isolated verifier cleanup before considering another delivery attempt."


class TestRegisteredToolIsErrorViaRealFastMCP:
    """Integration-level: drive real tool functions through the actual
    FastMCP instance's call_tool(), the same path a real MCP client hits."""

    def test_successful_tool_call_is_error_false(self) -> None:
        from examples.mcp_server.server import mcp

        async def _call():
            return await mcp.call_tool("scan_command", {"command": "echo hi"})

        result = asyncio.run(_call())
        assert result.isError is False
        assert result.structuredContent["ok"] is True

    def test_real_error_tool_call_is_error_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """git_status is only registered in mcp_client mode; re-import the
        module fresh with that mode selected (should_register_tool() is
        evaluated once, at decoration time) and confirm a real ok=false
        tool result (unknown project -> gateway/config error) is reported
        as isError=True through the real FastMCP dispatch -- not the
        previous always-false behavior."""
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "mcp_client")
        saved_modules: dict[str, object] = {}
        for mod_name in list(sys.modules):
            if mod_name == "server" or mod_name.startswith("examples.mcp_server"):
                saved_modules[mod_name] = sys.modules.pop(mod_name)

        try:
            server = importlib.import_module("examples.mcp_server.server")

            def _deterministic_gateway_error(*args, **kwargs):
                raise server.GatewayClientError(
                    "project not found",
                    status_code=404,
                    body={"detail": "project not found"},
                )

            monkeypatch.setattr(
                server.client,
                "execute_project_command",
                _deterministic_gateway_error,
            )

            async def _call():
                return await server.mcp.call_tool(
                    "git_status", {"project": "this-project-does-not-exist-xyz"}
                )

            result = asyncio.run(_call())
            assert result.isError is True
            assert result.structuredContent["ok"] is False
        finally:
            for mod_name in [
                name
                for name in list(sys.modules)
                if (name == "server" or name.startswith("examples.mcp_server"))
                and name not in saved_modules
            ]:
                del sys.modules[mod_name]
            sys.modules.update(saved_modules)
            # Restoring sys.modules alone is insufficient: importing the fresh
            # server also rebinds parent-package attributes to fresh module
            # objects. Restore those attributes too so later tests and lazy
            # imports observe the same module identities collected earlier.
            for mod_name, module in saved_modules.items():
                if "." not in mod_name:
                    continue
                parent_name, _, attr = mod_name.rpartition(".")
                parent = sys.modules.get(parent_name)
                if parent is not None and getattr(parent, attr, None) is not module:
                    setattr(parent, attr, module)


@pytest.mark.asyncio
async def test_sync_mcp_tool_preserves_context_and_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextvars
    import threading

    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("context-boundary-contract")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    session_context = contextvars.ContextVar("mcp_test_session", default="missing")
    event_loop_thread = threading.get_ident()

    @tool_registry.register_tool("context_probe")
    def sync_context_probe() -> dict:
        return {
            "ok": session_context.get() == "bound",
            "result": {"worker_thread": threading.get_ident()},
        }

    token = session_context.set("bound")
    try:
        result = await isolated.call_tool("context_probe", {})
    finally:
        session_context.reset(token)

    assert result.isError is False
    assert result.structuredContent["ok"] is True
    assert result.structuredContent["result"]["worker_thread"] != event_loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_mode", ["off", "audit", "enforce"])
@pytest.mark.parametrize("scopes", [
    ["mcp:mail:read"],
    ["mcp:mail:send"],
    ["mcp:mail:read", "mcp:admin", "mcp:execute"],
    ["mcp:mail:future"],
])
async def test_mail_credentials_cannot_invoke_existing_tools(monkeypatch, scope_mode, scopes):
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken
    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    monkeypatch.setenv("MCP_SCOPE_ENFORCEMENT", scope_mode)
    isolated = FastMCP("mail-dispatch-boundary")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    calls = []

    @tool_registry.register_tool("execute_target_argv")
    def sync_tool() -> dict:
        calls.append("sync")
        return {"ok": True}

    @tool_registry.register_tool("postgres_select")
    async def async_tool() -> dict:
        calls.append("async")
        return {"ok": True}

    def context(scopes, token="synthetic"):
        return AuthenticatedUser(auth_info=AccessToken(
            token=token, client_id="mcp_static", scopes=scopes,
        ))

    reset = auth_context_var.set(context(scopes))
    try:
        for name in ("execute_target_argv", "postgres_select"):
            result = await isolated.call_tool(name, {})
            assert result.isError is True
            assert result.structuredContent["error"]["code"] == "POLICY_DENIED"
            assert result.structuredContent["error"]["details"]["policy"] == "mail_scope"
            assert result.structuredContent["error"]["details"]["mutation_occurred"] is False
        assert calls == []
    finally:
        auth_context_var.reset(reset)

    # A misclassified reserved token must also be denied.
    reset = auth_context_var.set(context(["mcp:admin", "mcp:execute", "mcp:postgres"], "mcp-mail-v1_synthetic"))
    try:
        for name in ("execute_target_argv", "postgres_select"):
            assert (await isolated.call_tool(name, {})).isError is True
        assert calls == []
    finally:
        auth_context_var.reset(reset)

    # Existing credentials retain the existing transport policy.
    reset = auth_context_var.set(context(["mcp:admin", "mcp:execute", "mcp:postgres"]))
    try:
        for name in ("execute_target_argv", "postgres_select"):
            assert (await isolated.call_tool(name, {})).isError is False
        assert calls == ["sync", "async"]
    finally:
        auth_context_var.reset(reset)


@pytest.mark.asyncio
async def test_sync_mcp_tool_worker_is_joined_on_anyio_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled MCP transport must not abandon an in-flight writer."""
    import threading

    import anyio
    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("cancelled-worker-join-contract")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    entered = threading.Event()
    release = threading.Event()
    completed: list[bool] = []

    @tool_registry.register_tool("writer_completion_probe")
    def writer() -> dict:
        entered.set()
        return {"ok": release.wait(1.5), "result": {"receipt": "committed"}}

    async def invoke() -> None:
        try:
            value = await isolated.call_tool("writer_completion_probe", {})
            completed.append(bool(value.structuredContent["ok"]))
        except BaseException:
            completed.append(False)
            raise

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(invoke)
            assert await asyncio.wait_for(
                asyncio.to_thread(entered.wait, 2.0), timeout=2.5
            )
            group.cancel_scope.cancel()
            release.set()
    finally:
        release.set()

    assert completed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("maintenance_tool", ["candidate_discard_untracked_files", "candidate_preserve_delivery_plan"])
async def test_batch_discard_excludes_other_real_mcp_invocations(monkeypatch, maintenance_tool):
    """Both directions of the maintenance admission must be fail-closed."""
    import threading

    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("candidate-maintenance-dispatch")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    writer_entered, writer_release = threading.Event(), threading.Event()
    batch_entered, batch_release = asyncio.Event(), asyncio.Event()
    invoked = []

    @tool_registry.register_tool("workspace_file_edit")
    def writer() -> dict:
        invoked.append("writer")
        writer_entered.set()
        return {"ok": writer_release.wait(3.0), "result": {}}

    @tool_registry.register_tool(maintenance_tool)
    async def batch() -> dict:
        invoked.append("batch")
        batch_entered.set()
        await batch_release.wait()
        return {"ok": True, "result": {}}

    @tool_registry.register_tool("gitea_push_verified_commit")
    async def push() -> dict:
        invoked.append("push")
        return {"ok": True, "result": {}}

    @tool_registry.register_tool("health")
    def health() -> dict:
        return {"ok": True, "result": {}}

    pending = asyncio.create_task(isolated.call_tool("workspace_file_edit", {}))
    try:
        assert await asyncio.to_thread(writer_entered.wait, 2.0)
        denied = await asyncio.wait_for(
            isolated.call_tool(maintenance_tool, {}), 0.8,
        )
        assert denied.isError is True
        assert denied.structuredContent["error"]["code"] == "WORKSPACE_CONTENDED"
        assert invoked == ["writer"]
    finally:
        writer_release.set()
        await asyncio.wait_for(pending, 3.0)

    cleanup = asyncio.create_task(isolated.call_tool(maintenance_tool, {}))
    try:
        await asyncio.wait_for(batch_entered.wait(), 2.0)
        for name in ("workspace_file_edit", "gitea_push_verified_commit", maintenance_tool):
            denied = await asyncio.wait_for(isolated.call_tool(name, {}), 0.8)
            assert denied.isError is True
            assert denied.structuredContent["error"]["code"] == "WORKSPACE_CONTENDED"
        assert invoked == ["writer", "batch"]
        assert (await isolated.call_tool("health", {})).isError is False
    finally:
        batch_release.set()
        assert (await asyncio.wait_for(cleanup, 2.0)).isError is False
    assert (await isolated.call_tool("gitea_push_verified_commit", {})).isError is False
    assert invoked == ["writer", "batch", "push"]


@pytest.mark.asyncio
async def test_cancelled_sync_writer_retains_shared_admission(monkeypatch):
    import threading

    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("candidate-maintenance-sync-cancellation")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    @tool_registry.register_tool("workspace_apply_patch")
    def writer() -> dict:
        entered.set()
        try:
            return {"ok": release.wait(3.0), "result": {}}
        finally:
            finished.set()

    @tool_registry.register_tool("candidate_discard_untracked_files")
    async def batch() -> dict:
        return {"ok": True, "result": {}}

    pending = asyncio.create_task(isolated.call_tool("workspace_apply_patch", {}))
    try:
        assert await asyncio.to_thread(entered.wait, 2.0)
        pending.cancel()
        await asyncio.sleep(0)
        denied = await asyncio.wait_for(
            isolated.call_tool("candidate_discard_untracked_files", {}), 0.8,
        )
        assert denied.isError is True
        assert denied.structuredContent["error"]["code"] == "WORKSPACE_CONTENDED"
        assert not finished.is_set()
    finally:
        release.set()
        try:
            await asyncio.wait_for(pending, 2.0)
        except asyncio.CancelledError:
            pass
    assert await asyncio.to_thread(finished.wait, 2.0)
    # The worker's finally block returns before its admission context exits.
    for _ in range(50):
        result = await isolated.call_tool("candidate_discard_untracked_files", {})
        if not result.isError:
            break
        await asyncio.sleep(0.01)
    assert result.isError is False


@pytest.mark.asyncio
async def test_cancelled_batch_mcp_transport_retains_admission_until_worker_finishes(monkeypatch):
    """Cancelling the caller must not reopen the write plane while a worker lives."""
    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("candidate-maintenance-cancellation")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    invoked = []

    @tool_registry.register_tool("candidate_discard_untracked_files")
    async def batch() -> dict:
        entered.set()
        await release.wait()
        finished.set()
        return {"ok": True, "result": {}}

    @tool_registry.register_tool("git_commit")
    async def commit() -> dict:
        invoked.append(True)
        return {"ok": True, "result": {}}

    pending = asyncio.create_task(isolated.call_tool("candidate_discard_untracked_files", {}))
    try:
        await asyncio.wait_for(entered.wait(), 2.0)
        pending.cancel()
        await asyncio.sleep(0)
        blocked = await isolated.call_tool("git_commit", {})
        assert blocked.isError is True
        assert blocked.structuredContent["error"]["code"] == "WORKSPACE_CONTENDED"
        assert not invoked
        assert not finished.is_set()
    finally:
        release.set()
        try:
            await asyncio.wait_for(pending, 2.0)
        except asyncio.CancelledError:
            pass
    await asyncio.wait_for(finished.wait(), 2.0)
    # Give the task completion callback its event-loop turn.
    await asyncio.sleep(0)
    assert (await isolated.call_tool("git_commit", {})).isError is False
    assert invoked == [True]


@pytest.mark.asyncio
async def test_sync_mcp_tool_does_not_starve_oauth_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocked synchronous SSH tools must not prevent unrelated OAuth work.

    A bounded worker gate models the live #25460 git_status stall. The
    event loop must release it; running the function inline cannot.
    """
    import threading

    from mcp.server.fastmcp import FastMCP

    from examples.mcp_server.mcp_infra import tool_registry

    isolated = FastMCP("event-loop-nonblocking-contract")
    monkeypatch.setattr(tool_registry.runtime, "get_mcp", lambda: isolated)
    monkeypatch.setattr(tool_registry, "should_register_tool", lambda _name: True)

    entered = threading.Event()
    release = threading.Event()

    @tool_registry.register_tool("sync_loop_probe")
    def slow_sync_tool() -> dict:
        entered.set()
        return {"ok": release.wait(1.0), "result": {"done": True}}

    # A direct Python call still uses the original function. The assertion
    # exercises only the FastMCP-protocol callable, not a mock dispatcher.
    async def invoke():
        return await isolated.call_tool("sync_loop_probe", {})

    task = asyncio.create_task(invoke())
    try:
        assert await asyncio.wait_for(
            asyncio.to_thread(entered.wait, 2.0), timeout=2.5
        ), "synchronous tool never started"
        release.set()
        result = await asyncio.wait_for(task, 2.0)
        assert result.structuredContent["ok"] is True
    finally:
        release.set()
        if not task.done():
            await asyncio.wait_for(task, 2.0)

