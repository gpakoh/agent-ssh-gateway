"""Security and contract tests for the narrow Gitea PR merge tool."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from examples.mcp_client_remote.fleet.gitea_client import (
    GiteaClient,
    GiteaMutationOutcomeUnknown,
)
from examples.mcp_server.mcp_infra.adapters import remote

SHA = "a" * 40
BASE_SHA = "1" * 40
NEW_BASE_SHA = "2" * 40
_DEFAULT_WORKFLOW_PAYLOAD = object()
_DEFAULT_BRANCH_POLICY_PAYLOAD = object()


@pytest.mark.asyncio
async def test_client_merge_pr_uses_fixed_endpoint_and_optimistic_head_lock(monkeypatch):
    client = GiteaClient("token")
    post = AsyncMock(return_value={})
    monkeypatch.setattr(client, "_post", post)
    try:
        result = await client.merge_pull_request(
            "owner",
            "repo",
            25,
            expected_head_sha=SHA.upper(),
        )
    finally:
        await client.aclose()

    assert result == {}
    post.assert_awaited_once_with(
        "/repos/{owner}/{repo}/pulls/{number}/merge",
        {"Do": "merge", "head_commit_id": SHA},
        owner="owner",
        repo="repo",
        number=25,
    )


@pytest.mark.asyncio
async def test_client_merge_pr_sends_squash_method_verbatim(monkeypatch):
    client = GiteaClient("token")
    post = AsyncMock(return_value={})
    monkeypatch.setattr(client, "_post", post)
    try:
        result = await client.merge_pull_request(
            "owner",
            "repo",
            25,
            expected_head_sha=SHA,
            method="squash",
        )
    finally:
        await client.aclose()

    assert result == {}
    post.assert_awaited_once_with(
        "/repos/{owner}/{repo}/pulls/{number}/merge",
        {"Do": "squash", "head_commit_id": SHA},
        owner="owner",
        repo="repo",
        number=25,
    )


@pytest.mark.asyncio
async def test_client_merge_pr_rejects_invalid_sha_and_unsupported_methods(monkeypatch):
    client = GiteaClient("token")
    post = AsyncMock(return_value={})
    monkeypatch.setattr(client, "_post", post)
    try:
        with pytest.raises(ValueError, match="40-character SHA-1"):
            await client.merge_pull_request("owner", "repo", 1, expected_head_sha="abc")
        with pytest.raises(ValueError, match="merge method must be one of"):
            await client.merge_pull_request(
                "owner", "repo", 1, expected_head_sha=SHA, method="rebase"
            )
        with pytest.raises(ValueError, match="pull_number"):
            await client.merge_pull_request("owner", "repo", 0, expected_head_sha=SHA)
    finally:
        await client.aclose()

    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_client_merge_pr_marks_malformed_success_body_as_ambiguous(monkeypatch):
    client = GiteaClient("token")
    request = httpx.Request("POST", "https://git.example/api/v1/repos/owner/repo/pulls/25/merge")
    response = httpx.Response(200, request=request, content=b"{not-json")
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(client._client, "post", post)
    try:
        with pytest.raises(GiteaMutationOutcomeUnknown, match="undecodable success response"):
            await client.merge_pull_request("owner", "repo", 25, expected_head_sha=SHA)
    finally:
        await client.aclose()

    assert post.await_count == 1


class FakeMergeClient:
    def __init__(
        self,
        token: str,
        *,
        ci_conclusion: str = "success",
        head_sha: str = SHA,
        base_sha: str = BASE_SHA,
        latest_head_sha: str | None = None,
        latest_base_sha: str | None = None,
        behind_by: int = 0,
        merge_exception: Exception | None = None,
        apply_merge: bool = True,
        post_merge_read_failures: int = 0,
        workflow_payload: object = _DEFAULT_WORKFLOW_PAYLOAD,
        second_ci_run: dict[str, object] | None = None,
        ci_head_sha: str | None = None,
        ci_event: str = "pull_request",
        default_branch: str = "master",
        base_ref: str = "master",
        branch_policy_payload: object = _DEFAULT_BRANCH_POLICY_PAYLOAD,
        second_branch_policy_payload: object | None = None,
    ):
        assert token == "token"
        self.ci_conclusion = ci_conclusion
        self.head_sha = head_sha
        self.base_sha = base_sha
        self.latest_head_sha = latest_head_sha
        self.latest_base_sha = latest_base_sha
        self.behind_by = behind_by
        self.merge_exception = merge_exception
        self.apply_merge = apply_merge
        self.post_merge_read_failures = post_merge_read_failures
        self.workflow_payload = (
            {"total_count": 1, "workflows": [{"id": "ci.yml", "name": "CI", "state": "active"}]}
            if workflow_payload is _DEFAULT_WORKFLOW_PAYLOAD
            else workflow_payload
        )
        self.second_ci_run = second_ci_run
        self.ci_head_sha = ci_head_sha
        self.ci_event = ci_event
        self.default_branch = default_branch
        self.base_ref = base_ref
        self.branch_policy_payload = (
            {"enable_status_check": True, "status_check_contexts": ["CI / Change scope (pull_request)"]}
            if branch_policy_payload is _DEFAULT_BRANCH_POLICY_PAYLOAD
            else branch_policy_payload
        )
        self.second_branch_policy_payload = second_branch_policy_payload
        self.branch_reads = 0
        self.merged = False
        self.compare_calls: list[tuple[str, str]] = []
        self.merge_calls: list[dict] = []
        self.action_run_pages: list[int] = []
        self.operations: list[str] = []
        self.workflow_reads = 0
        self.pr_reads = 0
        self._last_ci_run: dict[str, object] | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get_pull_request(self, owner: str, repo: str, pull_number: int):
        self.pr_reads += 1
        if self.merge_calls and self.post_merge_read_failures > 0:
            self.post_merge_read_failures -= 1
            raise httpx.ReadTimeout("lost post-merge response")
        current_head_sha = (
            self.head_sha if self.pr_reads == 1 else self.latest_head_sha or self.head_sha
        )
        current_base_sha = (
            self.base_sha if self.pr_reads == 1 else self.latest_base_sha or self.base_sha
        )
        return {
            "number": pull_number,
            "state": "closed" if self.merged else "open",
            "merged": self.merged,
            "mergeable": True,
            "merge_commit_sha": "b" * 40 if self.merged else None,
            "head": {"sha": current_head_sha, "ref": "feat/x"},
            "base": {"sha": current_base_sha, "ref": self.base_ref},
            "html_url": "https://git.example/pr/25",
        }

    async def get_repo(self, owner: str, repo: str):
        return {"default_branch": self.default_branch}

    async def get_branch(self, owner: str, repo: str, branch: str):
        assert branch == self.base_ref
        self.branch_reads += 1
        if self.branch_reads >= 2 and self.second_branch_policy_payload is not None:
            return self.second_branch_policy_payload
        return self.branch_policy_payload

    async def list_workflows(self, owner: str, repo: str):
        self.workflow_reads += 1
        self.operations.append("list_workflows")
        return self.workflow_payload

    async def list_action_runs(
        self,
        owner: str,
        repo: str,
        status: str | None,
        limit: int,
        page: int,
    ):
        assert status is None
        assert limit == 50
        assert page in {1, 2}
        self.action_run_pages.append(page)
        self.operations.append(f"list_action_runs:{page}")
        run = self.second_ci_run if self.workflow_reads >= 2 and self.second_ci_run else None
        if run is None:
            run = {
                "id": 765,
                "event": self.ci_event,
                "head_sha": self.ci_head_sha or self.head_sha,
                "status": "completed",
                "conclusion": self.ci_conclusion,
            }
        run = {
            "actor": {"login": "ci-author"},
            "trigger_actor": {"login": "ci-trigger"},
            "repository": {"name": repo, "full_name": f"{owner}/{repo}"},
            **run,
            "run_attempt": run.get("run_attempt", 1),
        }
        self._last_ci_run = run
        return {"total_count": 1, "workflow_runs": [run]}

    async def list_pull_request_workflow_runs(self, owner, repo, workflow_id):
        assert (owner, repo, workflow_id) == ("owner", "repo", "ci.yml")
        assert self._last_ci_run is not None
        return {"total_count": 1, "workflow_runs": [dict(self._last_ci_run)]}

    async def get_action_run(self, owner: str, repo: str, run_id: int):
        assert (owner, repo) == ("owner", "repo")
        assert self._last_ci_run is not None
        assert self._last_ci_run["id"] == run_id
        return dict(self._last_ci_run)

    async def list_action_run_jobs(self, owner: str, repo: str, run_id: int):
        assert (owner, repo) == ("owner", "repo")
        assert self._last_ci_run is not None
        assert run_id == self._last_ci_run["id"]
        contexts = self.branch_policy_payload.get("status_check_contexts") or []
        names = [
            context.split(" / ", 1)[1][: -len(" (pull_request)")]
            for context in contexts
            if isinstance(context, str)
            and " / " in context
            and context.endswith(" (pull_request)")
        ] or ["Change scope"]
        jobs = [
            {
                "id": index + 1,
                "run_id": run_id,
                "run_attempt": self._last_ci_run["run_attempt"],
                "head_sha": self._last_ci_run["head_sha"],
                "name": name,
                "status": "completed",
                "conclusion": "success",
            }
            for index, name in enumerate(names)
        ]
        return {"total_count": len(jobs), "jobs": jobs}

    async def compare_commits(self, owner: str, repo: str, *, base: str, head: str):
        self.compare_calls.append((base, head))
        # Read-only ancestry proof for the concurrent merge receipt. The
        # reviewed base is a parent/ancestor of the external merge commit.
        if base == self.base_sha and head == "b" * 40:
            return {"total_commits": 1, "commits": [{"sha": head}]}
        if base == "b" * 40 and head == self.base_sha:
            return {"total_commits": 0, "commits": []}
        current_head_sha = self.latest_head_sha or self.head_sha
        current_base_sha = self.latest_base_sha or self.base_sha
        if base == current_base_sha and head == current_head_sha:
            return {"total_commits": 1, "commits": [{"sha": current_head_sha}]}
        if base == current_head_sha and head == current_base_sha:
            return {"total_commits": self.behind_by, "commits": [{}] * self.behind_by}
        if base == self.base_sha and head == self.head_sha:
            return {"total_commits": 1, "commits": [{"sha": self.head_sha}]}
        if base == self.head_sha and head == self.base_sha:
            return {"total_commits": self.behind_by, "commits": [{}] * self.behind_by}
        raise AssertionError(f"unexpected compare: {base!r}...{head!r}")

    async def merge_pull_request(self, owner: str, repo: str, pull_number: int, **kwargs):
        self.operations.append("merge")
        self.merge_calls.append(
            {"owner": owner, "repo": repo, "pull_number": pull_number, **kwargs}
        )
        if self.apply_merge:
            self.merged = True
        if self.merge_exception is not None:
            raise self.merge_exception
        return {}


@pytest.mark.asyncio
async def test_adapter_refuses_wrong_attempt_jobs_before_merge_post(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_action_run_jobs

    async def stale_jobs(owner, repo, run_id):
        payload = await original(owner, repo, run_id)
        payload["jobs"][0]["run_attempt"] = 999
        return payload

    client.list_action_run_jobs = stale_jobs
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_refuses_skipped_required_job_before_merge_post(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_action_run_jobs

    async def skipped_jobs(owner, repo, run_id):
        payload = await original(owner, repo, run_id)
        payload["jobs"][0]["conclusion"] = "skipped"
        return payload

    client.list_action_run_jobs = skipped_jobs
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_NOT_GREEN"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_refuses_second_gate_job_attempt_drift_before_post(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_action_run_jobs
    reads = 0

    async def jobs_change_during_review(owner, repo, run_id):
        nonlocal reads
        reads += 1
        payload = await original(owner, repo, run_id)
        if reads == 2:
            payload["jobs"][0]["run_attempt"] = 999
        return payload

    client.list_action_run_jobs = jobs_change_during_review
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert reads == 2
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", {"name": "repo", "full_name": "wrong/repo"}),
        ("repository", None),
        ("actor", {"login": " "}),
        ("trigger_actor", None),
    ],
)
async def test_adapter_rejects_run_list_origin_without_merge_post(
    monkeypatch, field, value
):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_action_runs

    async def changed_run_origin(*args, **kwargs):
        page = await original(*args, **kwargs)
        page["workflow_runs"][0][field] = value
        return page

    client.list_action_runs = changed_run_origin
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_refuses_actor_drift_between_listing_and_exact_run(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.get_action_run

    async def changed_actor(*args, **kwargs):
        run = await original(*args, **kwargs)
        run["actor"] = {"login": "other-actor"}
        return run

    client.get_action_run = changed_actor
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_refuses_trigger_actor_drift_after_job_attestation(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.get_action_run
    reads = 0

    async def changed_actor_after_jobs(*args, **kwargs):
        nonlocal reads
        reads += 1
        run = await original(*args, **kwargs)
        if reads == 2:
            run["trigger_actor"] = {"login": "new-rerun-trigger"}
        return run

    client.get_action_run = changed_actor_after_jobs
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert reads == 2
    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_accepts_consistent_distinct_ci_actor_and_rerun_trigger(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_action_runs

    async def consistent_distinct_actors(*args, **kwargs):
        page = await original(*args, **kwargs)
        page["workflow_runs"][0]["actor"] = {"login": "ci-author"}
        page["workflow_runs"][0]["trigger_actor"] = {"login": "rerun-operator"}
        # The provider's exact run read must return the same identity.
        client._last_ci_run["trigger_actor"] = {"login": "rerun-operator"}
        return page

    client.list_action_runs = consistent_distinct_actors
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is True
    assert len(client.merge_calls) == 1


def _ci_run(
    run_id: int,
    *,
    head_sha: str = SHA,
    event: str = "pull_request",
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict[str, object]:
    return {
        "id": run_id,
        "run_attempt": 1,
        "event": event,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
    }


def _ci_page(runs: list[object], total_count: int | None = None) -> dict[str, object]:
    return {
        "total_count": len(runs) if total_count is None else total_count,
        "workflow_runs": runs,
    }


def _ci_descending_page(
    start_id: int,
    count: int,
    *,
    total_count: int,
    head_sha: str = "c" * 40,
    event: str = "pull_request",
    conclusion: str | None = "success",
) -> dict[str, object]:
    return _ci_page(
        [
            _ci_run(
                start_id - index,
                head_sha=head_sha,
                event=event,
                conclusion=conclusion,
            )
            for index in range(count)
        ],
        total_count=total_count,
    )


async def _ci_evidence_status(
    action_pages: list[object],
    workflow_payload: object = _DEFAULT_WORKFLOW_PAYLOAD,
    branch_ci_policy: str = "CI_REQUIRED",
) -> tuple[str, AsyncMock]:
    client = AsyncMock()
    client.list_workflows.return_value = (
        {"total_count": 1, "workflows": [{}]}
        if workflow_payload is _DEFAULT_WORKFLOW_PAYLOAD
        else workflow_payload
    )
    client.list_action_runs.side_effect = action_pages
    # Gitea exposes a separate exact-run read; default the fake to the
    # qualifying run at the same attempt unless a test overrides the lookup.
    candidates = [
        run
        for page in action_pages
        if isinstance(page, dict) and isinstance(page.get("workflow_runs"), list)
        for run in page["workflow_runs"]
        if isinstance(run, dict)
        and run.get("event") == "pull_request"
        and run.get("head_sha") == SHA
    ]
    if candidates:
        client.get_action_run.return_value = max(
            candidates, key=lambda run: run.get("id") if type(run.get("id")) is int else -1
        )
    status = await remote._gitea_ci_evidence(
        client, "owner", "repo", SHA, branch_ci_policy
    )
    return status, client


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"total_count": 0, "workflows": []}, 0),
        ({"total_count": 3, "workflows": []}, 3),
        ({"total_count": 3, "workflows": [{}, {}]}, 3),
        ({"total_count": 2}, 2),
        ({"workflows": [{}]}, 1),
        ({}, None),
        ({"total_count": 0, "workflows": [{}]}, None),
        ({"total_count": 1, "workflows": [{}, {}]}, None),
        ({"total_count": True, "workflows": []}, None),
        ({"total_count": "1", "workflows": []}, None),
        ({"total_count": -1, "workflows": []}, None),
        ({"workflows": {}}, None),
        (None, None),
    ],
)
def test_configured_workflow_count_requires_consistent_signals(payload, expected):
    assert remote._configured_workflow_count(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"enable_status_check": True, "status_check_contexts": ["ci"]}, "CI_REQUIRED"),
        ({"enable_status_check": True, "status_check_contexts": []}, "CI_REQUIRED"),
        (
            {"enable_status_check": False, "status_check_contexts": []},
            "CI_POLICY_NO_REQUIRED_CHECKS",
        ),
        (
            {"enable_status_check": False, "status_check_contexts": None},
            "CI_POLICY_NO_REQUIRED_CHECKS",
        ),
        ({"enable_status_check": True, "status_check_contexts": None}, "CI_POLICY_UNKNOWN"),
        ({"enable_status_check": False, "status_check_contexts": ["ci"]}, "CI_POLICY_UNKNOWN"),
        ({"enable_status_check": "false", "status_check_contexts": []}, "CI_POLICY_UNKNOWN"),
        ({"enable_status_check": False}, "CI_POLICY_UNKNOWN"),
        (None, "CI_POLICY_UNKNOWN"),
    ],
)
def test_branch_ci_policy_classifies_effective_gitea_state_strictly(payload, expected):
    assert remote._gitea_branch_ci_policy(payload) == expected


@pytest.mark.asyncio
async def test_ci_evidence_reports_product_policy_when_branch_requires_no_checks():
    empty_page = _ci_page([], total_count=0)
    status, _ = await _ci_evidence_status(
        [empty_page, empty_page],
        branch_ci_policy="CI_POLICY_NO_REQUIRED_CHECKS",
    )
    assert status == "CI_POLICY_NO_REQUIRED_CHECKS"


@pytest.mark.asyncio
async def test_ci_evidence_still_fails_closed_on_unknown_workflow_inventory():
    for payload in (
        None,
        {},
        {"total_count": 0, "workflows": [{}]},
        {"total_count": "1", "workflows": []},
        {"workflows": {}},
    ):
        status, client = await _ci_evidence_status([], workflow_payload=payload)
        assert status == "CI_EVIDENCE_INCOMPLETE"
        client.list_action_runs.assert_not_awaited()


@pytest.mark.asyncio
async def test_ci_evidence_accepts_bootstrap_green_run_without_configured_workflows():
    green_page = _ci_page([_ci_run(1)])
    status, client = await _ci_evidence_status(
        [green_page, green_page],
        workflow_payload={"total_count": 0, "workflows": []},
    )

    assert status == "CI_GREEN"
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == [1, 1]


@pytest.mark.asyncio
async def test_ci_evidence_rejects_zero_workflows_without_exact_head_run():
    empty_page = _ci_page([], total_count=0)
    status, _ = await _ci_evidence_status(
        [empty_page, empty_page],
        workflow_payload={"total_count": 0, "workflows": []},
    )
    assert status == "NO_REQUIRED_RUN_FOUND"

    push_page = _ci_page([_ci_run(1, event="push")])
    status, _ = await _ci_evidence_status(
        [push_page, push_page],
        workflow_payload={"total_count": 0, "workflows": []},
    )
    assert status == "CI_TRIGGER_INCOMPATIBLE"

    red_page = _ci_page([_ci_run(1, conclusion="failure")])
    status, _ = await _ci_evidence_status(
        [red_page, red_page],
        workflow_payload={"total_count": 0, "workflows": []},
    )
    assert status == "CI_NOT_GREEN"

    running_page = _ci_page([_ci_run(1, status="in_progress", conclusion=None)])
    status, _ = await _ci_evidence_status(
        [running_page, running_page],
        workflow_payload={"total_count": 0, "workflows": []},
    )
    assert status == "CI_NOT_GREEN"


@pytest.mark.asyncio
async def test_ci_evidence_distinguishes_no_exact_head_from_incompatible_trigger():
    stale_page = _ci_page([_ci_run(1, head_sha="c" * 40)])
    status, _ = await _ci_evidence_status([stale_page, stale_page])
    assert status == "NO_REQUIRED_RUN_FOUND"

    push_page = _ci_page([_ci_run(2, event="push")])
    status, _ = await _ci_evidence_status([push_page, push_page])
    assert status == "CI_TRIGGER_INCOMPATIBLE"


@pytest.mark.asyncio
async def test_ci_evidence_finds_exact_head_pull_request_run_on_later_page():
    total_count = remote._GITEA_CI_MAX_RUNS + 431
    first_page = _ci_descending_page(100, 50, total_count=total_count)
    second_page = _ci_descending_page(50, 50, total_count=total_count, head_sha=SHA)

    status, client = await _ci_evidence_status([first_page, second_page, first_page])

    assert status == "CI_GREEN"
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == [1, 2, 1]
    assert all(call.kwargs["status"] is None for call in client.list_action_runs.await_args_list)
    assert all(call.kwargs["limit"] == 50 for call in client.list_action_runs.await_args_list)


@pytest.mark.asyncio
async def test_ci_evidence_proves_green_head_on_first_page_beyond_max_runs():
    total_count = remote._GITEA_CI_MAX_RUNS + 431
    newest_run = _ci_run(1431, head_sha=SHA)
    older_runs = [_ci_run(1430 - index) for index in range(remote._GITEA_CI_PAGE_LIMIT - 1)]
    first_page = _ci_page([newest_run, *older_runs], total_count=total_count)

    status, client = await _ci_evidence_status([first_page, first_page])

    assert status == "CI_GREEN"
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == [1, 1]
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
async def test_ci_evidence_fails_closed_when_bounded_prefix_exhausts_without_qualifying_run():
    total_count = remote._GITEA_CI_MAX_RUNS + 431
    start_id = total_count
    pages = [
        _ci_descending_page(
            start_id - page_index * remote._GITEA_CI_PAGE_LIMIT,
            remote._GITEA_CI_PAGE_LIMIT,
            total_count=total_count,
        )
        for page_index in range(remote._GITEA_CI_MAX_PAGES)
    ]

    status, client = await _ci_evidence_status(pages)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == remote._GITEA_CI_MAX_PAGES
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == list(
        range(1, remote._GITEA_CI_MAX_PAGES + 1)
    )
    assert remote._GITEA_CI_MAX_RUNS < total_count


@pytest.mark.asyncio
async def test_ci_evidence_fails_closed_on_run_bound_with_unscanned_history(monkeypatch):
    total_count = remote._GITEA_CI_MAX_RUNS + 431
    fetched_page_budget = remote._GITEA_CI_MAX_PAGES
    monkeypatch.setattr(remote, "_GITEA_CI_MAX_PAGES", 10_000)
    pages = [
        _ci_descending_page(
            total_count - page_index * remote._GITEA_CI_PAGE_LIMIT,
            remote._GITEA_CI_PAGE_LIMIT,
            total_count=total_count,
        )
        for page_index in range(fetched_page_budget)
    ]

    status, client = await _ci_evidence_status(pages)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == fetched_page_budget
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == list(
        range(1, fetched_page_budget + 1)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_runs",
    [
        [_ci_run(1), _ci_run(2)],
        [_ci_run(2), _ci_run(1), _ci_run(3)],
    ],
    ids=["ascending", "reshuffled"],
)
async def test_ci_evidence_rejects_non_descending_run_ids_within_page(first_runs):
    page = _ci_page(first_runs, total_count=len(first_runs))

    status, client = await _ci_evidence_status([page, page])

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("second_page_id", [101, 150])
async def test_ci_evidence_rejects_non_descending_run_ids_across_pages(second_page_id):
    first_page = _ci_descending_page(100, 50, total_count=51)
    second_page = _ci_descending_page(
        second_page_id,
        1,
        total_count=51,
        head_sha=SHA,
    )

    status, client = await _ci_evidence_status([first_page, second_page, first_page])

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
async def test_ci_evidence_uses_newest_exact_head_pull_request_run():
    newest_green_first = [_ci_run(11), _ci_run(10, conclusion="failure")]
    green_page = _ci_page(newest_green_first)
    status, _ = await _ci_evidence_status([green_page, green_page])
    assert status == "CI_GREEN"

    newest_failure_first = [_ci_run(11, conclusion="failure"), _ci_run(10)]
    failed_page = _ci_page(newest_failure_first)
    status, _ = await _ci_evidence_status([failed_page, failed_page])
    assert status == "CI_NOT_GREEN"


@pytest.mark.asyncio
async def test_ci_evidence_uses_newest_pull_request_run_over_older_push_run():
    runs = [
        _ci_run(100),
        _ci_run(99, event="push", conclusion="failure"),
        _ci_run(98),
        *[_ci_run(97 - index) for index in range(remote._GITEA_CI_PAGE_LIMIT - 3)],
    ]
    page = _ci_page(runs, total_count=remote._GITEA_CI_MAX_RUNS + 431)

    status, client = await _ci_evidence_status([page, page])

    assert status == "CI_GREEN"
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [True, "7", 7.5, None])
async def test_ci_evidence_rejects_bool_string_and_other_run_ids(bad_id):
    page = {"total_count": 1, "workflow_runs": [{"id": bad_id}]}
    status, client = await _ci_evidence_status([page])
    assert status == "CI_EVIDENCE_INCOMPLETE"
    client.list_action_runs.assert_awaited_once()


@pytest.mark.asyncio
async def test_ci_evidence_rejects_non_object_run():
    page = {"total_count": 1, "workflow_runs": [None]}
    status, _ = await _ci_evidence_status([page])
    assert status == "CI_EVIDENCE_INCOMPLETE"


@pytest.mark.asyncio
async def test_ci_evidence_rejects_malformed_run_lists_from_real_client(monkeypatch):
    for raw_page in (
        {"total_count": 0},
        {"total_count": 0, "workflow_runs": None},
        {"total_count": 0, "workflow_runs": {}},
        {"total_count": 0, "workflow_runs": ""},
        [],
    ):
        client = GiteaClient("token")

        async def list_workflows(owner: str, repo: str):
            return {"total_count": 1, "workflows": [{}]}

        get = AsyncMock(return_value=raw_page)
        monkeypatch.setattr(client, "list_workflows", list_workflows)
        monkeypatch.setattr(client, "_get", get)
        try:
            status = await remote._gitea_ci_evidence(client, "owner", "repo", SHA)
        finally:
            await client.aclose()
        assert status == "CI_EVIDENCE_INCOMPLETE"
        get.assert_awaited_once()


@pytest.mark.asyncio
async def test_ci_evidence_rejects_duplicate_ids_within_and_across_pages():
    duplicate_page = _ci_page([_ci_run(1), _ci_run(1)])
    status, _ = await _ci_evidence_status([duplicate_page])
    assert status == "CI_EVIDENCE_INCOMPLETE"

    first_page = _ci_descending_page(100, 50, total_count=51)
    second_page = _ci_descending_page(51, 1, total_count=51, head_sha=SHA)
    status, client = await _ci_evidence_status([first_page, second_page])
    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
async def test_ci_evidence_rejects_changed_total_count_across_pages():
    first_page = _ci_descending_page(100, 50, total_count=51)
    second_page = _ci_descending_page(50, 1, total_count=52, head_sha=SHA)

    status, client = await _ci_evidence_status([first_page, second_page])

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
async def test_ci_evidence_rejects_early_empty_or_short_page():
    empty_first = _ci_page([], total_count=1)
    status, _ = await _ci_evidence_status([empty_first])
    assert status == "CI_EVIDENCE_INCOMPLETE"

    first_page = _ci_descending_page(101, 50, total_count=101)
    short_second_page = _ci_descending_page(51, 49, total_count=101, head_sha=SHA)
    status, client = await _ci_evidence_status([first_page, short_second_page, first_page])
    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert client.list_action_runs.await_count == 2


@pytest.mark.asyncio
async def test_ci_evidence_accepts_exact_run_bound_without_requesting_page_21():
    pages = []
    for page_index in range(remote._GITEA_CI_MAX_PAGES):
        first_id = (remote._GITEA_CI_MAX_PAGES - page_index) * remote._GITEA_CI_PAGE_LIMIT
        pages.append(
            _ci_descending_page(
                first_id,
                remote._GITEA_CI_PAGE_LIMIT,
                total_count=remote._GITEA_CI_MAX_RUNS,
                head_sha=SHA if page_index == remote._GITEA_CI_MAX_PAGES - 1 else "c" * 40,
            )
        )

    status, client = await _ci_evidence_status([*pages, pages[0]])

    assert status == "CI_GREEN"
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == [
        *range(1, remote._GITEA_CI_MAX_PAGES + 1),
        1,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reread",
    [
        {"total_count": 3, "workflow_runs": [_ci_run(2), _ci_run(1)]},
        {"workflow_runs": [_ci_run(2), _ci_run(1)]},
        {"total_count": 2, "workflow_runs": [_ci_run(1), _ci_run(2)]},
        {"total_count": 2, "workflow_runs": [_ci_run(1), _ci_run(1)]},
        {"total_count": 2, "workflow_runs": [_ci_run(2), _ci_run(3)]},
    ],
)
async def test_ci_evidence_rejects_page_one_reread_drift(reread):
    initial_page = _ci_page([_ci_run(2), _ci_run(1)])
    status, _ = await _ci_evidence_status([initial_page, reread])
    assert status == "CI_EVIDENCE_INCOMPLETE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        {"run_attempt": 2},
        {"status": "in_progress", "conclusion": None},
        {"conclusion": "failure"},
        {"head_sha": "b" * 40},
        {"event": "push"},
        {"id": 12},
    ],
)
async def test_ci_evidence_denies_same_run_id_attempt_or_state_drift(changed):
    """A rerun keeps its Gitea run ID, so page-ID reconciliation alone is unsafe."""
    original = _ci_run(11)
    page = _ci_page([original])
    client = AsyncMock()
    client.list_workflows.return_value = {"total_count": 1, "workflows": [{}]}
    client.list_action_runs.side_effect = [page, page]
    client.get_action_run.return_value = {**original, **changed}

    status = await remote._gitea_ci_evidence(client, "owner", "repo", SHA)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    client.get_action_run.assert_awaited_once_with("owner", "repo", 11)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [None, 0, -1, True, "1", 1.5])
async def test_ci_evidence_rejects_missing_or_untyped_attempt_before_green(attempt):
    run = {**_ci_run(12), "run_attempt": attempt}
    page = _ci_page([run])
    client = AsyncMock()
    client.list_workflows.return_value = {"total_count": 1, "workflows": [{}]}
    client.list_action_runs.side_effect = [page, page]

    status = await remote._gitea_ci_evidence(client, "owner", "repo", SHA)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    client.get_action_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_ci_evidence_revalidates_exact_run_even_when_found_on_page_two():
    first_page = _ci_descending_page(100, 50, total_count=51)
    original = _ci_run(50)
    second_page = _ci_page([original], total_count=51)
    client = AsyncMock()
    client.list_workflows.return_value = {"total_count": 1, "workflows": [{}]}
    client.list_action_runs.side_effect = [first_page, second_page, first_page]
    client.get_action_run.return_value = {**original, "run_attempt": 2}

    status = await remote._gitea_ci_evidence(client, "owner", "repo", SHA)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert [call.kwargs["page"] for call in client.list_action_runs.await_args_list] == [
        1, 2, 1,
    ]
    client.get_action_run.assert_awaited_once_with("owner", "repo", 50)


@pytest.mark.asyncio
async def test_ci_evidence_refuses_unavailable_exact_run_revalidation():
    run = _ci_run(5)
    page = _ci_page([run])
    client = AsyncMock()
    client.list_workflows.return_value = {"total_count": 1, "workflows": [{}]}
    client.list_action_runs.side_effect = [page, page]
    client.get_action_run.side_effect = RuntimeError("private upstream failure")

    status = await remote._gitea_ci_evidence(client, "owner", "repo", SHA)

    assert status == "CI_EVIDENCE_INCOMPLETE"
    assert "private upstream failure" not in status


@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        ("CI_POLICY_NO_REQUIRED_CHECKS", False),
        ("CI_POLICY_UNKNOWN", True),
        ("CI_POLICY_CHANGED", True),
        ("CI_NOT_CONFIGURED", False),
        ("NO_REQUIRED_RUN_FOUND", False),
        ("CI_TRIGGER_INCOMPATIBLE", False),
        ("CI_EVIDENCE_INCOMPLETE", True),
        ("CI_NOT_GREEN", True),
    ],
)
def test_ci_evidence_tool_error_maps_status_and_retryability(status, retryable):
    result = remote._ci_evidence_tool_error(status)
    assert result["error"]["code"] == status
    assert result["error"]["retryable"] is retryable
    assert result["meta"]["source"] == "gitea"
    assert "token" not in repr(result).lower()


@pytest.mark.asyncio
async def test_merge_gate_never_posts_when_green_attempt_is_rerun(monkeypatch):
    """A same-ID newer attempt must block the actual mutation boundary."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    actual_get_run = client.get_action_run

    async def rerun_between_list_and_exact_read(owner, repo, run_id):
        original = await actual_get_run(owner, repo, run_id)
        return {**original, "run_attempt": 2}

    client.get_action_run = rerun_between_list_and_exact_read
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []
    assert "merge" not in client.operations


