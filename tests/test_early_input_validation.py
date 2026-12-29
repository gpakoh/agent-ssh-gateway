"""Early (near-boundary) input validation for MCP control-plane adapters.

Pure local/schema errors must return typed ``INVALID_INPUT`` before any
token lookup, registry access, or network I/O -- the same contract that
``gitea_merge_pull_request`` already honours. Each test below monkeypatches
the expensive seams to raise ``AssertionError`` if they are reached, so a
late validation (or a missing one) fails loudly instead of silently
depending on a live backend.
"""

from __future__ import annotations

import pytest

from examples.mcp_server.mcp_infra.adapters import remote

SHA = "a" * 40
SHA256 = "a" * 64
STATE_SHA256 = "b" * 64


def _forbid_client(monkeypatch: pytest.MonkeyPatch) -> None:
    def client_must_not_run(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("gitea client must not be constructed before input validation")

    monkeypatch.setattr(remote, "_server_gitea_client", client_must_not_run)


def _forbid_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    def registry_must_not_run(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("workspace registry must not be accessed before input validation")

    monkeypatch.setattr(remote, "_server_workspace_registry", registry_must_not_run)


def _assert_invalid(result: dict, field: str) -> None:
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert result["error"]["details"]["field"] == field


@pytest.mark.asyncio
async def test_close_pull_request_rejects_non_int_pull_number_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "owner", "repo", "25", SHA, "superseded", superseding_ref="refs/heads/new"
    )
    _assert_invalid(result, "pull_number")


@pytest.mark.asyncio
async def test_close_pull_request_rejects_non_string_head_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "owner", "repo", 25, 12345, "superseded", superseding_ref="refs/heads/new"
    )
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_delete_branch_rejects_bad_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch("owner", "repo", "feature/x", "abc")
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_delete_branch_rejects_protected_branch_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch("owner", "repo", "main", SHA)
    _assert_invalid(result, "branch")


@pytest.mark.asyncio
async def test_set_branch_protection_rejects_bad_state_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_set_branch_protection(
        "owner", "repo", "main", "not-a-sha", True, [], 1, True, True, True, "tighten"
    )
    _assert_invalid(result, "expected_state_sha256")


@pytest.mark.asyncio
async def test_set_branch_protection_rejects_bad_approvals_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_set_branch_protection(
        "owner", "repo", "main", STATE_SHA256, True, [], True, True, True, True, "tighten"
    )
    _assert_invalid(result, "required_approvals")


@pytest.mark.asyncio
async def test_delete_branch_protection_rejects_bad_reason_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch_protection("owner", "repo", "main", STATE_SHA256, "")
    _assert_invalid(result, "reason")


@pytest.mark.asyncio
async def test_create_branch_at_sha_rejects_bad_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_create_branch_at_sha("owner", "repo", "feature/x", "zz")
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_create_branch_at_sha_rejects_empty_branch_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_create_branch_at_sha("owner", "repo", "  ", SHA)
    _assert_invalid(result, "branch")


@pytest.mark.asyncio
async def test_set_default_branch_rejects_bad_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_set_default_branch("owner", "repo", "develop", "bad", "main", SHA)
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_provision_actions_secret_rejects_bad_source_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_provision_actions_secret(
        "owner", "repo", "TOKEN", "registry_token", "bad", "provision"
    )
    _assert_invalid(result, "expected_source_sha256")


@pytest.mark.asyncio
async def test_rerun_action_run_rejects_bad_run_id_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_rerun_action_run("owner", "repo", 0, SHA)
    _assert_invalid(result, "run_id")


@pytest.mark.asyncio
async def test_rerun_action_run_rejects_bad_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_rerun_action_run("owner", "repo", 42, "not-a-sha")
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_rerun_action_job_rejects_bad_job_id_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_rerun_action_job("owner", "repo", 42, "job", SHA)
    _assert_invalid(result, "job_id")


@pytest.mark.asyncio
async def test_cancel_action_run_rejects_bad_attempt_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_cancel_action_run("owner", "repo", 42, SHA, -1)
    _assert_invalid(result, "expected_run_attempt")


@pytest.mark.asyncio
async def test_cancel_action_run_rejects_uppercase_sha_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_cancel_action_run("owner", "repo", 42, SHA.upper(), 1)
    _assert_invalid(result, "expected_head_sha")


