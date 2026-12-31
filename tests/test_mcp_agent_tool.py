"""Tests for agent_tools — gateway_project_run_agent routing.

project_run_agent's opencode dispatch (and opencode_tools.py's
project_run_opencode) run real --dangerously-skip-permissions execution
-- the earlier "C3" hard block was deliberately lifted so run_agent/
run_opencode can actually launch opencode, including async_submit=True
for fleet mode (launch several agents without blocking, poll each job_id
independently). Both tools remain gated by write-mode
(assert_handoff_write_allowed) and by tool-mode registration
(run_agent/run_opencode excluded from mcp_client/mcp_client_write's tool
sets) at the server.py/tool_modes.py layer -- not tested here.
"""

from __future__ import annotations

import base64
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from examples.mcp_server.agent_backend_router import AgentBackendRouter
from examples.mcp_server.agent_tools import CommandPolicyError as AgentCommandPolicyError
from examples.mcp_server.agent_tools import project_run_agent

CommandPolicyError = AgentCommandPolicyError

TASK_ID = "test-agent-001"
TASKS_REL = ".ai-bridge/tasks"
TD = f"{TASKS_REL}/{TASK_ID}"

def test_read_agent_log_redacts_obvious_secrets(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setattr(
        agent_adapter,
        "_read_agent_log_tail",
        lambda *args, **kwargs: {
            "stdout": "password=hunter2\ntoken=abc123\nworking\n",
            "stderr": "",
            "exit_code": 0,
            "truncated": False,
        },
    )

    result = agent_adapter.gateway_read_agent_log("test", TASK_ID, tail_lines=20)

    assert result["ok"] is True
    assert "hunter2" not in result["result"]["stdout"]
    assert "abc123" not in result["result"]["stdout"]
    assert "[REDACTED]" in result["result"]["stdout"]
    assert result["meta"]["redacted"] is True


def test_read_agent_artifact_wraps_bounded_redacted_helper(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    captured: dict[str, object] = {}

    def fake_read_artifact(*args, **kwargs):
        captured.update(kwargs)
        return {
            "artifact": "report",
            "filename": "agent-report.md",
            "available": True,
            "stdout": "token=abc123\nreport\n",
            "stderr": "",
            "exit_code": 0,
            "truncated": False,
            "redacted": False,
        }

    monkeypatch.setattr(agent_adapter, "_read_agent_artifact_tail", fake_read_artifact)

    result = agent_adapter.gateway_read_agent_artifact(
        "test", TASK_ID, artifact="report", tail_lines=20, max_bytes=1024
    )

    assert result["ok"] is True
    assert captured["project"] == "test"
    assert captured["task_id"] == TASK_ID
    assert captured["artifact"] == "report"
    assert captured["tail_lines"] == 20
    assert captured["max_bytes"] == 1024
    assert "abc123" not in result["result"]["stdout"]
    assert "[REDACTED]" in result["result"]["stdout"]
    assert result["meta"]["redacted"] is True




def test_inspect_agent_task_redacts_status_and_log(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setattr(
        agent_adapter,
        "_inspect_agent_task",
        lambda *args, **kwargs: {
            "project": "test",
            "task_id": TASK_ID,
            "exists": True,
            "status": "running",
            "verdict": "running",
            "terminal": False,
            "likely_hung": False,
            "status_text": "Status: running\npassword=hunter2\n",
            "log": {
                "stdout": "token=abc123\nworking\n",
                "stderr": "",
                "truncated": False,
                "tail_lines": 20,
            },
        },
    )

    result = agent_adapter.gateway_inspect_agent_task("test", TASK_ID, tail_lines=20)

    assert result["ok"] is True
    rendered = repr(result["result"])
    assert "hunter2" not in rendered
    assert "abc123" not in rendered
    assert "[REDACTED]" in rendered
    assert result["meta"]["redacted"] is True



def test_retry_agent_task_prepares_new_task(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter
    import examples.mcp_server.server as server_mod

    client = MagicMock()
    client.execute_project_command.return_value = {"exit_code": 0, "stdout": "", "stderr": ""}
    client.execute_project_script.return_value = {"exit_code": 0, "stdout": "", "stderr": ""}
    client.job_status.return_value = {"status": "cancelled", "job_id": "job-1"}
    monkeypatch.setattr(server_mod, "get_gateway_client", lambda: client, raising=False)

    monkeypatch.setattr(
        agent_adapter,
        "_prepare_agent_task_retry",
        lambda run_cmd, run_script, **kwargs: {
            "exit_code": 0,
            "stdout": "prepared",
            "stderr": "",
            "kwargs": kwargs,
        },
    )

    result = agent_adapter.gateway_retry_agent_task(
        "test",
        "source-task-001",
        "retry-task-001",
        continuation_prompt="Продолжай",
    )

    assert result["ok"] is True
    assert result["result"]["kwargs"]["project"] == "test"
    assert result["result"]["kwargs"]["source_task_id"] == "source-task-001"
    assert result["result"]["kwargs"]["retry_task_id"] == "retry-task-001"
    assert result["result"]["kwargs"]["continuation_prompt"] == "Продолжай"
    assert result["result"]["kwargs"]["trusted_never_submitted"] is False
    assert result["result"]["kwargs"]["trusted_retry_seed"] is None


def test_cancel_agent_task_uses_bound_attempt_job(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    cancelled: list[str] = []

    class Client:
        def cancel_job(self, job_id: str) -> dict[str, str]:
            cancelled.append(job_id)
            return {"status": "cancelling", "job_id": job_id}

    monkeypatch.setattr(agent_adapter, "_server_client", lambda: Client())
    monkeypatch.setattr(
        agent_adapter,
        "run_project_command",
        lambda _client, _project, command: (
            {"stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": "", "exit_code": 0}
            if command.startswith("ls -ld -- ")
            else {
                "stdout": json.dumps({"attempt_id": "attempt-1", "fingerprint": "fp", "job_id": "job-1"}),
                "stderr": "",
                "exit_code": 0,
            }
        ),
    )

    result = agent_adapter.gateway_cancel_agent_task("test", TASK_ID)

    assert result["ok"] is True
    assert cancelled == ["job-1"]
    assert result["result"]["status"] == "cancelling"


def test_cancel_agent_task_rejects_unconfirmed_gateway_ack(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setattr(
        agent_adapter,
        "_cancel_agent_task",
        lambda *args, **kwargs: {
            "status": "unconfirmed",
            "task_id": TASK_ID,
            "job_id": "job-1",
            "cancel_requested": False,
            "worker_termination_proven": False,
            "replacement_allowed_now": False,
        },
    )

    result = agent_adapter.gateway_cancel_agent_task("test", TASK_ID)
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["replacement_allowed_now"] is False


def test_cancel_agent_task_404_never_recommends_replacing_worker(monkeypatch):
    from gateway_client import GatewayClientError

    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    class Client:
        def cancel_job(self, job_id):
            raise GatewayClientError(
                "POST cancel failed: 404 JOB_NOT_FOUND",
                status_code=404,
                body={"detail": {
                    "code": "JOB_NOT_FOUND",
                    "message": "Job not found",
                    "retryable": False,
                }},
            )

    monkeypatch.setattr(agent_adapter, "_server_client", lambda: Client())
    monkeypatch.setattr(
        agent_adapter,
        "run_project_command",
        lambda _client, _project, command: (
            {"stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": "", "exit_code": 0}
            if command.startswith("ls -ld -- ")
            else {
                "stdout": json.dumps({"attempt_id": "attempt-1", "fingerprint": "fp", "job_id": "job-1"}),
                "stderr": "", "exit_code": 0,
            }
        ),
    )
    result = agent_adapter.gateway_cancel_agent_task("test", TASK_ID)
    assert result["ok"] is False
    assert result["error"]["code"] == "JOB_NOT_FOUND"
    assert result["error"]["retryable"] is False
    assert "inspect_agent_task" in result["error"]["hint"]
    assert "new job" not in result["error"]["hint"]


def test_read_agent_diff_returns_hash_of_exact_review_text(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    patch = "diff --git a/a.py b/a.py\n+approved\n"
    monkeypatch.setattr(
        agent_adapter,
        "_read_agent_task_file",
        lambda *args, **kwargs: {
            "stdout": patch,
            "stderr": "",
            "exit_code": 0,
        },
    )

    result = agent_adapter.gateway_read_agent_diff("test", TASK_ID)

    assert result["ok"] is True
    assert result["result"]["stdout"] == patch
    assert result["result"]["sha256"] == hashlib.sha256(patch.encode("utf-8")).hexdigest()



# ── helpers ─────────────────────────────────────────────────────────────────


def _make_task_json(agent: str = "auto", allowed: list[str] | None = None, **extra) -> str:
    if allowed is None:
        allowed = ["opencode"]
    data: dict[str, object] = {
        "agent": agent,
        "allowed_backends": allowed,
        "worktree_path": "../agent-worktrees/test-agent-001",
    }
    data.update(extra)
    return json.dumps(data)


def _make_run_cmd(
    task_json: str = "{}",
    exit_code: int = 0,
    stdout: str = "",
    stderr: str = "",
    current_plan: str = "# Plan\n\n1. Do the thing",
) -> MagicMock:
    """Create a run_cmd mock that returns task.json for cat and plan for other.

    Also serves as the fallback script executor (project_run_agent falls
    back to run_cmd when run_script isn't provided) -- its catch-all
    branch doesn't inspect command content, so it works for both the
    single-line plan/task.json reads and the multi-line opencode script.
    """

    def fake_run_cmd(project: str, command: str) -> dict:
        if command.startswith("ls -ld -- "):
            return {"exit_code": 0, "stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": ""}
        # startswith("cat "), not a bare substring check -- the generated
        # opencode script itself legitimately contains the substring
        # "current-plan.md" (it checks for the file's existence), so a
        # naive "in command" match would misfire on the script execution
        # call too, not just the actual `cat .../current-plan.md` read.
        if command.startswith("cat ") and "task.json" in command:
            return {"exit_code": 0, "stdout": task_json, "stderr": ""}
        if command.startswith("cat ") and "current-plan.md" in command:
            return {"exit_code": 0, "stdout": current_plan, "stderr": ""}
        return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr}

    return MagicMock(side_effect=fake_run_cmd)


def _make_run_script_async(job_id: str = "job-async-1") -> MagicMock:
    return MagicMock(return_value={"job_id": job_id})


# ── project_run_agent: router disabled ──────────────────────────────────────


class TestProjectRunAgentDisabled:
    def test_auto_agent_executes_opencode(self):
        """Auto agent selects opencode from allowed and actually runs it."""
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0, stdout="done")
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"
        assert result["exit_code"] == 0
        assert result["stdout"] == "done"

    def test_explicit_opencode_agent_executes(self):
        rc = _make_run_cmd(task_json=_make_task_json(agent="opencode"), exit_code=0)
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"

    def test_nonzero_exit_reports_failed(self):
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=1, stderr="boom")
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "failed"
        assert result["exit_code"] == 1

    @pytest.mark.parametrize(
        ("exit_code", "expected_status"),
        [(77, "rate-limited"), (78, "startup-timeout"), (79, "run-timeout")],
    )
    def test_operational_failure_exit_is_actionable(self, exit_code, expected_status):
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=exit_code)
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == expected_status
        assert result["exit_code"] == exit_code

    def test_no_allowed_backends(self):
        rc = _make_run_cmd(task_json=_make_task_json(allowed=[]))
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "error"

    def test_no_task_json(self):
        rc = _make_run_cmd(task_json="")
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "error"

    def test_unsupported_backend_errors(self):
        """An allowed_backends entry that isn't opencode is neither blocked
        nor executed — it falls through to an "unsupported backend" error.
        """
        rc = _make_run_cmd(
            task_json=_make_task_json(agent="custom-backend", allowed=["custom-backend"]),
        )
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "error"
        assert "unsupported backend" in result["error"]

    def test_opencode_without_current_plan_errors(self):
        """No current-plan.md → error, before any script is built/executed."""
        rc = _make_run_cmd(task_json=_make_task_json(), current_plan="")
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "error"
        assert "current-plan.md" in result["error"]

    def test_non_string_base_ref_errors_instead_of_escaping_wrapper(self):
        rc = _make_run_cmd(task_json=_make_task_json(base_ref=123))
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "error"
        assert "base_ref must be a string or None" in result["error"]


# ── project_run_agent: router enabled ───────────────────────────────────────


class TestProjectRunAgentEnabled:
    def _router(self, enabled: bool = True) -> AgentBackendRouter:
        r = AgentBackendRouter(
            fallback_order=["opencode"],
            enabled=enabled,
        )
        return r

    def test_opencode_selected_and_executed(self):
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0, stdout="ok")
        r = self._router()
        result = project_run_agent(rc, project="test", task_id=TASK_ID, router=r)
        assert result["status"] == "needs-review"
        assert result["stdout"] == "ok"

    def test_blocked_when_opencode_unavailable(self):
        import time

        from examples.mcp_server.agent_backend_router import BackendStatus

        rc = _make_run_cmd(task_json=_make_task_json())
        r = self._router()
        r._backends["opencode"].status = BackendStatus.COOLDOWN
        r._backends["opencode"].cooldown_until = time.time() + 3600
        result = project_run_agent(rc, project="test", task_id=TASK_ID, router=r)
        assert result["status"] == "blocked"

    def test_blocked_cooldown_diagnostic_uses_provider_identity(self):
        rc = _make_run_cmd(task_json=_make_task_json())
        r = self._router()
        cooldown = r.record_result(
            "opencode",
            exit_code=77,
            stdout="rate limit: retry in 60 seconds",
        )
        assert cooldown is not None

        result = project_run_agent(rc, project="test", task_id=TASK_ID, router=r)

        assert result["status"] == "blocked"
        assert "opencode: blocked until" in result["error"]

    def test_router_disabled_uses_direct_agent(self):
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0)
        r = self._router(enabled=False)
        result = project_run_agent(rc, project="test", task_id=TASK_ID, router=r)
        assert result["status"] == "needs-review"

    def test_record_result_called_after_sync_execution(self):
        """The router's cooldown tracking IS fed by synchronous runs."""
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0)
        r = self._router()
        project_run_agent(rc, project="test", task_id=TASK_ID, router=r)
        assert r._backends["opencode"].status.value == "available"

    def test_selected_backend_not_in_allowed(self):
        """Router selects opencode (its only configured backend) but
        task.json's allowed_backends doesn't include it -- must error out,
        not execute anyway.
        """
        rc = _make_run_cmd(
            task_json=_make_task_json(agent="auto", allowed=["custom-other-backend"]),
        )
        r = self._router()
        result = project_run_agent(rc, project="test", task_id=TASK_ID, router=r)
        assert result["status"] == "error"
        assert "not in allowed_backends" in result["error"]