@pytest.mark.asyncio
async def test_adapter_merges_only_expected_green_head_and_confirms_result(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert client.merge_calls == [
        {
            "owner": "owner",
            "repo": "repo",
            "pull_number": 25,
            "expected_head_sha": SHA,
            "method": "merge",
        }
    ]
    assert result["result"] == {
        "number": 25,
        "merged": True,
        "outcome": "completed",
        "head_sha": SHA,
        "base": "master",
        "base_sha": BASE_SHA,
        "method": "merge",
        "branch_tracking": {
            "base_ref": "master",
            "base_sha": BASE_SHA,
            "head_ref": "feat/x",
            "head_sha": SHA,
            "compare_by": "sha",
            "branch_contains_base": True,
            "branch_is_current": True,
            "ahead_by": 1,
            "behind_by": 0,
            "warning": None,
            "operator_choices": [],
        },
        "outdated_base_accepted": False,
        "merge_commit_sha": "b" * 40,
        "html_url": "https://git.example/pr/25",
        "reconciliation_attempts": 1,
    }
    assert client.compare_calls == [
        (BASE_SHA, SHA),
        (SHA, BASE_SHA),
        (BASE_SHA, SHA),
        (SHA, BASE_SHA),
    ]
    assert client.pr_reads == 3
    assert client.workflow_reads == 2
    assert client.action_run_pages == [1, 1, 1, 1, 1, 1]
    assert client.operations[-2:] == ["list_action_runs:1", "merge"]
    assert "token" not in repr(result)


@pytest.mark.asyncio
async def test_adapter_allows_repository_default_branch_even_when_nonstandard(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    base_ref = "fix/deep-review-upgrade-backfill-20260911"
    client = FakeMergeClient(
        "token",
        default_branch=base_ref,
        base_ref=base_ref,
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner",
        "repo",
        25,
        SHA,
        expected_base_sha=BASE_SHA,
    )

    assert result["ok"] is True
    assert result["result"]["base"] == base_ref
    assert result["result"]["branch_tracking"]["base_ref"] == base_ref
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_rejects_non_default_nonstandard_base_branch(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        default_branch="release/stable",
        base_ref="feature/not-default",
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner",
        "repo",
        25,
        SHA,
        expected_base_sha=BASE_SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "POLICY_DENIED"
    assert client.merge_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_payload", "code", "retryable"),
    [
        ({"total_count": 0, "workflows": [{}]}, "CI_EVIDENCE_INCOMPLETE", True),
        (None, "CI_EVIDENCE_INCOMPLETE", True),
        ({}, "CI_EVIDENCE_INCOMPLETE", True),
    ],
)
async def test_adapter_fails_closed_on_unprovable_workflow_inventory(
    monkeypatch,
    workflow_payload,
    code,
    retryable,
):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload=workflow_payload)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert result["error"]["retryable"] is retryable
    assert client.action_run_pages == []
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_merge_ci_incomplete_observes_concurrent_merge_without_mutating(monkeypatch):
    """An external merge during our first CI read is not our own success."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload=None)
    original = client.list_workflows

    async def concurrent_merge(*args):
        client.merged = True
        return await original(*args)

    client.list_workflows = concurrent_merge
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "PR_NOT_OPEN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"] == {
        "expected_head_sha": SHA,
        "expected_base_ref": "master",
        "expected_base_sha": BASE_SHA,
        "observed_base_sha": BASE_SHA,
        "observed_merge_commit_sha": "b" * 40,
        "concurrent_merge_observed": True,
        "mutation_started": False,
    }
    assert client.merge_calls == []
    # Initial preflight plus two matching independent merged-state reads.
    assert client.pr_reads == 3
    assert client.action_run_pages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("observed_base_sha", ["b" * 40, "d" * 40])
async def test_ci_incomplete_concurrent_merge_requires_reviewed_or_merge_base(
    monkeypatch, observed_base_sha
):
    """CI failure is not proof of an external merge on an unreviewed base."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token", workflow_payload=None, latest_base_sha=observed_base_sha
    )
    original_workflows = client.list_workflows

    async def concurrent(*args):
        client.merged = True
        return await original_workflows(*args)

    client.list_workflows = concurrent
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    if observed_base_sha == "b" * 40:
        assert result["error"]["code"] == "PR_NOT_OPEN"
        assert result["error"]["details"]["expected_base_sha"] == BASE_SHA
        assert result["error"]["details"]["observed_base_sha"] == observed_base_sha
        assert result["error"]["details"]["mutation_started"] is False
    else:
        assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_merge_ci_incomplete_second_read_observes_external_merge(monkeypatch):
    """A concurrent merge between two CI attestations remains read-only."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    original = client.list_workflows

    async def second_workflow_becomes_unprovable(*args):
        response = await original(*args)
        if client.workflow_reads == 2:
            client.merged = True
            return {}
        return response

    client.list_workflows = second_workflow_becomes_unprovable
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "PR_NOT_OPEN"
    assert result["error"]["details"]["mutation_started"] is False
    assert result["error"]["details"]["observed_merge_commit_sha"] == "b" * 40
    assert client.merge_calls == []
    # Initial + second-gate preflight, then two consistent post-state GETs.
    assert client.pr_reads == 4


@pytest.mark.asyncio
async def test_ci_incomplete_rejects_transient_concurrent_merge_response(monkeypatch):
    """One stale merged=true GET must not prove a concurrent actor's mutation."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload=None)
    original_workflows = client.list_workflows
    original_read = client.get_pull_request

    async def concurrent(*args):
        client.merged = True
        return await original_workflows(*args)

    async def changing_receipt(*args):
        result = await original_read(*args)
        if client.pr_reads == 3:
            result["state"] = "open"
            result["merged"] = False
            result["merge_commit_sha"] = None
        return result

    client.list_workflows = concurrent
    client.get_pull_request = changing_receipt
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert len(client.merge_calls) == 0
    assert client.pr_reads == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("untrusted_poststate", ["invalid_merge_sha", "changed_head", "read_failure"])
