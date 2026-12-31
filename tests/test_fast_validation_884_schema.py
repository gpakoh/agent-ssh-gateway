"""#884: schema validation before token lookup / client creation / network.

Covers the surfaces added after PRs #1309/#1310: GitHub read tools,
coordination write/read tools, agent read/run tools, and the Docker
inspect/logs/rmi/volume_rm read/write paths. Every invalid input must
return a typed INVALID_INPUT before the expensive seam is touched; the
seams are patched to raise AssertionError if reached, so a late
validation fails loudly instead of depending on a live backend.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import examples.mcp_server.mcp_infra.adapters.agent as agent_adapter
from examples.mcp_server.mcp_infra.adapters import coordination_adapter as coord
from examples.mcp_server.mcp_infra.adapters import docker as dock
from examples.mcp_server.mcp_infra.adapters import remote

VALID_TASK = "test-agent-001"
VALID_SHA256 = "a" * 64


def _assert_invalid(result: dict, field: str) -> None:
    assert result["ok"] is False, result
    assert result["error"]["code"] == "INVALID_INPUT", result
    assert result["error"]["retryable"] is False, result
    assert result["error"]["details"]["field"] == field, result


def _forbid_github_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        remote, "_server_github_client",
        lambda: (_ for _ in ()).throw(AssertionError("GitHub client must not be constructed")),
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def _forbid_coord_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        coord, "server_attr",
        lambda name: (_ for _ in ()).throw(AssertionError(f"server seam {name} must not be touched")),
    )
    monkeypatch.setattr(
        coord, "_connection",
        AsyncMock(side_effect=AssertionError("_connection must not be called")),
    )
    monkeypatch.delenv("GITEA_TOKEN", raising=False)


def _forbid_docker_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dock, "_docker_client",
        lambda: (_ for _ in ()).throw(AssertionError("Docker client must not be constructed")),
    )


def _forbid_agent_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_adapter, "_server_client",
        lambda: (_ for _ in ()).throw(AssertionError("gateway client must not be constructed")),
    )
    monkeypatch.setattr(
        agent_adapter, "_server_agent_client",
        lambda: (_ for _ in ()).throw(AssertionError("agent client must not be constructed")),
    )
    monkeypatch.setattr(
        agent_adapter, "_server_agent_router",
        lambda: (_ for _ in ()).throw(AssertionError("agent router must not be touched")),
    )
    monkeypatch.setattr(
        agent_adapter, "get_fleet_runtime",
        AsyncMock(side_effect=AssertionError("fleet runtime must not be consulted")),
    )


# ── GitHub read tools ─────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (remote.github_get_repo, ("../admin", "repo")),
        (remote.github_get_repo, ("owner", "")),
        (remote.github_get_repo, (None, "repo")),
        (remote.github_get_repo, ("owner", 42)),
        (remote.github_list_branches, ("../admin", "repo")),
        (remote.github_list_commits, ("owner", "../admin")),
        (remote.github_get_file, ("owner", "")),
        (remote.github_list_issues, (None, "repo")),
        (remote.github_get_issue, ("owner", 42)),
        (remote.github_list_pull_requests, ("owner", "bad repo")),
        (remote.github_get_pull_request, (True, "repo")),
    ],
)
async def test_github_identity_rejected_before_client(tool, args, monkeypatch):
    _forbid_github_client(monkeypatch)
    # args are (owner, repo) with one of them invalid; the keyword
    # defaults below are valid, so only the identity check can fail.
    call = cast(Any, tool)
    if tool is remote.github_list_branches:
        result = await call(*args, per_page=30)
    elif tool is remote.github_list_commits:
        result = await call(*args, sha=None, per_page=30)
    elif tool is remote.github_get_file:
        result = await call(*args, path="", branch=None)
    elif tool in (remote.github_list_issues, remote.github_list_pull_requests):
        result = await call(*args, state="open", per_page=30)
    elif tool is remote.github_get_issue:
        result = await call(*args, issue_number=1)
    elif tool is remote.github_get_pull_request:
        result = await call(*args, pull_number=1)
    else:
        result = await call(*args)
    _assert_invalid(result, "owner" if args[0] != "owner" else "repo")


@pytest.mark.asyncio
@pytest.mark.parametrize("per_page", [0, -1, 51, 500, True, "30", None])
async def test_github_list_per_page_rejected_before_client(per_page, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_list_branches("owner", "repo", per_page=per_page)
    _assert_invalid(result, "per_page")
    assert result["error"]["details"]["max_value"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["INVALID", "", None, 42, "Open"])
async def test_github_list_state_rejected_before_client(state, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_list_issues("owner", "repo", state=state, per_page=30)
    _assert_invalid(result, "state")
    assert result["error"]["details"]["allowed_values"] == ["all", "closed", "open"]


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [0, -1, True, "42", None, 1.5])
async def test_github_get_issue_number_rejected_before_client(number, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_get_issue("owner", "repo", number)
    _assert_invalid(result, "issue_number")


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [0, -1, True, "42", None])
async def test_github_get_pull_request_number_rejected_before_client(number, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_get_pull_request("owner", "repo", number)
    _assert_invalid(result, "pull_number")


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", ["", "  ", "../etc", "a..b", "x" * 256, 42, True])
async def test_github_list_commits_sha_rejected_before_client(sha, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_list_commits("owner", "repo", sha=sha, per_page=30)
    _assert_invalid(result, "sha")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["../secret", "/abs", "a//b", "a/./b", 42, None])
async def test_github_get_file_path_rejected_before_client(path, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_get_file("owner", "repo", path=path)
    _assert_invalid(result, "path")


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["", "../x", "a..b", "x" * 256, 42])
async def test_github_get_file_branch_rejected_before_client(branch, monkeypatch):
    _forbid_github_client(monkeypatch)
    result = await remote.github_get_file("owner", "repo", path="README.md", branch=branch)
    _assert_invalid(result, "branch")


@pytest.mark.asyncio
async def test_github_valid_inputs_reach_client(monkeypatch):
    client = MagicMock()
    client.get_repo = AsyncMock(return_value={
        "login": "owner", "full_name": "owner/repo", "private": False,
        "default_branch": "main", "permissions": {}, "stargazers_count": 1,
        "forks_count": 0, "watchers_count": 1, "open_issues_count": 0,
        "topics": [],
    })
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(remote, "_server_github_client", lambda: lambda token: client)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    result = await remote.github_get_repo("owner", "repo")
    assert result["ok"] is True, result


# ── Coordination tools ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["", "bad project", None, 42, "a" * 101])
async def test_coord_open_project_rejected_before_connection(project, monkeypatch):
    _forbid_coord_seams(monkeypatch)
    result = await coord.coord_open(project, 1)
    _assert_invalid(result, "project")


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_number", [0, -1, True, "1", None, 1.5])
async def test_coord_open_issue_number_rejected_before_connection(issue_number, monkeypatch):
    _forbid_coord_seams(monkeypatch)
    result = await coord.coord_open("agent-ssh-gateway", issue_number)
    _assert_invalid(result, "issue_number")


@pytest.mark.asyncio
async def test_coord_open_history_cursor_type_rejected_before_connection(monkeypatch):
    _forbid_coord_seams(monkeypatch)
    result = await coord.coord_open(
        "agent-ssh-gateway", 1, history_cursor=cast(Any, 42)
    )
    _assert_invalid(result, "history_cursor")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"source_project": "bad project"}, "source_project"),
        ({"target_project": "bad project"}, "target_project"),
        ({"title": ""}, "title"),
        ({"title": "x" * 161}, "title"),
        ({"message": ""}, "body"),
        ({"message": "x" * 6001}, "body"),
        ({"request_key": "SHORT"}, "request_key"),
        ({"request_key": "UPPERCASE-KEY-1"}, "request_key"),
    ],
)
async def test_coord_create_rejected_before_connection(kwargs, field, monkeypatch):
    _forbid_coord_seams(monkeypatch)
    base: dict[str, Any] = {
        "source_project": "agent-ssh-gateway",
        "target_project": "agent-ssh-gateway",
        "title": "Title",
        "message": "Body",
        "request_key": "coord-create-key-1",
    }
    base.update(kwargs)
    result = await coord.coord_create(**base)
    _assert_invalid(result, field)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "kwargs", "field"),
    [
        ("coord_reply", {"project": "bad project"}, "project"),
        ("coord_reply", {"issue_number": 0}, "issue_number"),
        ("coord_reply", {"message": ""}, "message"),
        ("coord_reply", {"request_key": "BAD"}, "request_key"),
        ("coord_accept", {"issue_number": -1}, "issue_number"),
        ("coord_accept", {"message": "x" * 6001}, "message"),
        ("coord_update", {"issue_number": 0}, "issue_number"),
        ("coord_update", {"request_key": "BAD"}, "request_key"),
    ],
)
async def test_coord_mutate_rejected_before_connection(tool, kwargs, field, monkeypatch):
    _forbid_coord_seams(monkeypatch)
    base: dict[str, Any] = {
        "project": "agent-ssh-gateway",
        "issue_number": 1,
        "message": "Evidence",
        "request_key": "coord-mutate-key-1",
    }
    if tool == "coord_update":
        base["state"] = "accepted"
    base.update(kwargs)
    result = await getattr(coord, tool)(**base)
    _assert_invalid(result, field)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"project": "bad project"}, "project"),
        ({"issue_number": 0}, "issue_number"),
        ({"resolution_event_id": 0}, "resolution_event_id"),
        ({"expected_state_sha256": "A" * 64}, "expected_state_sha256"),
        ({"expected_state_sha256": "a" * 63}, "expected_state_sha256"),
        ({"request_key": "BAD"}, "request_key"),
        ({"reason": ""}, "reason"),
        ({"reason": "x" * 501}, "reason"),
    ],
)
async def test_coord_close_rejected_before_connection(kwargs, field, monkeypatch):
    _forbid_coord_seams(monkeypatch)
    base: dict[str, Any] = {
        "project": "agent-ssh-gateway",
        "issue_number": 1,
        "resolution_event_id": 2,
        "expected_state_sha256": VALID_SHA256,
        "request_key": "coord-close-key-1",
        "reason": "reviewed",
    }
    base.update(kwargs)
    result = await coord.coord_close(**base)
    _assert_invalid(result, field)


# ── Agent tools ───────────────────────────────────────────────────────


@pytest.mark.parametrize("task_id", ["", "bad", "UPPER-CASE-001", None, 42, "../x"])
def test_agent_read_task_id_rejected_before_client(task_id, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_read_agent_status("test", task_id)
    _assert_invalid(result, "task_id")


@pytest.mark.parametrize("task_id", ["", "bad", None, 42])
def test_agent_read_report_diff_rejected_before_client(task_id, monkeypatch):
    _forbid_agent_client(monkeypatch)
    _assert_invalid(agent_adapter.gateway_read_agent_report("test", task_id), "task_id")
    _assert_invalid(agent_adapter.gateway_read_agent_diff("test", task_id), "task_id")


@pytest.mark.parametrize("tail_lines", [0, -1, 1001, True, "20", None])
def test_agent_read_log_tail_rejected_before_client(tail_lines, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_read_agent_log("test", VALID_TASK, tail_lines=tail_lines)
    _assert_invalid(result, "tail_lines")


@pytest.mark.parametrize("artifact", ["", "../secret", "not-an-artifact", None, 42])
def test_agent_read_artifact_rejected_before_client(artifact, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_read_agent_artifact("test", VALID_TASK, artifact=artifact)
    _assert_invalid(result, "artifact")


@pytest.mark.parametrize("max_bytes", [0, -1, 65537, True, "1024"])
def test_agent_read_artifact_max_bytes_rejected_before_client(max_bytes, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_read_agent_artifact(
        "test", VALID_TASK, artifact="agent-status.md", max_bytes=max_bytes
    )
    _assert_invalid(result, "tail_lines")


@pytest.mark.parametrize("stale", [0, 59, 86401, True, "600"])
def test_agent_status_stale_rejected_before_client(stale, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_agent_status("test", VALID_TASK, stale_after_seconds=stale)
    _assert_invalid(result, "stale_after_seconds")


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"tail_lines": 0}, "tail_lines"),
        ({"tail_lines": 1001}, "tail_lines"),
        ({"stale_after_seconds": 59}, "stale_after_seconds"),
        ({"reasoning_loop_after_seconds": 29}, "reasoning_loop_after_seconds"),
        ({"reasoning_loop_after_seconds": 86401}, "reasoning_loop_after_seconds"),
    ],
)
def test_agent_inspect_ranges_rejected_before_client(kwargs, field, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = agent_adapter.gateway_inspect_agent_task("test", VALID_TASK, **kwargs)
    _assert_invalid(result, field)


@pytest.mark.parametrize("task_id", ["", "bad", None, 42])
def test_agent_cancel_and_archive_rejected_before_client(task_id, monkeypatch):
    _forbid_agent_client(monkeypatch)
    _assert_invalid(agent_adapter.gateway_cancel_agent_task("test", task_id), "task_id")
    _assert_invalid(agent_adapter.gateway_archive_agent_task("test", task_id), "task_id")


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"source_task_id": "bad"}, "task_id"),
        ({"retry_task_id": "bad"}, "task_id"),
        ({"retry_task_id": "test-agent-001"}, "retry_task_id"),
        ({"continuation_prompt": "x" * 401}, "continuation_prompt"),
        ({"continuation_prompt": 42}, "continuation_prompt"),
    ],
)
def test_agent_retry_rejected_before_client(kwargs, field, monkeypatch):
    _forbid_agent_client(monkeypatch)
    base: dict[str, Any] = {
        "project": "test",
        "source_task_id": "test-agent-001",
        "retry_task_id": "test-agent-002",
        "continuation_prompt": None,
    }
    base.update(kwargs)
    result = agent_adapter.gateway_retry_agent_task(**base)
    _assert_invalid(result, field)


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", ["", "bad", None, 42])
async def test_agent_run_opencode_rejected_before_fleet(task_id, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = await agent_adapter.gateway_run_opencode("test", task_id)
    _assert_invalid(result, "task_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", ["", "bad", None, 42])
async def test_agent_run_agent_rejected_before_fleet(task_id, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = await agent_adapter.gateway_run_agent("test", task_id)
    _assert_invalid(result, "task_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("async_submit", ["yes", 1, None])
async def test_agent_run_async_submit_type_rejected_before_fleet(async_submit, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = await agent_adapter.gateway_run_opencode(
        "test", VALID_TASK, async_submit=async_submit
    )
    _assert_invalid(result, "async_submit")


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [42, True, ["x"]])
async def test_agent_run_model_type_rejected_before_fleet(model, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = await agent_adapter.gateway_run_agent("test", VALID_TASK, model=model)
    _assert_invalid(result, "model")


@pytest.mark.asyncio
@pytest.mark.parametrize("task_ids", [None, 42, "", "   ", "bad\nbad", "same-task-001\nsame-task-001"])
async def test_agent_run_agents_batch_rejected_before_fleet(task_ids, monkeypatch):
    _forbid_agent_client(monkeypatch)
    result = await agent_adapter.gateway_run_agents("test", task_ids)
    _assert_invalid(result, "task_ids")


@pytest.mark.asyncio
async def test_agent_run_agents_too_many_rejected_before_fleet(monkeypatch):
    _forbid_agent_client(monkeypatch)
    task_ids = "\n".join(f"task-{i:03d}-001" for i in range(65))
    result = await agent_adapter.gateway_run_agents("test", task_ids)
    _assert_invalid(result, "task_ids")


@pytest.mark.asyncio
async def test_agent_run_agents_valid_batch_reaches_fleet(monkeypatch):
    fleet = MagicMock()
    fleet.submit = AsyncMock(return_value={"task_id": "x", "status": "running", "job_id": "j"})
    monkeypatch.setattr(agent_adapter, "get_fleet_runtime", AsyncMock(return_value=fleet))
    monkeypatch.setattr(agent_adapter, "_agent_router_terminal_observer", lambda: None)
    monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
    result = await agent_adapter.gateway_run_agents("test", "task-alpha-001\ntask-beta-001")
    assert fleet.submit.await_count == 2, result


# ── Docker tools ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", None, 42, ["web"]])
async def test_docker_network_inspect_name_rejected_before_client(name, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_network_inspect(name)
    _assert_invalid(result, "name")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", None, 42])
async def test_docker_inspect_name_rejected_before_client(name, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_inspect(name)
    _assert_invalid(result, "name")


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["", "   ", None, 42])
async def test_docker_logs_container_rejected_before_client(container, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_logs(container, tail=200)
    _assert_invalid(result, "container")


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [0, -1, 1001, True, "200", None])
async def test_docker_logs_tail_rejected_before_client(tail, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_logs("web", tail=tail)
    _assert_invalid(result, "tail")


@pytest.mark.asyncio
@pytest.mark.parametrize("images", ["alpine", None, 42, {"a": 1}])
async def test_docker_rmi_non_list_rejected_before_client(images, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_rmi(images)
    assert result["ok"] is False, result
    assert result["error"]["code"] == "DOCKER_RMI_INVALID_REFERENCE", result
    assert result["error"]["message"] == "docker_rmi accepts 1-5 images.", result


@pytest.mark.asyncio
@pytest.mark.parametrize("volumes", ["my_volume", None, 42, {"a": 1}])
async def test_docker_volume_rm_non_list_rejected_before_client(volumes, monkeypatch):
    _forbid_docker_client(monkeypatch)
    result = await dock.docker_volume_rm(volumes)
    assert result["ok"] is False, result
    assert result["error"]["code"] == "DOCKER_VOLUME_RM_INVALID_NAME", result
    assert result["error"]["message"] == "docker_volume_rm accepts 1-5 volumes.", result