# ── project_run_agent: async_submit (fleet mode) ────────────────────────────


class TestProjectRunAgentAsyncSubmit:
    def test_returns_job_id_immediately(self):
        rc = _make_run_cmd(task_json=_make_task_json())
        run_script_async = _make_run_script_async("job-42")
        result = project_run_agent(
            rc, project="test", task_id=TASK_ID, async_submit=True, run_script_async=run_script_async
        )
        assert result["status"] == "running"
        assert result["job_id"] == "job-42"
        assert result["exit_code"] is None
        assert result["finished_at"] is None
        assert result["diagnostics"]["agent_status"] == {
            "project": "test",
            "task_id": TASK_ID,
            "purpose": "cheap status/job/artifact polling without log tail",
        }
        assert result["diagnostics"]["inspect_agent_task"]["purpose"] == (
            "deep diagnostics with bounded log tail and stall detectors"
        )
        assert result["diagnostics"]["read_agent_artifact"] == {
            "project": "test",
            "task_id": TASK_ID,
            "artifact": "report",
            "purpose": "bounded redacted fixed-artifact tail",
        }
        assert result["diagnostics"]["job_status"]["job_id"] == "job-42"
        run_script_async.assert_called_once()
        submission_key = run_script_async.call_args.args[2]
        assert submission_key.startswith("task:test-")
        assert submission_key.endswith(f":{TASK_ID}")


    def test_async_submit_script_starts_and_finishes_runner_heartbeat(self):
        rc = _make_run_cmd(task_json=_make_task_json())
        run_script_async = _make_run_script_async("job-42")

        project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=run_script_async,
        )

        script = run_script_async.call_args.args[1]
        assert "agent-heartbeat.json" in script
        assert "agent_heartbeat_loop >/dev/null 2>&1 &" in script
        assert "write_agent_heartbeat running starting" in script
        assert "write_agent_heartbeat running runtime" not in script
        assert "agent-runtime.json" in script
        assert "mark_agent_runtime_started() {" in script
        assert 'runner_artifact_remove "$td/agent-runtime.json"' in script
        assert "finish_agent_heartbeat" in script
        assert "write_agent_heartbeat exited trap" in script
        assert "AGENT_HEARTBEAT_FINALIZED=1" in script
        assert 'write_agent_heartbeat finished final "$FINAL_RC"' in script
        assert "trap - EXIT" in script

    def test_run_cmd_never_called_for_script_execution(self):
        """Only task.json + current-plan.md are read via run_cmd; the actual
        opencode script goes through run_script_async, not run_cmd.
        """
        calls: list[str] = []

        def fake_run_cmd(project, command):
            calls.append(command)
            if command.startswith("ls -ld -- "):
                return {"exit_code": 0, "stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": ""}
            if "task.json" in command:
                return {"exit_code": 0, "stdout": _make_task_json(), "stderr": ""}
            if "current-plan.md" in command:
                return {"exit_code": 0, "stdout": "# Plan", "stderr": ""}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        run_script_async = _make_run_script_async("job-99")
        result = project_run_agent(
            fake_run_cmd,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=run_script_async,
        )
        assert result["job_id"] == "job-99"
        assert sum(call.startswith("cat ") for call in calls) == 2
        assert all(
            call.startswith("ls -ld -- ") or call.startswith("cat ")
            for call in calls
        )
        assert any(call.startswith("cat ") and "task.json" in call for call in calls)
        assert any(call.startswith("cat ") and "current-plan.md" in call for call in calls)
        assert all("--dangerously-skip-permissions" not in call for call in calls)

    def test_missing_run_script_async_errors(self):
        """async_submit=True with no async callable provided must error,
        not silently fall back to a blocking run.
        """
        rc = _make_run_cmd(task_json=_make_task_json())
        result = project_run_agent(rc, project="test", task_id=TASK_ID, async_submit=True)
        assert result["status"] == "error"
        assert "async_submit" in result["error"]

    def test_router_record_result_not_called_for_async(self):
        """No completion callback exists for async-submitted jobs -- the
        router must not be told anything happened yet.
        """
        rc = _make_run_cmd(task_json=_make_task_json())
        r = AgentBackendRouter(fallback_order=["opencode"], enabled=True)
        run_script_async = _make_run_script_async("job-1")
        project_run_agent(
            rc, project="test", task_id=TASK_ID, router=r, async_submit=True, run_script_async=run_script_async
        )
        assert r._backends["opencode"].status.value == "available"

    def test_no_current_plan_still_errors_before_submitting(self):
        rc = _make_run_cmd(task_json=_make_task_json(), current_plan="")
        run_script_async = _make_run_script_async()
        result = project_run_agent(
            rc, project="test", task_id=TASK_ID, async_submit=True, run_script_async=run_script_async
        )
        assert result["status"] == "error"
        run_script_async.assert_not_called()