async def test_merge_ci_incomplete_never_accepts_unproven_external_merge(
    monkeypatch, untrusted_poststate
):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload=None)
    original_workflows = client.list_workflows
    original_pr_read = client.get_pull_request

    async def concurrent_merge(*args):
        client.merged = True
        return await original_workflows(*args)

    async def untrusted_read(*args):
        if client.pr_reads >= 1 and untrusted_poststate == "read_failure":
            raise httpx.ReadTimeout("private-stderr-content")
        result = await original_pr_read(*args)
        if client.pr_reads >= 2 and untrusted_poststate == "invalid_merge_sha":
            result["merge_commit_sha"] = "invalid"
        if client.pr_reads >= 2 and untrusted_poststate == "changed_head":
            result["head"]["sha"] = "c" * 40
        return result

    client.list_workflows = concurrent_merge
    client.get_pull_request = untrusted_read
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []
    assert "private-stderr-content" not in repr(result)


@pytest.mark.asyncio
async def test_adapter_merges_bootstrap_pull_request_with_no_configured_workflows(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload={"total_count": 0, "workflows": []})
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["merged"] is True
    assert result["result"]["head_sha"] == SHA
    assert client.workflow_reads == 2
    assert client.action_run_pages == [1, 1, 1, 1]
    assert len(client.merge_calls) == 1
    assert client.merge_calls[0]["expected_head_sha"] == SHA