@pytest.mark.asyncio
async def test_push_local_ref_rejects_bad_sha_before_token_and_registry(monkeypatch):
    _forbid_client(monkeypatch)
    _forbid_registry(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_push_local_ref(
        "project", "task-1", "owner", "repo", "feature/x", "not-a-sha"
    )
    _assert_invalid(result, "expected_sha")


@pytest.mark.asyncio
async def test_push_local_ref_rejects_bad_destination_before_token_and_registry(monkeypatch):
    _forbid_client(monkeypatch)
    _forbid_registry(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_push_local_ref("project", "task-1", "owner", "repo", "main", SHA)
    _assert_invalid(result, "destination_branch")


@pytest.mark.asyncio
async def test_materialize_task_candidate_rejects_bad_diff_sha_before_registry(monkeypatch):
    _forbid_registry(monkeypatch)
    monkeypatch.setattr(
        remote,
        "_server_agent_client",
        lambda: (_ for _ in ()).throw(AssertionError("agent client must not run")),
    )
    result = await remote.gitea_materialize_task_candidate(
        "project", "task-1", "owner", "repo", "feature/x", "bad-diff-sha"
    )
    _assert_invalid(result, "expected_diff_sha256")


@pytest.mark.asyncio
async def test_materialize_task_candidate_rejects_bad_destination_before_registry(monkeypatch):
    _forbid_registry(monkeypatch)
    result = await remote.gitea_materialize_task_candidate(
        "project", "task-1", "owner", "repo", "main", SHA256
    )
    _assert_invalid(result, "destination_branch")


@pytest.mark.asyncio
async def test_push_local_ref_rejects_non_string_destination_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    _forbid_registry(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_push_local_ref(
        "project",
        "task-1",
        "owner",
        "repo",
        None,
        SHA,  # type: ignore[arg-type]
    )
    _assert_invalid(result, "destination_branch")


@pytest.mark.asyncio
async def test_materialize_task_candidate_rejects_non_string_destination_before_registry(
    monkeypatch,
):
    _forbid_registry(monkeypatch)
    result = await remote.gitea_materialize_task_candidate(
        "project",
        "task-1",
        "owner",
        "repo",
        123,
        SHA256,  # type: ignore[arg-type]
    )
    _assert_invalid(result, "destination_branch")


@pytest.mark.asyncio
async def test_get_branch_protection_rejects_empty_name_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_get_branch_protection("owner", "repo", "  ")
    _assert_invalid(result, "name")


@pytest.mark.asyncio
async def test_secret_source_status_rejects_unknown_source_before_file_read(monkeypatch):
    def read_must_not_run(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("secret source file must not be read for unapproved source_id")

    monkeypatch.setattr(remote, "read_approved_secret_source", read_must_not_run)
    result = await remote.gitea_actions_secret_source_status("not-approved")
    _assert_invalid(result, "source_id")


# --- #884: gitea_close_pull_request / gitea_delete_branch strict types ---
# These two destructive tools used to coerce reason/superseding_ref and
# cleanup_reason through str() and (for delete_branch) checked the cleanup
# reason only after the token lookup. All of them must now fail with typed
# INVALID_INPUT before GITEA_TOKEN is even consulted.


@pytest.mark.asyncio
async def test_close_pull_request_rejects_non_string_reason_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "owner", "repo", 25, SHA, 123, superseding_ref="refs/heads/new"  # type: ignore[arg-type]
    )
    _assert_invalid(result, "reason")


@pytest.mark.asyncio
async def test_close_pull_request_rejects_non_string_superseding_ref_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "owner", "repo", 25, SHA, "superseded", superseding_ref=123  # type: ignore[arg-type]
    )
    _assert_invalid(result, "superseding_ref")


@pytest.mark.asyncio
async def test_close_pull_request_rejects_bad_owner_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "bad owner", "repo", 25, SHA, "superseded", superseding_ref="refs/heads/new"
    )
    _assert_invalid(result, "owner")


@pytest.mark.asyncio
async def test_close_pull_request_rejects_bad_superseding_shape_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_close_pull_request(
        "owner", "repo", 25, SHA, "superseded", superseding_ref="refs/tags/v1"
    )
    _assert_invalid(result, "superseding_ref")


@pytest.mark.asyncio
async def test_delete_branch_rejects_bad_owner_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch("bad owner", "repo", "feature/x", SHA)
    _assert_invalid(result, "owner")


@pytest.mark.asyncio
async def test_delete_branch_rejects_non_string_branch_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch("owner", "repo", 123, SHA)  # type: ignore[arg-type]
    _assert_invalid(result, "branch")


@pytest.mark.asyncio
async def test_delete_branch_rejects_short_cleanup_reason_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch(
        "owner", "repo", "feature/x", SHA, closed_unmerged_cleanup_reason="too short"
    )
    _assert_invalid(result, "closed_unmerged_cleanup_reason")


@pytest.mark.asyncio
async def test_delete_branch_rejects_non_string_cleanup_reason_before_token(monkeypatch):
    _forbid_client(monkeypatch)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_delete_branch(
        "owner", "repo", "feature/x", SHA, closed_unmerged_cleanup_reason=12345  # type: ignore[arg-type]
    )
    _assert_invalid(result, "closed_unmerged_cleanup_reason")