class TestProjectRunAgentDiagnosticsHint:
    def test_sync_wait_timeout_returns_inspection_followups(self):
        rc = _make_run_cmd(task_json=_make_task_json())
        run_script_async = _make_run_script_async("job-sync-1")
        result = project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            run_script_async=run_script_async,
            run_script_wait=lambda job_id: {
                "job_id": job_id,
                "status": "running",
                "wait_timed_out": True,
            },
            read_attempt_state=lambda _project, _task_id: None,
            claim_attempt_state=lambda _project, _task_id, _record: True,
            write_attempt_state=lambda *_args: None,
            job_status=lambda job_id: {"job_id": job_id, "status": "running"},
        )

        assert result["status"] == "running"
        assert result["wait_timed_out"] is True
        assert result["diagnostics"]["agent_status"]["task_id"] == TASK_ID
        assert result["diagnostics"]["inspect_agent_task"]["task_id"] == TASK_ID
        assert result["diagnostics"]["read_agent_log"]["project"] == "test"
        assert result["diagnostics"]["job_status"]["job_id"] == "job-sync-1"


# ── project_run_agent: host-path redaction (sync path) ──────────────────────


class TestProjectRunAgentRedaction:
    def test_project_root_redacted_from_stdout_stderr(self, monkeypatch):
        project_root = "/media/1TB/Python/web_ssh/web-ssh-gateway/workspace/test"
        rc = _make_run_cmd(
            task_json=_make_task_json(),
            exit_code=0,
            stdout=f"running in {project_root}/subdir",
            stderr=f"warning at {project_root}",
        )

        class _FakeRegistry:
            def project_info(self, project):
                return {"root": project_root}

        monkeypatch.setattr(
            "app.workspace.registry.get_registry", lambda: _FakeRegistry()
        )

        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert project_root not in result["stdout"]
        assert project_root not in result["stderr"]
        assert result["stdout"] == "running in ./subdir"


# ── Integration: router + tool flow ─────────────────────────────────────────


class TestAgentToolIntegration:
    def test_auto_agent_opencode_flow(self):
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0)
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"

    def test_opencode_tools_executes(self):
        """opencode_tools.project_run_opencode runs for real too (the
        dedicated single-shot entrypoint, not routed through the backend
        router)."""
        from examples.mcp_server.opencode_tools import project_run_opencode

        rc = _make_run_cmd(exit_code=0, stdout="ok")
        result = project_run_opencode(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"
        assert result["stdout"] == "ok"

    def test_agent_and_direct_opencode_share_submission_identity(self):
        from examples.mcp_server.opencode_tools import project_run_opencode

        rc = _make_run_cmd(task_json=_make_task_json())
        agent_submit = _make_run_script_async("job-agent")
        direct_submit = _make_run_script_async("job-direct")

        project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=agent_submit,
        )
        project_run_opencode(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=direct_submit,
        )

        assert agent_submit.call_args.args[2] == direct_submit.call_args.args[2]


# ── project_run_agent: execution ordering ───────────────────────────────────