@pytest.mark.asyncio
async def test_adapter_allows_green_exact_head_when_branch_requires_no_status_checks(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        branch_policy_payload={
            "enable_status_check": False,
            "status_check_contexts": None,
        },
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["merged"] is True
    assert client.branch_reads == 2
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_reports_no_required_checks_policy_without_exact_head_ci(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        ci_head_sha="c" * 40,
        branch_policy_payload={
            "enable_status_check": False,
            "status_check_contexts": [],
        },
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_POLICY_NO_REQUIRED_CHECKS"
    assert result["error"]["retryable"] is False
    assert client.branch_reads == 1
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_fails_closed_on_unknown_branch_ci_policy(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        branch_policy_payload={"protected": False},
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_POLICY_UNKNOWN"
    assert result["error"]["retryable"] is True
    assert client.workflow_reads == 0
    assert client.action_run_pages == []
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_blocks_branch_ci_policy_drift_after_green_evidence(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        branch_policy_payload={
            "enable_status_check": True,
            "status_check_contexts": ["CI / Change scope (pull_request)"],
        },
        second_branch_policy_payload={
            "enable_status_check": False,
            "status_check_contexts": [],
        },
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_POLICY_CHANGED"
    assert result["error"]["details"] == {
        "initial_policy": "CI_REQUIRED",
        "initial_contexts": ["CI / Change scope (pull_request)"],
        "observed_policy": "CI_POLICY_NO_REQUIRED_CHECKS",
        "observed_contexts": [],
        "base_ref": "master",
        "mutation_occurred": False,
    }
    assert client.branch_reads == 2
    assert client.workflow_reads == 1
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_blocks_required_context_drift_after_green_evidence(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        branch_policy_payload={
            "enable_status_check": True,
            "status_check_contexts": [
                "CI / Change scope (pull_request)",
                "CI / Checks 3.11 (pull_request)",
            ],
        },
        second_branch_policy_payload={
            "enable_status_check": True,
            "status_check_contexts": [
                "CI / Change scope (pull_request)",
                "CI / E2E (Selenium) (pull_request)",
            ],
        },
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_POLICY_CHANGED"
    assert result["error"]["details"] == {
        "initial_policy": "CI_REQUIRED",
        "initial_contexts": [
            "CI / Change scope (pull_request)",
            "CI / Checks 3.11 (pull_request)",
        ],
        "observed_policy": "CI_REQUIRED",
        "observed_contexts": [
            "CI / Change scope (pull_request)",
            "CI / E2E (Selenium) (pull_request)",
        ],
        "base_ref": "master",
        "mutation_occurred": False,
    }
    assert client.branch_reads == 2
    assert client.workflow_reads == 1
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_blocks_bootstrap_pull_request_without_exact_head_run(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        workflow_payload={"total_count": 0, "workflows": []},
        ci_head_sha="c" * 40,
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "NO_REQUIRED_RUN_FOUND"
    assert client.merge_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "run_page",
    [
        pytest.param({"total_count": 0, "workflow_runs": []}, id="no-actions-runs"),
        pytest.param(
            {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "id": 11,
                        "event": "pull_request",
                        "head_sha": "c" * 40,
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
            id="green-run-on-other-head",
        ),
    ],
)
async def test_adapter_bootstrap_merge_fails_closed_without_exact_head_pull_request_run(
    monkeypatch,
    run_page,
):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload={"total_count": 0, "workflows": []})
    list_action_runs = client.list_action_runs

    async def runs_for_page(owner: str, repo: str, status: str | None, limit: int, page: int):
        await list_action_runs(owner, repo, status, limit, page)
        return run_page

    client.list_action_runs = runs_for_page  # type: ignore[method-assign]
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "NO_REQUIRED_RUN_FOUND"
    assert result["error"]["retryable"] is False
    assert client.merge_calls == []
    assert client.merged is False
    assert "merge" not in client.operations
    assert client.pr_reads == 1
    assert client.workflow_reads == 1
    assert client.action_run_pages == [1, 1]
    assert client.operations[-1] == "list_action_runs:1"
    assert "token" not in repr(result).lower()


@pytest.mark.asyncio
async def test_adapter_blocks_bootstrap_pull_request_with_non_green_run(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        workflow_payload={"total_count": 0, "workflows": []},
        ci_conclusion="failure",
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_NOT_GREEN"
    assert result["error"]["retryable"] is True
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_blocks_bootstrap_pull_request_with_push_triggered_run(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        workflow_payload={"total_count": 0, "workflows": []},
        ci_event="push",
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_TRIGGER_INCOMPATIBLE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_passes_squash_through_existing_merge_guards(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner",
        "repo",
        25,
        SHA,
        expected_base_sha=BASE_SHA,
        method="squash",
    )

    assert result["ok"] is True
    assert result["result"]["method"] == "squash"
    assert client.merge_calls == [
        {
            "owner": "owner",
            "repo": "repo",
            "pull_number": 25,
            "expected_head_sha": SHA,
            "method": "squash",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"pull_number": True}, "pull_number"),
        ({"pull_number": 0}, "pull_number"),
        ({"pull_number": "25"}, "pull_number"),
        ({"expected_head_sha": None}, "expected_head_sha"),
        ({"expected_head_sha": "not-a-sha"}, "expected_head_sha"),
        ({"expected_base_sha": False}, "expected_base_sha"),
        ({"expected_base_sha": "not-a-sha"}, "expected_base_sha"),
        ({"method": []}, "method"),
        ({"method": "rebase"}, "method"),
        ({"allow_outdated_base": 1}, "allow_outdated_base"),
    ],
)
async def test_merge_input_validation_precedes_auth_and_remote_reads(
    monkeypatch, overrides, field
):
    """Malformed inputs fail locally, even while Gitea credentials are absent."""
    monkeypatch.delenv("GITEA_TOKEN", raising=False)

    def fail_if_remote_called():
        raise AssertionError("Remote client must not be created for malformed input")

    monkeypatch.setattr(remote, "_server_gitea_client", fail_if_remote_called)
    options = {
        "owner": "owner",
        "repo": "repo",
        "pull_number": 25,
        "expected_head_sha": SHA,
        "expected_base_sha": BASE_SHA,
        "method": "merge",
        "allow_outdated_base": False,
    }
    options.update(overrides)

    result = await remote.gitea_merge_pull_request(**options)

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["field"] == field
    if field == "method":
        assert result["error"]["details"]["allowed_values"] == ["merge", "squash"]


@pytest.mark.asyncio
async def test_merge_valid_input_still_requires_gitea_token_before_remote_reads(monkeypatch):
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "DEPENDENCY_MISSING"


@pytest.mark.asyncio
async def test_adapter_rejects_unsupported_merge_method_before_remote_reads(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA, method="rebase")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert client.pr_reads == 0
    assert client.compare_calls == []
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_rejects_changed_head_before_merge(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", head_sha="c" * 40)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_rejects_outdated_branch_before_using_ci(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", behind_by=2)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "PR_BRANCH_OUTDATED"
    tracking = result["error"]["details"]["branch_tracking"]
    assert tracking["branch_is_current"] is False
    assert tracking["behind_by"] == 2
    assert tracking["warning"] == "PR_BRANCH_OUTDATED"
    assert tracking["operator_choices"][0]["action"] == "update_branch_to_base_and_rerun_ci"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_allows_outdated_branch_only_with_explicit_override(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", behind_by=1)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner",
        "repo",
        25,
        SHA,
        allow_outdated_base=True,
    )

    assert result["ok"] is True
    assert result["result"]["outdated_base_accepted"] is True
    assert result["result"]["branch_tracking"]["branch_is_current"] is False
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_rejects_non_green_ci_before_merge(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", ci_conclusion="failure")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_NOT_GREEN"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_second_ci_proof_blocks_new_pending_run_before_post(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        second_ci_run={
            "id": 766,
            "event": "pull_request",
            "head_sha": SHA,
            "status": "in_progress",
            "conclusion": None,
        },
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_NOT_GREEN"
    assert result["error"]["retryable"] is True
    assert client.workflow_reads == 2
    assert client.action_run_pages == [1, 1, 1, 1, 1]
    assert client.operations[-1] == "list_action_runs:1"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_uses_newest_matching_ci_run(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")

    async def list_runs(owner: str, repo: str, status: str | None, limit: int, page: int):
        assert status is None
        assert limit == 50
        assert page == 1
        return {
            "total_count": 2,
            "workflow_runs": [
                {
                    "id": 11,
                    "event": "pull_request",
                    "head_sha": SHA,
                    "status": "completed",
                    "conclusion": "failure",
                },
                {
                    "id": 10,
                    "event": "pull_request",
                    "head_sha": SHA,
                    "status": "completed",
                    "conclusion": "success",
                },
            ]
        }

    client.list_action_runs = list_runs  # type: ignore[method-assign]
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_NOT_GREEN"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_rejects_expected_base_sha_mismatch(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner",
        "repo",
        25,
        SHA,
        expected_base_sha=NEW_BASE_SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "BASE_MISMATCH"
    assert result["error"]["details"] == {
        "expected_base_sha": NEW_BASE_SHA,
        "observed_base_sha": BASE_SHA,
    }
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_adapter_rejects_base_advancing_after_green_ci(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", latest_base_sha=NEW_BASE_SHA)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "BASE_MISMATCH"
    assert result["error"]["details"] == {
        "expected_base_sha": BASE_SHA,
        "observed_base_sha": NEW_BASE_SHA,
    }
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_ci_incomplete_does_not_attest_merge_into_changed_base_ref(monkeypatch):
    """A merged PR retargeted during CI evidence is not the reviewed target."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", workflow_payload=None)
    original_workflows = client.list_workflows

    async def concurrent_retarget_and_merge(*args):
        client.merged = True
        client.base_ref = "release/other"
        return await original_workflows(*args)

    client.list_workflows = concurrent_retarget_and_merge
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "CI_EVIDENCE_INCOMPLETE"
    assert client.merge_calls == []


@pytest.mark.asyncio
async def test_ambiguous_merge_retargeted_after_post_is_unproven(monkeypatch):
    """Matching head/merge SHA never attests a different target branch."""
    monkeypatch.setenv("GITEA_TOKEN", "token")

    class RetargetOnMerge(FakeMergeClient):
        async def merge_pull_request(self, owner, repo, pull_number, **kwargs):
            await super().merge_pull_request(owner, repo, pull_number, **kwargs)
            self.base_ref = "release/other"

    client = RetargetOnMerge(
        "token",
        merge_exception=None,
        apply_merge=True,
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    details = result["error"]["details"]
    assert details["mutation_started"] is True
    assert details["observed"]["base_ref_matches_expected"] is False
    assert details["observed"]["base_sha"] == BASE_SHA
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_post_merge_base_sha_advancement_is_not_target_retarget(monkeypatch):
    """Gitea may legitimately move base.sha to the merge commit."""
    monkeypatch.setenv("GITEA_TOKEN", "token")

    class AdvanceBaseOnMerge(FakeMergeClient):
        async def merge_pull_request(self, owner, repo, pull_number, **kwargs):
            await super().merge_pull_request(owner, repo, pull_number, **kwargs)
            self.base_sha = NEW_BASE_SHA

    client = AdvanceBaseOnMerge("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is True
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_reconciles_transport_lost_after_server_applied_merge(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    timeout = httpx.ReadTimeout(
        "merge response lost",
        request=httpx.Request("POST", "https://git.example/api/merge"),
    )
    client = FakeMergeClient("token", merge_exception=timeout, apply_merge=True)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert result["result"]["reconciliation_attempts"] == 1
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_reconciles_http_500_after_server_applied_merge(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    request = httpx.Request("POST", "https://git.example/api/merge")
    response = httpx.Response(500, request=request)
    server_error = httpx.HTTPStatusError(
        "server response lost after write",
        request=request,
        response=response,
    )
    client = FakeMergeClient("token", merge_exception=server_error, apply_merge=True)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_reconciles_malformed_2xx_body_after_server_applied_merge(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient(
        "token",
        merge_exception=GiteaMutationOutcomeUnknown("undecodable success response"),
        apply_merge=True,
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert len(client.merge_calls) == 1


class _LaggingMergeClient(FakeMergeClient):
    """Gitea advances master before its pull-request merged flag becomes visible."""

    def __init__(self, settle_after: int | None):
        super().__init__("token", apply_merge=False)
        self.settle_after = settle_after
        self.post_reads = 0

    async def merge_pull_request(self, owner, repo, pull_number, **kwargs):
        self.merge_calls.append(
            {"owner": owner, "repo": repo, "pull_number": pull_number, **kwargs}
        )
        self.latest_base_sha = NEW_BASE_SHA
        raise httpx.ReadTimeout(
            "merge response lost",
            request=httpx.Request("POST", "https://git.example/api/merge"),
        )

    async def get_pull_request(self, owner, repo, pull_number):
        if self.merge_calls:
            self.post_reads += 1
            if self.settle_after is not None and self.post_reads >= self.settle_after:
                self.merged = True
        return await super().get_pull_request(owner, repo, pull_number)


@pytest.mark.asyncio
async def test_real_merge_race_base_advances_before_pr_closed_reconciles_read_only(monkeypatch):
    """Reproduces #933: first three GETs still say open, fifth proves merged."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_ADVANCED_BASE_DELAY_SECONDS", 0, raising=False)
    client = _LaggingMergeClient(settle_after=5)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is True, result
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert result["result"]["reconciliation_attempts"] == 5
    assert client.post_reads == 5
    assert len(client.merge_calls) == 1


class _LateAdvancingBaseMergeClient(_LaggingMergeClient):
    """The merge POST times out; Gitea serves an old open PR for four reads."""

    async def merge_pull_request(self, owner, repo, pull_number, **kwargs):
        try:
            await super().merge_pull_request(owner, repo, pull_number, **kwargs)
        finally:
            # Preserve the old base for the initial stale read-after-write window.
            self.latest_base_sha = BASE_SHA

    async def get_pull_request(self, owner, repo, pull_number):
        if self.merge_calls and self.post_reads >= 4:
            self.latest_base_sha = NEW_BASE_SHA
        return await super().get_pull_request(owner, repo, pull_number)


@pytest.mark.asyncio
async def test_timeout_reconciliation_handles_late_base_and_pr_settlement(monkeypatch):
    """#890/#995: fourth read is still old; sixth proves exact committed merge."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_ADVANCED_BASE_DELAY_SECONDS", 0)
    client = _LateAdvancingBaseMergeClient(settle_after=6)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is True, result
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert result["result"]["reconciliation_attempts"] == 6
    assert client.post_reads == 6
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_timeout_stale_open_pr_identity_drift_ends_extra_reads(monkeypatch):
    """Never extend read-only grace for a concurrently changed HEAD."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_ADVANCED_BASE_DELAY_SECONDS", 0)
    client = _LateAdvancingBaseMergeClient(settle_after=None)
    original = client.get_pull_request

    async def changed_head_after_one_stale_read(owner, repo, pull_number):
        if client.merge_calls and client.post_reads >= 1:
            client.latest_head_sha = "c" * 40
        return await original(owner, repo, pull_number)

    client.get_pull_request = changed_head_after_one_stale_read
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["reconciliation_attempts"] == 2
    assert result["error"]["details"]["observed"]["head_sha"] == "c" * 40
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_advanced_base_without_authoritative_merge_stays_unknown(monkeypatch):
    """Advancing base alone cannot prove the result or authorize POST replay."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_ADVANCED_BASE_DELAY_SECONDS", 0, raising=False)
    client = _LaggingMergeClient(settle_after=None)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    details = result["error"]["details"]
    assert details["mutation_started"] is True
    assert details["observed"]["base_sha"] == NEW_BASE_SHA
    assert details["observed"]["merged"] is False
    assert details["reconciliation_attempts"] == 9
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_base_retarget_mid_grace_stops_without_mutation_replay(monkeypatch):
    """A different target during settle terminates only the read-only wait."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_ADVANCED_BASE_DELAY_SECONDS", 0)
    client = _LaggingMergeClient(settle_after=None)
    original = client.get_pull_request

    async def retarget_during_grace(owner, repo, pull_number):
        result = await original(owner, repo, pull_number)
        if client.post_reads >= 2:
            result["base"]["ref"] = "release/other"
        return result

    client.get_pull_request = retarget_during_grace
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    details = result["error"]["details"]
    assert details["reconciliation_attempts"] == 2
    assert details["observed"]["base_ref_matches_expected"] is False
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_advanced_base_with_changed_head_does_not_extend_reconciliation(monkeypatch):
    """An unrelated concurrent push is not reason to extend the merge grace."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    client = _LaggingMergeClient(settle_after=None)
    original = client.get_pull_request

    async def changed_head(owner, repo, pull_number):
        if client.merge_calls:
            client.latest_head_sha = "c" * 40
        return await original(owner, repo, pull_number)

    client.get_pull_request = changed_head
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["details"]["reconciliation_attempts"] == 3
    assert result["error"]["details"]["observed"]["head_sha"] == "c" * 40
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_unresolved_lost_merge_response_forbids_blind_retry(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    timeout = httpx.ReadTimeout(
        "merge response lost",
        request=httpx.Request("POST", "https://git.example/api/merge"),
    )
    client = FakeMergeClient("token", merge_exception=timeout, apply_merge=False)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert "Do not retry" in result["error"]["hint"]
    details = result["error"]["details"]
    assert details["mutation_started"] is True
    assert details["mutation_error_class"] == "ReadTimeout"
    assert details["reconciliation_attempts"] == 9
    assert details["observed"]["merged"] is False
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_cancellation_after_merge_boundary_reconciles_without_replay(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    started = asyncio.Event()

    class CancelAfterApplyClient(FakeMergeClient):
        async def merge_pull_request(self, owner: str, repo: str, pull_number: int, **kwargs):
            self.merge_calls.append(
                {"owner": owner, "repo": repo, "pull_number": pull_number, **kwargs}
            )
            self.merged = True
            started.set()
            await asyncio.sleep(3600)

    client = CancelAfterApplyClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    task = asyncio.create_task(remote.gitea_merge_pull_request("owner", "repo", 25, SHA))
    await started.wait()
    task.cancel()
    result = await task

    assert result["ok"] is True
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert len(client.merge_calls) == 1
    assert task.cancelled() is False
    assert task.cancelling() == 0


@pytest.mark.asyncio
async def test_successful_post_without_merge_does_not_expand_timeout_grace(monkeypatch):
    """The extra bounded window is only for an ambiguous POST outcome."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_MERGE_RECONCILE_DELAY_SECONDS", 0)
    client = FakeMergeClient("token", apply_merge=False)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request(
        "owner", "repo", 25, SHA, expected_base_sha=BASE_SHA
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["details"]["reconciliation_attempts"] == 3
    assert result["error"]["retryable"] is False
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_success_response_without_provable_postcondition_is_unknown(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", apply_merge=True, post_merge_read_failures=3)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["reconciliation_attempts"] == 3
    assert result["error"]["details"]["last_read_error_class"] == "ReadTimeout"
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_adapter_postcondition_read_retries_without_replaying_mutation(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token", apply_merge=True, post_merge_read_failures=2)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)

    assert result["ok"] is True
    assert result["result"]["outcome"] == "completed"
    assert result["result"]["reconciliation_attempts"] == 3
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_reconciliation_requires_merge_commit_sha_even_when_merged_true():
    client = AsyncMock()
    client.get_pull_request.return_value = {
        "state": "closed",
        "merged": True,
        "merge_commit_sha": None,
        "head": {"sha": SHA, "ref": "feat/x"},
        "base": {"sha": BASE_SHA, "ref": "master"},
    }

    merged_pr, details = await remote._reconcile_merge_postcondition(
        client,
        "owner",
        "repo",
        25,
        expected_head_sha=SHA,
        expected_base_ref="master",
    )

    assert merged_pr is None
    assert details["reconciliation_attempts"] == 3
    assert details["observed"]["merged"] is True
    assert details["observed"]["merge_commit_sha"] is None
    assert client.get_pull_request.await_count == 3


@pytest.mark.asyncio
async def test_reconciliation_rejects_merged_state_for_different_head():
    other_head = "c" * 40
    client = AsyncMock()
    client.get_pull_request.return_value = {
        "state": "closed",
        "merged": True,
        "merge_commit_sha": "b" * 40,
        "head": {"sha": other_head, "ref": "feat/x"},
        "base": {"sha": BASE_SHA, "ref": "master"},
    }

    merged_pr, details = await remote._reconcile_merge_postcondition(
        client,
        "owner",
        "repo",
        25,
        expected_head_sha=SHA,
        expected_base_ref="master",
    )

    assert merged_pr is None
    assert details["reconciliation_attempts"] == 3
    assert details["observed"]["head_sha"] == other_head
    assert details["observed"]["merge_commit_sha"] == "b" * 40
    assert client.get_pull_request.await_count == 3


@pytest.mark.asyncio
async def test_get_pull_request_exposes_merge_provenance_first_class(monkeypatch):
    monkeypatch.setenv("GITEA_TOKEN", "token")
    client = FakeMergeClient("token")
    client.merged = True
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_get_pull_request("owner", "repo", 25)

    assert result["ok"] is True
    assert result["result"]["merged"] is True
    assert result["result"]["merge_commit_sha"] == "b" * 40
    assert result["result"]["mergeable"] is True


@pytest.mark.asyncio
async def test_adapter_requires_gitea_token(monkeypatch):
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "DEPENDENCY_MISSING"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {
            "state": "closed",
            "merged": True,
            "number": 25,
            "head": [],
            "merge_commit_sha": "b" * 40,
        },
        {
            "state": "closed",
            "merged": True,
            "number": 25,
            "head": {"sha": SHA},
            "merge_commit_sha": {"unexpected": "structure"},
        },
        {
            "state": "closed",
            "merged": True,
            "number": 26,
            "head": {"sha": SHA},
            "merge_commit_sha": "b" * 40,
        },
        {
            "state": "open",
            "merged": True,
            "number": 25,
            "head": {"sha": SHA},
            "merge_commit_sha": "b" * 40,
        },
    ],
)
async def test_postmerge_partial_or_wrong_pr_receipt_never_confirms_mutation(
    monkeypatch, response
):
    """POST may have succeeded; malformed/wrong-identity GET must fail closed."""
    monkeypatch.setenv("GITEA_TOKEN", "token")

    class PartialReadClient(FakeMergeClient):
        async def get_pull_request(self, owner, repo, pull_number):
            if self.merge_calls:
                self.pr_reads += 1
                return response
            return await super().get_pull_request(owner, repo, pull_number)

    client = PartialReadClient("token", apply_merge=True)
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)

    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert not result["ok"], result
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_started"] is True
    assert result["error"]["details"]["reconciliation_attempts"] == 3
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_postmerge_partial_results_recover_to_exact_authoritative_readback(monkeypatch):
    """Two partial GET responses then a real exact PR receipt: no second POST."""
    monkeypatch.setenv("GITEA_TOKEN", "token")

    class RecoveringReadClient(FakeMergeClient):
        def __init__(self, token):
            super().__init__(token)
            self.partial_reads = 0

        async def get_pull_request(self, owner, repo, pull_number):
            if self.merge_calls and self.partial_reads < 2:
                self.partial_reads += 1
                self.pr_reads += 1
                return {"number": 25, "state": "closed", "merged": True, "head": []}
            return await super().get_pull_request(owner, repo, pull_number)

    client = RecoveringReadClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert result["ok"], result
    assert result["result"]["outcome"] == "completed"
    assert result["result"]["reconciliation_attempts"] == 3
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
async def test_postmerge_untrusted_status_does_not_leak_sentinel(monkeypatch):
    """Even anomalous provider state must not echo sensitive raw fields."""
    monkeypatch.setenv("GITEA_TOKEN", "token")
    secret = "Bearer-private-sentinel-should-not-echo"

    class UntrustedReceiptClient(FakeMergeClient):
        async def get_pull_request(self, owner, repo, pull_number):
            if self.merge_calls:
                self.pr_reads += 1
                return {
                    "number": 25,
                    "state": secret,
                    "merged": True,
                    "head": {"sha": SHA},
                    "merge_commit_sha": "b" * 40,
                }
            return await super().get_pull_request(owner, repo, pull_number)

    client = UntrustedReceiptClient("token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda token: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA)
    assert not result["ok"]
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert secret not in str(result)
    assert len(client.merge_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("at_read", [1, 2])
@pytest.mark.parametrize("merged", [None, 0, "false", "true", True, "missing"])
async def test_adapter_refuses_unproven_unmerged_state_before_post(monkeypatch, at_read, merged):
    client = FakeMergeClient("token")
    original = client.get_pull_request

    async def altered(*args):
        row = await original(*args)
        if client.pr_reads == at_read:
            if merged == "missing":
                row.pop("merged")
            else:
                row["merged"] = merged
        return row

    client.get_pull_request = altered
    monkeypatch.setenv("GITEA_TOKEN", "token")
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: lambda _: client)
    result = await remote.gitea_merge_pull_request("owner", "repo", 25, SHA, expected_base_sha=BASE_SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "PR_NOT_OPEN"
    assert client.pr_reads == at_read
    assert client.merge_calls == []