class TestProjectRunAgentExecutionOrdering:
    def test_plan_read_before_script_execution(self):
        """task.json, then current-plan.md, then the opencode script itself
        -- in that order, and the script only runs once a plan exists."""
        calls: list[str] = []

        def counting_run(project, command):
            calls.append(command)
            if command.startswith("ls -ld -- "):
                return {"exit_code": 0, "stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": ""}
            if "task.json" in command:
                return {"exit_code": 0, "stdout": _make_task_json(agent="opencode"), "stderr": ""}
            if "current-plan.md" in command:
                return {"exit_code": 0, "stdout": "# Plan", "stderr": ""}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        result = project_run_agent(counting_run, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"
        task_cat = next(
            i for i, call in enumerate(calls)
            if call.startswith("cat ") and "task.json" in call
        )
        plan_probe = next(
            i for i, call in enumerate(calls)
            if call.startswith("ls -ld -- ") and "current-plan.md" in call
        )
        plan_cat = next(
            i for i, call in enumerate(calls)
            if call.startswith("cat ") and "current-plan.md" in call
        )
        script_idx = next(
            i for i, call in enumerate(calls)
            if "--dangerously-skip-permissions" in call
        )
        assert task_cat < plan_probe < plan_cat < script_idx


# ── project_run_agent: script cd's into the project root ────────────────────


class TestProjectRunAgentScriptCwd:
    """Regression: confirmed live via a real MCP run_agent call --
    execute_argv (the sync dispatch path, via run_script=execute_project_script)
    sets cwd server-side, so the generated script's relative $td references
    happened to resolve correctly there, but execute_raw (the async dispatch
    path, via run_script_async=execute_project_script_async) has no cwd
    concept at all -- the script ran from the SSH session's own default
    directory (its home dir), and every relative $td reference silently
    resolved to the wrong place. A real async_submit=True run_agent call
    failed with "current-plan.md not found" despite the file genuinely
    existing at the right path. The script must cd into the absolute
    project root itself, so it's correct regardless of which dispatch path
    invoked it.
    """

    def test_generated_script_cds_into_project_root(self, monkeypatch):
        monkeypatch.setattr(
            "app.workspace.registry.get_registry",
            lambda: type("R", (), {"project_info": lambda self, p: {"root": "/abs/project/root"}})(),
        )
        calls: list[str] = []

        def counting_run(project, command):
            calls.append(command)
            if command.startswith("ls -ld -- "):
                return {"exit_code": 0, "stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": ""}
            if "task.json" in command:
                return {"exit_code": 0, "stdout": _make_task_json(), "stderr": ""}
            if "current-plan.md" in command:
                return {"exit_code": 0, "stdout": "# Plan", "stderr": ""}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        project_run_agent(counting_run, project="test", task_id=TASK_ID)
        script = calls[-1]
        assert script.startswith("cd '/abs/project/root' || exit 1")

    def test_managed_workspace_env_rejects_task_supplied_worktree(self, monkeypatch):
        """Regression: managed mode silently replaced a valid user-supplied
        worktree_path with the executor-owned managed path.  Fail-closed:
        error out instead of silently substituting."""
        monkeypatch.setenv("MCP_AGENT_WORKSPACE_ROOT", "/var/lib/mcp-agent/workspaces")
        monkeypatch.setenv("MCP_AGENT_STATE_ROOT", "/var/lib/mcp-agent/state")
        monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", "/var/lib/mcp-agent/sources")
        base_ref = "b" * 40
        monkeypatch.setattr(
            "app.workspace.registry.get_registry",
            lambda: type("R", (), {"project_info": lambda self, p: {"root": "/abs/project/root"}})(),
        )
        rc = _make_run_cmd(
            task_json=_make_task_json(
                worktree_path="/abs/project/root/attacker-chosen", base_ref=base_ref
            )
        )
        run_script_async = _make_run_script_async("job-managed-1")

        result = project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=run_script_async,
        )

        assert result["status"] == "error"
        assert "worktree_path" in result["error"].lower() or "managed" in result["error"].lower()
        run_script_async.assert_not_called()

    def test_managed_dirty_snapshot_uses_snapshot_ref_as_checkout_baseline(self, monkeypatch):
        base_ref = "1" * 40
        snapshot_ref = "2" * 40
        tree_sha = "3" * 40
        digest = "4" * 64
        monkeypatch.setenv("MCP_AGENT_WORKSPACE_ROOT", "/var/lib/mcp-agent/workspaces")
        monkeypatch.setenv("MCP_AGENT_STATE_ROOT", "/var/lib/mcp-agent/state")
        monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", "/var/lib/mcp-agent/sources")
        monkeypatch.setattr(
            "app.workspace.registry.get_registry",
            lambda: type("R", (), {"project_info": lambda self, p: {"root": "/abs/project/root"}})(),
        )
        rc = _make_run_cmd(
            task_json=_make_task_json(
                agent="opencode",
                worktree_path="",
                base_ref=base_ref,
                source_mode="dirty_worktree_snapshot",
                source_ref=snapshot_ref,
                source_tree_sha=tree_sha,
                managed_source_sha256=digest,
            )
        )
        run_script_async = _make_run_script_async("job-dirty-1")

        result = project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=run_script_async,
        )

        assert result["status"] == "running"
        script = run_script_async.call_args.args[1]
        assert f"/{snapshot_ref}.bundle" in script
        assert f"TASK_BASE_REF='{snapshot_ref}'" in script
        assert f"/{base_ref}.bundle" not in script

    def test_dirty_snapshot_rejected_without_managed_workspace(self):
        rc = _make_run_cmd(
            task_json=_make_task_json(
                agent="opencode",
                worktree_path="",
                base_ref="1" * 40,
                source_mode="dirty_worktree_snapshot",
                source_ref="2" * 40,
                source_tree_sha="3" * 40,
                managed_source_sha256="4" * 64,
            )
        )
        run_script_async = _make_run_script_async("job-dirty-invalid")

        result = project_run_agent(
            rc,
            project="test",
            task_id=TASK_ID,
            async_submit=True,
            run_script_async=run_script_async,
        )

        assert result["status"] == "error"
        assert "requires managed OpenCode execution" in result["error"]
        run_script_async.assert_not_called()

    def test_no_cd_when_project_root_unresolvable(self, monkeypatch):
        """Registry lookup failure must not crash the whole call -- just
        skip the cd (matching the pre-fix, still-correct-for-sync behavior)."""
        monkeypatch.setattr(
            "app.workspace.registry.get_registry",
            lambda: (_ for _ in ()).throw(RuntimeError("no registry")),
        )
        rc = _make_run_cmd(task_json=_make_task_json(), exit_code=0)
        result = project_run_agent(rc, project="test", task_id=TASK_ID)
        assert result["status"] == "needs-review"

    def test_non_managed_mode_honors_user_worktree_path(self):
        """Regression: when MCP_AGENT_WORKSPACE_ROOT is NOT set, a valid
        user-supplied worktree_path from task.json must appear in the
        generated script."""
        user_wt = "/tmp/external-agent-workspace"
        captured: list[str] = []

        def counting_run(project, command):
            captured.append(command)
            if command.startswith("ls -ld -- "):
                return {"exit_code": 0, "stdout": "drwxr-xr-x 1 user user 0 path\n", "stderr": ""}
            if "task.json" in command:
                return {"exit_code": 0, "stdout": _make_task_json(worktree_path=user_wt), "stderr": ""}
            if "current-plan.md" in command:
                return {"exit_code": 0, "stdout": "# Plan", "stderr": ""}
            return {"exit_code": 0, "stdout": "", "stderr": ""}

        project_run_agent(counting_run, project="test", task_id=TASK_ID)
        script = captured[-1]
        assert user_wt in script

    def test_async_submit_script_also_cds_into_project_root(self, monkeypatch):
        monkeypatch.setattr(
            "app.workspace.registry.get_registry",
            lambda: type("R", (), {"project_info": lambda self, p: {"root": "/abs/project/root"}})(),
        )
        rc = _make_run_cmd(task_json=_make_task_json())
        run_script_async = _make_run_script_async("job-cwd-1")
        project_run_agent(
            rc, project="test", task_id=TASK_ID, async_submit=True, run_script_async=run_script_async
        )
        submitted_script = run_script_async.call_args[0][1]
        assert submitted_script.startswith("cd '/abs/project/root' || exit 1")


# ── gateway_write_agent_task: script transport, not argv ────────────────────


class TestGatewayWriteAgentTaskScriptTransport:
    """Task payloads use shell-safe base64 transport through script stdin."""

    @staticmethod
    def _decoded_payload(script: str, filename: str) -> str:
        line = next(
            line for line in script.splitlines() if line.endswith(f"/{filename}")
        )
        encoded = line.split("printf %s ", 1)[1].split(" | base64 -d", 1)[0]
        return base64.b64decode(encoded).decode("utf-8")

    def test_routes_through_execute_project_script(self, monkeypatch):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_write_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(server_mod, "client", client)

        result = gateway_write_agent_task(
            project="test", task_id=TASK_ID, agent="opencode", task="Do the thing"
        )

        assert result["result"]["exit_code"] == 0
        client.execute_project_script.assert_called_once()
        script = client.execute_project_script.call_args[0][1]
        assert 'mkdir -p "$td"' in script
        assert "if [ -L .ai-bridge ]; then exit 46; fi" in script
        assert f"if [ -L {TD} ]; then exit 46; fi" in script
        assert f"if [ -L {TD}/task.json ]; then exit 46; fi" in script
        contract = json.loads(self._decoded_payload(script, "task.json"))
        assert contract["task_id"] == TASK_ID
        assert contract["base_ref"] == ""
        assert "base-ref.txt" not in script
        assert "<< 'JEOF'" not in script
        client.execute_argv.assert_not_called()
        client.execute_project_command.assert_not_called()

    def test_forwards_base_ref_into_contract_and_base_ref_txt(self, monkeypatch, tmp_path):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_write_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(server_mod, "client", client)
        sha = "0" * 40
        monkeypatch.setenv("MCP_TASK_CANDIDATE_ROOT", str(tmp_path / "candidate-store"))

        result = gateway_write_agent_task(
            project="test",
            task_id=TASK_ID,
            agent="opencode",
            task="Do the thing",
            base_ref=sha,
        )

        assert result["result"]["exit_code"] == 0
        script = client.execute_project_script.call_args[0][1]
        contract = json.loads(self._decoded_payload(script, "task.json"))
        assert contract["base_ref"] == sha
        assert self._decoded_payload(script, "base-ref.txt") == sha

    def test_mixed_shell_and_prose_check_fails_before_source_publication(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter
        import examples.mcp_server.server as server_mod

        client = MagicMock()
        monkeypatch.setattr(server_mod, "client", client)
        publication = MagicMock(side_effect=AssertionError("source publication must not run"))
        delivery = MagicMock(side_effect=AssertionError("delivery contract must not persist"))
        monkeypatch.setattr(agent_adapter, "ensure_managed_source_bundle", publication)
        monkeypatch.setattr(agent_adapter, "record_task_delivery_contract", delivery)

        result = agent_adapter.gateway_write_agent_task(
            project="test", task_id=TASK_ID, agent="opencode", task="Inspect the source",
            base_ref="a" * 40,
            required_checks="git status --short; focused pytest if feasible",
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert "one command per line" in result["error"]["message"]
        publication.assert_not_called()
        delivery.assert_not_called()
        client.execute_project_script.assert_not_called()

    def test_rejects_invalid_base_ref_before_script(self, monkeypatch):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_write_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(server_mod, "client", client)

        result = gateway_write_agent_task(
            project="test",
            task_id=TASK_ID,
            agent="opencode",
            task="Do the thing",
            base_ref="main",
        )

        assert result["ok"] is False
        assert "INVALID_INPUT" in result["error"]["code"]
        client.execute_project_script.assert_not_called()

    def test_comma_separated_scope_patterns_become_distinct_contract_entries(self, monkeypatch):
        """The MCP string surface must not silently turn ``a.py,b.py`` into
        one impossible allowed-files glob. Commas are accepted for scope
        patterns only; required checks remain newline-separated."""
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_write_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(server_mod, "client", client)

        gateway_write_agent_task(
            project="test",
            task_id=TASK_ID,
            agent="opencode",
            task="Do the thing",
            allowed_files="a.py,b.py",
            forbidden_files="secret/**,parent/**",
            required_checks="python -c 'print(1, 2)'",
        )

        script = client.execute_project_script.call_args[0][1]
        contract = json.loads(self._decoded_payload(script, "task.json"))
        assert contract["allowed_files"] == ["a.py", "b.py"]
        assert contract["forbidden_files"] == ["secret/**", "parent/**"]
        assert contract["required_checks"] == ["python -c 'print(1, 2)'"]

    def test_plan_marker_and_shell_text_stay_data_not_script(self, monkeypatch):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_write_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {"exit_code": 0, "stdout": "ok", "stderr": ""}
        monkeypatch.setattr(server_mod, "client", client)
        hostile = "before\nPEOF\nprintf PWNED >/tmp/should-not-run\nafter"

        gateway_write_agent_task(
            project="test",
            task_id=TASK_ID,
            agent="opencode",
            task="Do the thing",
            constraints=hostile,
        )

        script = client.execute_project_script.call_args[0][1]
        plan = self._decoded_payload(script, "current-plan.md")
        assert hostile in plan
        assert "printf PWNED" not in script
        assert "PEOF" not in script

    def test_scope_pattern_parser_preserves_newline_contract(self):
        from examples.mcp_server.mcp_infra.adapters.agent import _split_scope_patterns

        assert _split_scope_patterns("a.py\nb.py") == ["a.py", "b.py"]
        assert _split_scope_patterns("a.py, b.py\nc.py") == ["a.py", "b.py", "c.py"]
        assert _split_scope_patterns(None) is None


def test_agent_adapter_registers_run_agents_tool(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as adapter

    registered: dict[str, object] = {}

    def fake_register(name: str):
        def decorator(func):
            registered[name] = func
            return func

        return decorator

    monkeypatch.setattr(adapter, "register_tool", fake_register)
    adapter.register_all()

    assert registered["run_agents"] is adapter.gateway_run_agents
    assert registered["agent_status"] is adapter.gateway_agent_status
    assert registered["read_agent_artifact"] is adapter.gateway_read_agent_artifact
    assert registered["fleet_status"] is adapter.gateway_fleet_status
    assert registered["fleet_reconcile_unbound"] is adapter.gateway_fleet_reconcile_unbound


def test_gateway_agent_status_wraps_lightweight_status(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as adapter

    captured_kwargs: dict[str, object] = {}

    class Client:
        def job_status(self, job_id: str) -> dict[str, str]:
            return {"job_id": job_id, "status": "running"}

    monkeypatch.setattr(adapter, "_server_client", lambda: Client())

    def fake_agent_status(run_cmd, **kwargs):
        captured_kwargs.update(kwargs)
        return {"task_id": kwargs["task_id"], "verdict": "running", "log_included": False}

    monkeypatch.setattr(adapter, "_agent_task_status", fake_agent_status)

    result = adapter.gateway_agent_status("test", TASK_ID, stale_after_seconds=600)

    assert result["ok"] is True
    assert result["result"] == {"task_id": TASK_ID, "verdict": "running", "log_included": False}
    assert captured_kwargs["project"] == "test"
    assert captured_kwargs["task_id"] == TASK_ID
    assert captured_kwargs["stale_after_seconds"] == 600
    assert callable(captured_kwargs["job_status"])


def test_agent_router_terminal_observer_preserves_wrapper_rate_limit_semantics(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    router = AgentBackendRouter(fallback_order=["opencode"], enabled=True)
    monkeypatch.setattr(agent_adapter, "_server_agent_router", lambda: router)

    observer = agent_adapter._agent_router_terminal_observer()

    assert observer is not None
    observer(
        "job-42",
        {
            "job_id": "job-42",
            "status": "failed",
            "exit_code": 77,
            # The detailed gateway result may be redacted/truncated enough to
            # lose the original provider marker; exit 77 remains authoritative.
            "stdout": "",
            "stderr": "",
        },
    )
    entry = router._backends["opencode"]
    assert entry.status.value == "cooldown"
    assert entry.last_error == "rate_limit"
    cooldowns = router.get_cooldowns()
    assert len(cooldowns) == 1
    assert cooldowns[0].reason == "rate_limit"


@pytest.mark.parametrize("terminal_status", ["cancelled", "ambiguous"])
def test_agent_router_terminal_observer_ignores_non_backend_terminal_states(
    monkeypatch, terminal_status
):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    router = AgentBackendRouter(fallback_order=["opencode"], enabled=True)
    record_result = MagicMock(wraps=router.record_result)
    router.record_result = record_result
    monkeypatch.setattr(agent_adapter, "_server_agent_router", lambda: router)

    observer = agent_adapter._agent_router_terminal_observer()

    assert observer is not None
    observer(
        "job-42",
        {
            "job_id": "job-42",
            "status": terminal_status,
            "exit_code": -1,
            "error_code": "JOB_NOT_FOUND" if terminal_status == "ambiguous" else None,
        },
    )

    record_result.assert_not_called()
    entry = router._backends["opencode"]
    assert entry.status.value == "available"
    assert router.get_cooldowns() == []


def test_trusted_fleet_job_resolver_uses_bound_control_plane_job_without_gateway(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    trusted_lookup = MagicMock(return_value=("a" * 32, "job-trusted"))
    gateway_lookup = MagicMock(side_effect=AssertionError("Gateway lookup must not run"))
    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        trusted_lookup,
    )
    monkeypatch.setattr(agent_adapter, "_server_agent_client", gateway_lookup)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("orphaned-candidate-key:trusted-task-001") == "job-trusted"
    trusted_lookup.assert_called_once_with(
        project_key="orphaned-candidate-key",
        task_id="trusted-task-001",
    )
    gateway_lookup.assert_not_called()


def test_trusted_fleet_job_resolver_recovers_unbound_attempt_from_exact_attempt_key(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    attempt_id = "b" * 32
    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        MagicMock(return_value=(attempt_id, None)),
    )
    client = MagicMock()
    client.resolve_submission_job.return_value = "job-historical"
    monkeypatch.setattr(agent_adapter, "_server_agent_client", lambda: client)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("orphaned-candidate-key:trusted-task-001") == "job-historical"
    client.resolve_submission_job.assert_called_once_with(
        f"task:orphaned-candidate-key:trusted-task-001:attempt:{attempt_id}"
    )


def test_trusted_fleet_job_resolver_does_not_fallback_after_attempt_key_miss(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    attempt_id = "c" * 32
    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        MagicMock(return_value=(attempt_id, None)),
    )
    client = MagicMock()
    client.resolve_submission_job.return_value = None
    monkeypatch.setattr(agent_adapter, "_server_agent_client", lambda: client)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("orphaned-candidate-key:trusted-task-001") is None
    client.resolve_submission_job.assert_called_once_with(
        f"task:orphaned-candidate-key:trusted-task-001:attempt:{attempt_id}"
    )


def test_trusted_fleet_job_resolver_uses_attempt_family_before_legacy_key(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        MagicMock(return_value=None),
    )
    monkeypatch.setattr(
        agent_adapter,
        "_read_agent_attempt_hint_by_state_key",
        MagicMock(return_value=None),
    )
    client = MagicMock()
    client.resolve_submission_job_family.return_value = "job-family"
    monkeypatch.setattr(agent_adapter, "_server_agent_client", lambda: client)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("orphaned-candidate-key:trusted-task-001") == "job-family"
    client.resolve_submission_job_family.assert_called_once_with(
        "task:orphaned-candidate-key:trusted-task-001:attempt:"
    )
    client.resolve_submission_job.assert_not_called()


def test_trusted_fleet_job_resolver_falls_back_to_legacy_after_family_miss(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        MagicMock(return_value=None),
    )
    monkeypatch.setattr(
        agent_adapter,
        "_read_agent_attempt_hint_by_state_key",
        MagicMock(return_value=None),
    )
    client = MagicMock()
    client.resolve_submission_job_family.return_value = None
    client.resolve_submission_job.return_value = "job-legacy"
    monkeypatch.setattr(agent_adapter, "_server_agent_client", lambda: client)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("orphaned-candidate-key:trusted-task-001") == "job-legacy"
    client.resolve_submission_job_family.assert_called_once_with(
        "task:orphaned-candidate-key:trusted-task-001:attempt:"
    )
    client.resolve_submission_job.assert_called_once_with(
        "task:orphaned-candidate-key:trusted-task-001"
    )


def test_trusted_fleet_job_resolver_rejects_malformed_durable_identity(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    trusted_lookup = MagicMock(return_value=("d" * 32, "job-must-not-be-used"))
    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        trusted_lookup,
    )
    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("malformed-without-separator") is None
    assert resolver("") is None
    assert resolver(":trusted-task-001") is None
    assert resolver("project-key:") is None
    trusted_lookup.assert_not_called()


def test_trusted_fleet_job_resolver_legacy_batch_skips_single_task_readers(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    trusted_lookup = MagicMock(side_effect=AssertionError("single-task control plane must not run"))
    attempt_hint = MagicMock(side_effect=AssertionError("single-task attempt hint must not run"))
    monkeypatch.setattr(
        agent_adapter,
        "read_task_attempt_identity_by_state_key",
        trusted_lookup,
    )
    monkeypatch.setattr(
        agent_adapter,
        "_read_agent_attempt_hint_by_state_key",
        attempt_hint,
    )
    client = MagicMock()
    client.resolve_submission_job_family.return_value = None
    client.resolve_submission_job.return_value = "job-legacy-batch"
    monkeypatch.setattr(agent_adapter, "_server_agent_client", lambda: client)

    resolver = agent_adapter._trusted_fleet_job_resolver()

    assert resolver("project-key:task-a,task-b") == "job-legacy-batch"
    trusted_lookup.assert_not_called()
    attempt_hint.assert_not_called()
    client.resolve_submission_job_family.assert_called_once_with(
        "task:project-key:task-a,task-b:attempt:"
    )
    client.resolve_submission_job.assert_called_once_with(
        "task:project-key:task-a,task-b"
    )


@pytest.mark.asyncio
async def test_execution_plane_recovery_boundary_uses_direct_gateway_health_contract(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_AGENT_FLEET_GENERATION_RECOVERY", "true")

    class Client:
        def health(self):
            return {
                "status": "ok",
                "ready": True,
                "build_sha": "gateway-sha",
                "started_at": "2026-09-16T13:20:24Z",
                "gateway_workers": 1,
            }

    class DockerClient:
        async def inspect(self, name, max_lines=500):
            assert name == "ssh-gateway-agent-sshd"
            assert max_lines == 2
            return [
                {
                    "Id": "executor-id",
                    "State": {
                        "Running": True,
                        "StartedAt": "2026-09-16T13:20:30Z",
                        "Health": {"Status": "healthy"},
                    },
                    "Config": {
                        "Labels": {"com.docker.compose.service": "agent-sshd"},
                    },
                }
            ]

    mcp_started_at = agent_adapter.datetime.fromisoformat(
        "2026-09-16T13:21:02+00:00"
    ).timestamp()

    def fake_server_attr(name):
        values = {
            "_agent_executor_host": "agent-sshd",
            "DockerClient": DockerClient,
            "_mcp_started_at": mcp_started_at,
        }
        return values[name]

    monkeypatch.setattr(agent_adapter, "_server_client", lambda: Client())
    monkeypatch.setattr(agent_adapter, "server_attr", fake_server_attr)

    boundary = await agent_adapter._execution_plane_recovery_boundary()

    assert boundary is not None
    assert boundary.gateway_generation == "gateway-sha"
    assert boundary.executor_generation == "executor-id"
    assert boundary.gateway_started_at.isoformat() == "2026-09-16T13:20:24+00:00"
    assert boundary.executor_started_at.isoformat() == "2026-09-16T13:20:30+00:00"
    assert boundary.mcp_started_at.isoformat() == "2026-09-16T13:21:02+00:00"


@pytest.mark.asyncio
async def test_execution_plane_recovery_boundary_fails_closed_for_multiworker_gateway(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_AGENT_FLEET_GENERATION_RECOVERY", "true")

    class Client:
        def health(self):
            return {
                "ready": True,
                "build_sha": "gateway-sha",
                "started_at": "2026-09-16T13:20:24Z",
                "gateway_workers": 2,
            }

    docker_factory = MagicMock()

    def fake_server_attr(name):
        values = {
            "_agent_executor_host": "agent-sshd",
            "DockerClient": docker_factory,
        }
        return values[name]

    monkeypatch.setattr(agent_adapter, "_server_client", lambda: Client())
    monkeypatch.setattr(agent_adapter, "server_attr", fake_server_attr)

    assert await agent_adapter._execution_plane_recovery_boundary() is None
    docker_factory.assert_not_called()


@pytest.mark.asyncio
async def test_execution_plane_recovery_boundary_fails_closed_for_custom_executor(monkeypatch):
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_AGENT_FLEET_GENERATION_RECOVERY", "true")
    monkeypatch.setattr(
        agent_adapter,
        "server_attr",
        lambda name: "custom-agent-host" if name == "_agent_executor_host" else None,
    )
    gateway = MagicMock()
    monkeypatch.setattr(agent_adapter, "_server_client", lambda: gateway)

    assert await agent_adapter._execution_plane_recovery_boundary() is None
    gateway.health.assert_not_called()


class TestGatewayRunAgents:
    @pytest.fixture(autouse=True)
    def _handoff_write_mode(self, monkeypatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")

    @pytest.mark.asyncio
    async def test_batch_uses_one_shared_sweep_and_durable_submit_per_task(self, monkeypatch):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_run_agents

        fleet = MagicMock()
        fleet.reconcile = AsyncMock(return_value=0)

        async def submit(**kwargs):
            return {
                "task_id": kwargs["task_id"],
                "status": "running",
                "job_id": f"job-{kwargs['task_id']}",
            }

        fleet.submit = AsyncMock(side_effect=submit)

        async def get_fleet():
            return fleet

        monkeypatch.setattr(
            "examples.mcp_server.mcp_infra.adapters.agent.get_fleet_runtime",
            get_fleet,
        )
        monkeypatch.setattr(server_mod, "client", MagicMock())

        result = await gateway_run_agents("test", "task-alpha-001\ntask-beta-001")

        assert result["ok"] is True
        assert [item["task_id"] for item in result["result"]["items"]] == [
            "task-alpha-001",
            "task-beta-001",
        ]
        fleet.reconcile.assert_awaited_once()
        assert fleet.reconcile.await_args.kwargs["recovery_boundary"] is None
        assert fleet.submit.await_count == 2
        assert all(
            call.kwargs["sweep_before_submit"] is False
            for call in fleet.submit.await_args_list
        )
        assert all(
            call.kwargs["retry_attempted_unbound"] is True
            for call in fleet.submit.await_args_list
        )

    @pytest.mark.asyncio
    async def test_batch_admissions_start_concurrently(self, monkeypatch):
        import asyncio

        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_run_agents

        both_started = asyncio.Event()
        started: set[str] = set()
        fleet = MagicMock()
        fleet.reconcile = AsyncMock(return_value=0)

        async def submit(**kwargs):
            started.add(kwargs["task_id"])
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=0.5)
            return {"task_id": kwargs["task_id"], "status": "running", "job_id": "job"}

        fleet.submit = AsyncMock(side_effect=submit)

        async def get_fleet():
            return fleet

        monkeypatch.setattr(
            "examples.mcp_server.mcp_infra.adapters.agent.get_fleet_runtime",
            get_fleet,
        )
        monkeypatch.setattr(server_mod, "client", MagicMock())

        result = await gateway_run_agents("test", "task-alpha-001\ntask-beta-001")

        assert result["ok"] is True
        assert started == {"task-alpha-001", "task-beta-001"}

    @pytest.mark.asyncio
    async def test_batch_isolates_one_submission_error(self, monkeypatch):
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_run_agents

        fleet = MagicMock()
        fleet.reconcile = AsyncMock(return_value=0)

        async def submit(**kwargs):
            if kwargs["task_id"] == "bad-task-001":
                raise RuntimeError("simulated admission failure")
            return {"task_id": kwargs["task_id"], "status": "running", "job_id": "job-ok"}

        fleet.submit = AsyncMock(side_effect=submit)

        async def get_fleet():
            return fleet

        monkeypatch.setattr(
            "examples.mcp_server.mcp_infra.adapters.agent.get_fleet_runtime",
            get_fleet,
        )
        monkeypatch.setattr(server_mod, "client", MagicMock())

        result = await gateway_run_agents("test", "good-task-001\nbad-task-001")
        items = result["result"]["items"]

        assert items[0]["status"] == "running"
        assert items[1]["task_id"] == "bad-task-001"
        assert items[1]["status"] == "error"

    @pytest.mark.asyncio
    async def test_batch_rejects_duplicate_task_ids_before_fleet_access(self, monkeypatch):
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_run_agents

        get_fleet = AsyncMock()
        monkeypatch.setattr(
            "examples.mcp_server.mcp_infra.adapters.agent.get_fleet_runtime",
            get_fleet,
        )

        result = await gateway_run_agents("test", "same-task-001\nsame-task-001")

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        get_fleet.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_single_async_run_agent_keeps_normal_pre_submit_sweep(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter
        import examples.mcp_server.server as server_mod

        fleet = MagicMock()
        fleet.submit = AsyncMock(
            return_value={"task_id": "single-task-001", "status": "running", "job_id": "job-single"}
        )
        observer = MagicMock()

        async def get_fleet():
            return fleet

        monkeypatch.setattr(agent_adapter, "get_fleet_runtime", get_fleet)
        monkeypatch.setattr(agent_adapter, "_agent_router_terminal_observer", lambda: observer)
        monkeypatch.setattr(server_mod, "client", MagicMock())

        result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=True)

        assert result["ok"] is True
        kwargs = fleet.submit.await_args.kwargs
        assert kwargs["sweep_before_submit"] is True
        assert kwargs["terminal_observer"] is observer
        assert kwargs["observe_submitted_job"] is True
        assert kwargs["retry_attempted_unbound"] is True
        assert kwargs["recovery_boundary"] is None
        assert callable(kwargs["job_result_fn"])

    @pytest.mark.asyncio
    async def test_sync_run_agent_routes_through_fleet_submit(self, monkeypatch):
        """BLOCKER A: durable sync admission parity -- async_submit=False
        must run through fleet.submit, not a silent bypass."""
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter
        import examples.mcp_server.server as server_mod

        fleet = MagicMock()
        fleet.submit = AsyncMock(
            return_value={"task_id": "single-task-001", "status": "running", "job_id": "job-sync-single"}
        )
        observer = MagicMock()

        async def get_fleet():
            return fleet

        monkeypatch.setattr(agent_adapter, "get_fleet_runtime", get_fleet)
        monkeypatch.setattr(agent_adapter, "_agent_router_terminal_observer", lambda: observer)
        monkeypatch.setattr(server_mod, "client", MagicMock())

        result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=False)

        assert result["ok"] is True
        assert fleet.submit.await_count == 1
        kwargs = fleet.submit.await_args.kwargs
        assert kwargs["project"] == "test"
        assert kwargs["task_id"] == "single-task-001"
        assert kwargs["sweep_before_submit"] is True
        assert kwargs["terminal_observer"] is observer
        assert kwargs["observe_submitted_job"] is False
        assert kwargs["retry_attempted_unbound"] is True
        assert kwargs["recovery_boundary"] is None
        assert callable(kwargs["job_result_fn"])
        assert callable(kwargs["submit_sync"])

    @pytest.mark.asyncio
    async def test_sync_run_opencode_bypasses_router_and_fleet_by_default(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        monkeypatch.delenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", raising=False)
        project_run = MagicMock(
            return_value={"task_id": "single-task-001", "status": "running", "job_id": "job-direct-open"}
        )

        async def unexpected_fleet():
            raise AssertionError("direct run_opencode must not initialize fleet admission")

        def unexpected_router():
            raise AssertionError("direct run_opencode must not consult the backend router")

        monkeypatch.setattr(agent_adapter, "_project_run_opencode", project_run)
        monkeypatch.setattr(agent_adapter, "get_fleet_runtime", unexpected_fleet)
        monkeypatch.setattr(agent_adapter, "_server_agent_router", unexpected_router)

        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=False
        )

        assert result["ok"] is True
        assert result["result"]["job_id"] == "job-direct-open"
        project_run.assert_called_once()
        assert project_run.call_args.kwargs["before_gateway_dispatch"] is None
        assert result["help"]["recommended_model"] == "big-pickle"
        assert "finding is closed" in result["help"]["review_rule"]
        assert "independently inside Gateway" in result["help"]["review_rule"]
        assert "supervisor_rule" not in result["help"]
        assert "glm" not in repr(result["help"]).lower()

    @pytest.mark.asyncio
    async def test_sync_run_opencode_can_opt_in_to_fleet_submit(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        monkeypatch.setenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", "true")
        fleet = MagicMock()
        fleet.submit = AsyncMock(
            return_value={"task_id": "single-task-001", "status": "running", "job_id": "job-sync-open"}
        )

        async def get_fleet():
            return fleet

        monkeypatch.setattr(agent_adapter, "get_fleet_runtime", get_fleet)

        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=False
        )

        assert result["ok"] is True
        assert fleet.submit.await_count == 1
        assert fleet.submit.await_args.kwargs["project"] == "test"
        assert fleet.submit.await_args.kwargs["task_id"] == "single-task-001"
        assert callable(fleet.submit.await_args.kwargs["submit_sync"])

    @pytest.mark.asyncio
    async def test_run_opencode_error_envelope_includes_help(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        monkeypatch.setenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", "true")

        async def fail_submission(**_kwargs):
            raise ValueError("simulated invalid submission")

        monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", fail_submission)

        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=False
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["help"]["recommended_model"] == "big-pickle"
        assert "explicit boundaries" in result["help"]["profile"]
        assert "glm" not in repr(result["help"]).lower()

    @pytest.mark.asyncio
    async def test_single_run_agent_raw_error_is_outer_failure(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        raw = {
            "task_id": "single-task-001",
            "status": "error",
            "error": "managed execution rejected the task before submission",
            "job_id": None,
            "attempt_id": None,
        }

        async def fail_submission(**_kwargs):
            return dict(raw)

        monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", fail_submission)

        result = await agent_adapter.gateway_run_agent(
            "test", "single-task-001", async_submit=True
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
        assert result["error"]["message"] == raw["error"]
        assert result["result"] == raw
        assert result["result"]["job_id"] is None
        assert result["result"]["attempt_id"] is None
        assert result["meta"]["source"] == "agent"
        assert "success_text" not in result["meta"]

    @pytest.mark.asyncio
    async def test_run_opencode_raw_error_is_outer_failure_and_keeps_help(self, monkeypatch):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        raw = {
            "task_id": "single-task-001",
            "status": "error",
            "kind": "durable-state-error",
            "error": "durable attempt state is not trustworthy",
            "job_id": None,
        }

        def fail_submission(*_args, **_kwargs):
            return dict(raw)

        monkeypatch.delenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", raising=False)
        monkeypatch.setattr(agent_adapter, "_project_run_opencode", fail_submission)

        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=False
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
        assert result["result"] == raw
        assert result["result"]["kind"] == "durable-state-error"
        assert result["meta"]["source"] == "agent"
        assert result["help"]["recommended_model"] == "big-pickle"

    @pytest.mark.parametrize(
        "status",
        ["rate-limited", "startup-timeout", "run-timeout", "needs-review"],
    )
    def test_single_submission_normalizer_does_not_reclassify_non_error_receipts(
        self, status
    ):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        raw = {"task_id": "single-task-001", "status": status, "job_id": "job-1"}
        result = agent_adapter._normalize_single_agent_submission("run_agent", raw)

        assert result is raw

    def test_single_submission_normalizer_preserves_canonical_error_envelope(self):
        import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

        canonical = {
            "ok": False,
            "tool": "run_agent",
            "result": {"status": "error"},
            "error": {"code": "INVALID_INPUT", "message": "already normalized"},
            "meta": {},
        }

        result = agent_adapter._normalize_single_agent_submission(
            "run_agent", canonical
        )

        assert result is canonical


class TestSplitCsvOrLines:
    """Regression: task-id string surface accepts newline and CSV forms."""

    def _fn(self):
        from examples.mcp_server.mcp_infra.adapters.gateway import _split_csv_or_lines

        return _split_csv_or_lines

    def test_none_returns_none(self):
        assert self._fn()(None) is None

    def test_empty_string_returns_none(self):
        assert self._fn()("") is None

    def test_whitespace_only_returns_none(self):
        assert self._fn()("   \n  \n  ") is None

    def test_single_id(self):
        assert self._fn()("task-1") == ["task-1"]

    def test_newline_separated(self):
        assert self._fn()("a\nb\nc") == ["a", "b", "c"]

    def test_csv_separated(self):
        assert self._fn()("a,b,c") == ["a", "b", "c"]

    def test_csv_with_spaces(self):
        assert self._fn()("a , b , c") == ["a", "b", "c"]

    def test_mixed_newline_and_comma(self):
        assert self._fn()("a,b\nc,d") == ["a", "b", "c", "d"]

    def test_trailing_delimiters_ignored(self):
        assert self._fn()("a,b,\n") == ["a", "b"]

    def test_empty_fragments_ignored(self):
        assert self._fn()("a,,b\n\n,c") == ["a", "b", "c"]

    def test_whitespace_stripped(self):
        assert self._fn()("  task-1  ,  task-2  ") == ["task-1", "task-2"]

    def test_single_with_trailing_comma(self):
        assert self._fn()("task-1,") == ["task-1"]

    def test_newline_csv_mixed_with_blanks(self):
        assert self._fn()("a, b\n\nc, d\n") == ["a", "b", "c", "d"]


class TestGatewayArchiveAgentTaskScriptTransport:
    def test_routes_archive_through_generated_script(self, monkeypatch):
        monkeypatch.delenv("MCP_AGENT_STATE_ROOT", raising=False)
        monkeypatch.delenv("MCP_AGENT_SOURCE_ROOT", raising=False)
        import examples.mcp_server.server as server_mod
        from examples.mcp_server.mcp_infra.adapters.agent import gateway_archive_agent_task

        client = MagicMock()
        client.execute_project_script.return_value = {
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
        }
        monkeypatch.setattr(server_mod, "client", client)

        result = gateway_archive_agent_task(project="test", task_id=TASK_ID)

        assert result["result"]["exit_code"] == 0
        client.execute_project_script.assert_called_once()
        script = client.execute_project_script.call_args.args[1]
        assert 'mv -T -- "$src" "$dst"' in script
        client.execute_project_command.assert_not_called()
        client.execute_argv.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {
            "task_id": "single-task-001", "status": "blocked", "job_id": None,
            "error": "Fleet worker pool is at capacity",
            "error_code": "FLEET_CAPACITY_EXHAUSTED",
            "retryable": True, "retry_after_seconds": 12,
            "fleet": {"available": 0},
        },
        {
            "task_id": "single-task-001", "status": "not-accepted",
            "job_id": None, "attempt_id": "attempt-1",
            "retryable": True,
            "error": "no accepted submission was proven",
        },
        {
            "task_id": "single-task-001", "status": "blocked",
            "job_id": "old-job", "error": "task already terminal",
            "retryable": True,
            "fleet": {"terminal": True, "job_id": "old-job"},
        },
        {
            "task_id": "single-task-001", "status": "rate-limited",
            "job_id": None, "retry_after_seconds": 32,
            "error": "backend admission denied",
        },
        {
            "task_id": "single-task-001", "status": "not-accepted",
            "job_id": "previous-job", "retryable": True,
            "error": "inconsistent non-accepted receipt",
        },
    ],
)
async def test_single_agent_nonaccepted_contract_is_outer_failure(monkeypatch, raw):
    """No accepted new job must never have outer ok=true or submitted text."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")

    async def submit(**_kwargs):
        return dict(raw)

    monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
    result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=True)

    assert result["ok"] is False, result
    assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
    assert result["result"] == raw
    assert result["error"]["retryable"] is (raw.get("retryable") is True and raw.get("job_id") is None)
    assert "success_text" not in result["meta"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["needs-review", "unknown", "running"])
async def test_single_agent_unknown_unbound_is_not_treated_as_submitted(monkeypatch, status):
    """Indeterminate state without job_id must not recommend a blind retry."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")

    raw = {"task_id": "single-task-001", "status": status, "job_id": None,
           "attempt_id": "claim-1", "retryable": True,
           "error": "admission state indeterminate"}

    async def submit(**_kwargs):
        return dict(raw)

    monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
    result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=True)
    assert result["ok"] is False
    assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
    assert result["error"]["retryable"] is False
    assert result["result"] == raw
    assert "success_text" not in result["meta"]


@pytest.mark.asyncio
async def test_known_job_uncertain_result_preserves_submission_receipt(monkeypatch):
    """Accepted job_id makes transport-unknown state inspectable, not a retry cue."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")

    raw = {"task_id": "single-task-001", "status": "needs-review",
           "job_id": "accepted-job", "attempt_id": "claim-1"}

    async def submit(**_kwargs):
        return dict(raw)

    monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
    result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=True)
    assert result["ok"] is True
    assert result["result"]["job_id"] == "accepted-job"
    assert result["result"]["status"] == "needs-review"


@pytest.mark.asyncio
async def test_direct_opencode_not_accepted_result_is_outer_failure(monkeypatch):
    """Direct run_opencode uses the same no-success-before-submit contract."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")

    raw = {"task_id": "single-task-001", "status": "not-accepted",
           "job_id": None, "error": "async submit did not produce job",
           "retryable": True}
    monkeypatch.delenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", raising=False)
    monkeypatch.setattr(agent_adapter, "_project_run_opencode", lambda *_a, **_k: dict(raw))
    result = await agent_adapter.gateway_run_opencode("test", "single-task-001", async_submit=True)
    assert result["ok"] is False
    assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
    assert result["result"] == raw
    assert "success_text" not in result["meta"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,raw",
    [
        ("run_agent", {
            "task_id": "single-task-001", "status": "blocked", "job_id": None,
            "error": "fleet pool at capacity", "retryable": True,
        }),
        ("run_agent", {
            "task_id": "single-task-001", "status": "blocked", "job_id": "previous-job",
            "error": "terminal replay blocked", "retryable": True,
        }),
        ("run_agent", {
            "task_id": "single-task-001", "status": "needs-review", "job_id": None,
            "attempt_id": "attempt-42", "retryable": True,
        }),
        ("run_agent", {
            "task_id": "single-task-001", "status": "error", "job_id": "old-job",
            "error": "pre-submit validation failure",
        }),
        ("run_opencode", {
            "task_id": "single-task-001", "status": "not-accepted", "job_id": None,
            "error": "executor admission denied", "retryable": True,
        }),
    ],
)
async def test_canonical_success_contradicting_inner_submission_is_rejected(
    monkeypatch, tool, raw
):
    """An already-wrapped ok=true cannot override explicit non-acceptance."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
    wrapped = {
        "ok": True,
        "tool": tool,
        "result": dict(raw),
        "error": None,
        "meta": {"success_text": "Submitted agent task.", "source": "agent"},
    }

    if tool == "run_agent":
        async def submit(**_kwargs):
            return wrapped

        monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
        result = await agent_adapter.gateway_run_agent(
            "test", "single-task-001", async_submit=True
        )
    else:
        monkeypatch.delenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", raising=False)
        monkeypatch.setattr(
            agent_adapter, "_project_run_opencode",
            lambda *_args, **_kwargs: wrapped,
        )
        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=True
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "AGENT_SUBMISSION_FAILED"
    assert result["result"] == raw
    assert "success_text" not in result["meta"]
    if raw["status"] == "needs-review":
        assert result["error"]["retryable"] is False
        assert result["result"]["attempt_id"] == "attempt-42"
    elif raw.get("job_id") == "previous-job":
        assert result["error"]["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status,exit_code,job_id", [
    ("needs-review", None, "durable-job"),
    ("blocked", 0, "terminal-job"),
])
async def test_canonical_success_with_evidenced_job_is_left_intact(
    monkeypatch, status, exit_code, job_id
):
    """Do not reject genuine accepted/terminal results or rewrite their metadata."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
    raw = {"task_id": "single-task-001", "status": status, "job_id": job_id}
    if exit_code is not None:
        raw["exit_code"] = exit_code
    wrapped = {
        "ok": True,
        "tool": "run_agent",
        "result": raw,
        "error": None,
        "meta": {"source": "agent", "idempotency": "original"},
    }

    async def submit(**_kwargs):
        return wrapped

    monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
    result = await agent_adapter.gateway_run_agent(
        "test", "single-task-001", async_submit=True
    )
    assert result is wrapped
    assert result["meta"]["idempotency"] == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["run_agent", "run_opencode"])
async def test_canonical_success_with_nonzero_terminal_exit_is_an_error(
    monkeypatch, tool
):
    """Prewrapped success cannot bypass run_tool_async's nonzero-exit rejection."""
    import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter

    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
    raw = {
        "task_id": "single-task-001", "status": "blocked",
        "job_id": "terminal-job", "exit_code": 1,
        "retryable": True,
    }
    wrapped = {
        "ok": True, "tool": tool, "result": raw, "error": None,
        "meta": {"success_text": "Submitted agent task.", "source": "agent"},
    }
    if tool == "run_agent":
        async def submit(**_kwargs):
            return wrapped

        monkeypatch.setattr(agent_adapter, "_submit_agent_with_fleet", submit)
        result = await agent_adapter.gateway_run_agent("test", "single-task-001", async_submit=True)
    else:
        monkeypatch.delenv("MCP_OPENCODE_FLEET_ADMISSION_ENABLED", raising=False)
        monkeypatch.setattr(
            agent_adapter, "_project_run_opencode",
            lambda *_args, **_kwargs: wrapped,
        )
        result = await agent_adapter.gateway_run_opencode(
            "test", "single-task-001", async_submit=True
        )
    assert result["ok"] is False, result
    assert result["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert result["error"]["retryable"] is False
    assert result["result"] == raw
    assert "success_text" not in result["meta"]
