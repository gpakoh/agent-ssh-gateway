from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from examples.mcp_server import managed_git
from examples.mcp_server.mcp_infra.adapters import remote
from examples.mcp_server.task_candidate import (
    VERIFIER_RECEIPT_SCHEMA_VERSION,
    _canonical_verifier_receipt_sha256,
)

SHA = "4e846348f293539593a194236b42414336d22576"
VERIFIER_IMAGE = "ghcr.io/example/verifier:1"


@pytest.fixture(autouse=True)
def _verified_push_test_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Existing managed-push tests use a fake Gitea client and no production
    # audit volume. Keep that environment isolated unless a test overrides it.
    class TestAudit:
        def append_required(self, _event: Any) -> None:
            pass

        def append(self, _event: Any) -> None:
            pass

    monkeypatch.setattr(remote, "_get_gitea_audit_logger", TestAudit)


def _trusted_receipt(candidate_head: str) -> dict[str, object]:
    """Build a minimal receipt that verifier_receipt_is_trusted accepts."""
    evidence = {
        "expected_sha": candidate_head,
        "verifier_image": VERIFIER_IMAGE,
        "check_count": 0,
        "checks": [],
    }
    return {
        "candidate_head_sha": candidate_head,
        "verifier_receipt_schema_version": VERIFIER_RECEIPT_SCHEMA_VERSION,
        "verifier_receipt_sha256": _canonical_verifier_receipt_sha256(evidence),
        "verifier_receipt": evidence,
    }


def test_configured_git_base_requires_credential_free_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITEA_GIT_BASE", "http://gitea:3000")
    with pytest.raises(managed_git.ManagedGitError, match="requires an HTTPS"):
        managed_git.configured_gitea_git_base()

    monkeypatch.setenv("GITEA_GIT_BASE", "https://user:secret@git.example.test")
    with pytest.raises(managed_git.ManagedGitError, match="credential-free"):
        managed_git.configured_gitea_git_base()

    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test/prefix")
    with pytest.raises(managed_git.ManagedGitError, match="path prefix"):
        managed_git.configured_gitea_git_base()


def test_configured_git_base_can_use_forwarded_https_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITEA_GIT_BASE", raising=False)
    monkeypatch.setenv("GITEA_FORWARDED_HOST", "git.example.test")
    monkeypatch.setenv("GITEA_FORWARDED_PROTO", "https")
    assert managed_git.configured_gitea_git_base() == "https://git.example.test"


def test_minimal_git_env_ignores_inherited_global_url_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    attacker_home = tmp_path / "attacker-home"
    attacker_home.mkdir()
    attacker_config = attacker_home / ".gitconfig"
    attacker_config.write_text(
        "[url \"https://evil.example.test/\"]\n"
        "\tinsteadOf = https://git.example.test/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(attacker_home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(attacker_config))

    env = managed_git._minimal_git_env("gpakoh", "secret")

    assert env["HOME"] == "/nonexistent"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    inspected = subprocess.run(
        ["git", "config", "--global", "--get-regexp", r"^url\."],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    assert inspected.returncode == 1
    assert inspected.stdout == ""
    assert "evil.example.test" not in inspected.stderr


def test_push_exact_sha_keeps_token_out_of_argv_and_persistent_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "top-secret-token"
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    source_clone: dict[str, Any] = {}

    def fake_clone_registered_commit(**kwargs: Any) -> None:
        source_clone.update(kwargs)

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env") or {}
        cwd = kwargs.get("cwd")
        calls.append((list(argv), dict(env), Path(cwd) if cwd else None))
        if argv[1:3] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{SHA}\n", stderr="")
        assert argv[1:3] == ["push", "--porcelain"]
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(managed_git, "clone_registered_commit_via_bundle", fake_clone_registered_commit)
    monkeypatch.setattr(managed_git.subprocess, "run", fake_run)

    managed_git.push_exact_sha(
        project_root=tmp_path,
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
        username="gpakoh",
        token=token,
        git_base="https://git.example.test",
    )

    assert source_clone["source_root"] == tmp_path.resolve()
    assert source_clone["expected_sha"] == SHA
    clone_env = source_clone["base_env"]
    assert isinstance(clone_env, dict)
    assert "Authorization" not in " ".join(clone_env.values())
    assert clone_env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert len(calls) == 2
    push_argv, push_env, push_cwd = calls[1]
    assert push_cwd is not None and push_cwd != tmp_path
    assert push_cwd.name == "repo"
    assert token not in " ".join(push_argv)
    assert "@" not in push_argv[3]
    assert push_argv[-1] == f"{SHA}:refs/heads/hardening/runtime-deploy"
    expected_auth = base64.b64encode(f"gpakoh:{token}".encode()).decode("ascii")
    assert push_env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {expected_auth}"
    assert push_env["GIT_CONFIG_VALUE_1"] == "false"
    assert push_env["GIT_CONFIG_VALUE_2"] == ""
    assert "GITEA_TOKEN" not in push_env


def test_push_exact_sha_bundle_bridge_failure_is_sanitized(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def reject_materialization(**_kwargs: Any) -> None:
        raise managed_git.RegisteredSourceCloneError(
            "sensitive source failure secret-token",
            phase="source_trust",
            retryable=False,
            failure_class="permission_denied",
        )

    def must_not_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("git must not run after source materialization rejection")

    monkeypatch.setattr(managed_git, "clone_registered_commit_via_bundle", reject_materialization)
    monkeypatch.setattr(managed_git.subprocess, "run", must_not_run)

    with pytest.raises(
        managed_git.ManagedGitError,
        match="failed to stage registered Git repository during source_trust",
    ) as excinfo:
        managed_git.push_exact_sha(
            project_root=tmp_path,
            owner="gpakoh",
            repo="gpt-browser-bridge",
            destination_branch="hardening/runtime-deploy",
            expected_sha=SHA,
            username="gpakoh",
            token="secret",
            git_base="https://git.example.test",
        )
    assert "failure_class=permission_denied" in str(excinfo.value)
    assert "secret-token" not in str(excinfo.value)


@pytest.mark.parametrize("kind", ["timeout", "os_error"])
def test_push_exact_sha_transport_failure_after_dispatch_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    monkeypatch.setattr(
        managed_git,
        "clone_registered_commit_via_bundle",
        lambda **_kwargs: None,
    )

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{SHA}\n", stderr="")
        assert argv[1:3] == ["push", "--porcelain"]
        if kind == "timeout":
            raise subprocess.TimeoutExpired(argv, 60)
        raise OSError("private host path")

    monkeypatch.setattr(managed_git.subprocess, "run", fake_run)
    with pytest.raises(managed_git.ManagedGitMutationError, match="did not complete") as caught:
        managed_git.push_exact_sha(
            project_root=tmp_path,
            owner="gpakoh",
            repo="gpt-browser-bridge",
            destination_branch="hardening/runtime-deploy",
            expected_sha=SHA,
            username="gpakoh",
            token="secret",
            git_base="https://git.example.test",
        )
    assert caught.value.transport_failure == {"kind": kind}
    assert "private host path" not in str(caught.value)


def test_push_exact_sha_rejects_protected_branch_before_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = False

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("git must not run")

    monkeypatch.setattr(managed_git.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="protected destination"):
        managed_git.push_exact_sha(
            project_root=tmp_path,
            owner="gpakoh",
            repo="gpt-browser-bridge",
            destination_branch="main",
            expected_sha=SHA,
            username="gpakoh",
            token="secret",
            git_base="https://git.example.test",
        )
    assert not called


def test_push_failure_does_not_surface_remote_or_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "never-leak-me"

    monkeypatch.setattr(
        managed_git,
        "clone_registered_commit_via_bundle",
        lambda **_kwargs: None,
    )

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{SHA}\n", stderr="")
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr=f"fatal https://user:{token}@git.example.test/private.git",
        )

    monkeypatch.setattr(managed_git.subprocess, "run", fake_run)
    with pytest.raises(managed_git.ManagedGitError) as exc_info:
        managed_git.push_exact_sha(
            project_root=tmp_path,
            owner="gpakoh",
            repo="gpt-browser-bridge",
            destination_branch="hardening/runtime-deploy",
            expected_sha=SHA,
            username="gpakoh",
            token=token,
            git_base="https://git.example.test",
        )
    assert isinstance(exc_info.value, managed_git.ManagedGitMutationError)
    message = str(exc_info.value)
    assert token not in message
    assert "git.example.test" not in message
    assert message == "managed Git push failed with exit code 1"
    assert exc_info.value.transport_failure == {"kind": "nonzero_exit", "exit_code": 1}


class _Registry:
    def __init__(self, root: Path) -> None:
        self.root = root

    def project_info(self, project: str) -> dict[str, Any]:
        assert project == "gpt-browser-bridge-hardening"
        return {"root": str(self.root), "type": "supervisor-workspace"}


class _FakeGiteaClient:
    def __init__(self, token: str) -> None:
        assert token == "managed-token"

    async def __aenter__(self) -> _FakeGiteaClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get_user(self) -> dict[str, Any]:
        return {"login": "gpakoh"}

    async def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        assert (owner, repo) == ("gpakoh", "gpt-browser-bridge")
        return {"permissions": {"push": True}, "default_branch": "master"}

    async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
        assert (owner, repo, branch) == (
            "gpakoh",
            "gpt-browser-bridge",
            "hardening/runtime-deploy",
        )
        return {
            "name": "hardening/runtime-deploy",
            "protected": False,
            "commit": {"id": SHA},
        }

    async def list_branches(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("trusted push must verify the exact branch directly, not via pagination")


def _install_push_adapter_mocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    client_type: type[_FakeGiteaClient],
    push_impl: Any,
) -> None:
    staging = tmp_path / "trusted-candidate-staging"
    staging.mkdir(exist_ok=True)
    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: client_type)
    monkeypatch.setattr(
        remote,
        "validate_task_candidate_for_push",
        lambda **_kwargs: (_trusted_receipt(SHA), staging),
    )
    monkeypatch.setattr(remote, "push_trusted_staging_sha", push_impl)


@pytest.mark.asyncio
async def test_adapter_denies_actual_nonstandard_default_branch_before_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class DefaultDevelopClient(_FakeGiteaClient):
        async def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
            assert (owner, repo) == ("gpakoh", "gpt-browser-bridge")
            return {"permissions": {"push": True}, "default_branch": "develop"}

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("default branch must be denied before mutation")

    _install_push_adapter_mocks(monkeypatch, tmp_path, DefaultDevelopClient, must_not_push)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="develop",
        expected_sha=SHA,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "POLICY_DENIED"
    assert "default branch" in result["error"]["message"]


@pytest.mark.asyncio
async def test_adapter_denies_protected_branch_before_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class ProtectedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": True, "commit": {"id": SHA}}

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("protected branch must be denied before mutation")

    _install_push_adapter_mocks(monkeypatch, tmp_path, ProtectedClient, must_not_push)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "POLICY_DENIED"
    assert "protected" in result["error"]["message"]


@pytest.mark.asyncio
async def test_adapter_allows_new_branch_then_verifies_exact_branch_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pushed = {"done": False}

    class NewBranchClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            if not pushed["done"]:
                request = httpx.Request("GET", "https://git.example.test/branch")
                response = httpx.Response(404, request=request)
                raise httpx.HTTPStatusError("not found", request=request, response=response)
            return {"name": branch, "protected": False, "commit": {"id": SHA}}

    def push(**_kwargs: Any) -> None:
        pushed["done"] = True

    _install_push_adapter_mocks(monkeypatch, tmp_path, NewBranchClient, push)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )
    assert pushed["done"] is True
    assert result["ok"] is True
    assert result["result"]["verified"] is True
    assert result["result"]["remote_ref"] == "refs/heads/hardening/runtime-deploy"
    assert result["result"]["remote_observed_sha"] == SHA


@pytest.mark.asyncio
async def test_adapter_post_push_direct_verification_rejects_wrong_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pushed = {"done": False}

    class WrongHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch,
                "protected": False,
                "commit": {"id": "0" * 40 if pushed["done"] else "1" * 40},
            }

    def push(**_kwargs: Any) -> None:
        pushed["done"] = True

    _install_push_adapter_mocks(monkeypatch, tmp_path, WrongHeadClient, push)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )
    assert pushed["done"] is True
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is True
    assert result["error"]["hint"]
    assert result["error"]["details"] == {
        "remote_ref": "refs/heads/hardening/runtime-deploy",
        "expected_sha": SHA,
        "remote_observed_sha": "0" * 40,
        "owner": "gpakoh",
        "repo": "gpt-browser-bridge",
        "branch": "hardening/runtime-deploy",
    }


@pytest.mark.asyncio
async def test_materialize_adapter_uses_authoritative_job_and_isolated_verifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class AgentClient:
        def job_result(self, job_id: str, redact_output: bool = True) -> dict[str, Any]:
            captured["job_id"] = job_id
            captured["redact_output"] = redact_output
            return {"status": "completed", "exit_code": 0}

    def fake_verify(*, staging_root, expected_sha, required_checks):
        captured["staging_root"] = staging_root
        captured["expected_sha"] = expected_sha
        captured["required_checks"] = required_checks

    def fake_materialize(**kwargs: Any) -> dict[str, Any]:
        captured["materialize"] = kwargs
        assert kwargs["expected_diff_sha256"] == "a" * 64
        assert kwargs["job_result"]("job-trusted")["status"] == "completed"
        kwargs["verify_candidate"](tmp_path / "candidate", SHA, ["pytest -q"])
        return {
            "base_head": "0" * 40,
            "implementation_diff_sha256": "a" * 64,
            "candidate_head_sha": SHA,
            "created_at": "2026-08-31T00:00:00+00:00",
        }

    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_agent_client", lambda: AgentClient())
    monkeypatch.setattr(remote, "verify_candidate_via_docker", fake_verify)
    monkeypatch.setattr(remote, "materialize_task_candidate", fake_materialize)

    result = await remote.gitea_materialize_task_candidate(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_diff_sha256="a" * 64,
    )

    assert result["ok"] is True
    assert captured["job_id"] == "job-trusted"
    assert captured["redact_output"] is True
    assert captured["required_checks"] == ["pytest -q"]
    assert captured["materialize"]["project_root"] == str(tmp_path)


@pytest.mark.asyncio
async def test_materialize_adapter_can_seed_missing_delivery_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class AgentClient:
        def job_result(self, job_id: str, redact_output: bool = True) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0}

    def fake_record_contract(**kwargs: Any) -> dict[str, Any]:
        captured["contract"] = kwargs
        return {"ok": True}

    def fake_materialize(**kwargs: Any) -> dict[str, Any]:
        captured["materialize"] = kwargs
        return {
            "base_head": "0" * 40,
            "implementation_diff_sha256": "a" * 64,
            "candidate_head_sha": SHA,
            "created_at": "2026-08-31T00:00:00+00:00",
        }

    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_agent_client", lambda: AgentClient())
    monkeypatch.setattr(remote, "record_task_delivery_contract", fake_record_contract)
    monkeypatch.setattr(remote, "materialize_task_candidate", fake_materialize)

    result = await remote.gitea_materialize_task_candidate(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_diff_sha256="a" * 64,
        base_ref="0" * 40,
        allowed_files=["src/**"],
        forbidden_files=["secrets/**"],
        required_checks=["pytest -q"],
    )

    assert result["ok"] is True
    assert result["result"]["delivery_contract_recorded"] is True
    assert captured["contract"] == {
        "project": "gpt-browser-bridge-hardening",
        "task_id": "candidate-task-123",
        "base_ref": "0" * 40,
        "allowed_files": ["src/**"],
        "forbidden_files": ["secrets/**"],
        "required_checks": ["pytest -q"],
    }
    assert captured["materialize"]["expected_diff_sha256"] == "a" * 64


@pytest.mark.asyncio
async def test_materialize_adapter_rejects_partial_delivery_contract_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_agent_client", lambda: object())

    result = await remote.gitea_materialize_task_candidate(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_diff_sha256="a" * 64,
        allowed_files=["src/**"],
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert "base_ref is required" in result["error"]["message"]


@pytest.mark.asyncio
async def test_adapter_pushes_only_validator_selected_trusted_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}
    staging = tmp_path / "trusted-candidate-staging"
    staging.mkdir()

    def fake_validate(**kwargs: Any):
        assert kwargs["project"] == "gpt-browser-bridge-hardening"
        assert kwargs["task_id"] == "candidate-task-123"
        assert kwargs["expected_sha"] == SHA
        return _trusted_receipt(SHA), staging

    def fake_push(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: _FakeGiteaClient)
    monkeypatch.setattr(remote, "validate_task_candidate_for_push", fake_validate)
    monkeypatch.setattr(remote, "push_trusted_staging_sha", fake_push)

    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert result["ok"] is True
    assert result["result"]["verified"] is True
    assert result["result"]["sha"] == SHA
    assert result["result"]["checks_verified"] is True
    assert captured["staging_root"] == staging
    assert captured["expected_sha"] == SHA
    assert captured["token"] == "managed-token"


@pytest.mark.asyncio
async def test_adapter_candidate_error_preserves_machine_code_and_details(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny_candidate(**_kwargs: Any):
        raise remote.CandidateError(
            "agent job is not terminal-successful",
            code="CANDIDATE_JOB_NOT_SUCCESSFUL",
            retryable=True,
            hint="Wait for completion.",
            details={"job_status": "running", "exit_code": None},
        )

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "validate_task_candidate_for_push", deny_candidate)

    async def inline_to_thread(func, *args: Any, **kwargs: Any):
        return func(*args, **kwargs)

    monkeypatch.setattr(remote.asyncio, "to_thread", inline_to_thread)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CANDIDATE_JOB_NOT_SUCCESSFUL"
    assert result["error"]["retryable"] is True
    assert result["error"]["hint"] == "Wait for completion."
    assert result["error"]["details"] == {"job_status": "running", "exit_code": None}


@pytest.mark.asyncio
async def test_adapter_candidate_denial_happens_before_remote_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class OrdinaryRegistry:
        def project_info(self, project: str) -> dict[str, Any]:
            assert project == "gpt-browser-bridge-hardening"
            return {"root": str(tmp_path), "type": "repository"}

    candidate_calls: list[dict[str, Any]] = []

    def deny_candidate(**kwargs: Any):
        candidate_calls.append(kwargs)
        raise remote.CandidateError("candidate receipt project/task binding mismatch")

    def remote_client_must_not_run() -> Any:
        raise AssertionError("Gitea client must not run before candidate authorization")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: OrdinaryRegistry())
    monkeypatch.setattr(remote, "validate_task_candidate_for_push", deny_candidate)
    monkeypatch.setattr(remote, "_server_gitea_client", remote_client_must_not_run)

    async def inline_to_thread(func, *args: Any, **kwargs: Any):
        return func(*args, **kwargs)

    monkeypatch.setattr(remote.asyncio, "to_thread", inline_to_thread)
    assert remote.gitea_push_local_ref.__globals__["validate_task_candidate_for_push"] is deny_candidate
    assert remote.gitea_push_local_ref.__globals__["CandidateError"] is remote.CandidateError

    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert len(candidate_calls) == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "POLICY_DENIED"
    assert "project/task" in result["error"]["message"]


@pytest.mark.asyncio
async def test_verified_workspace_adapter_rechecks_then_pushes_exact_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"proof_calls": 0}
    proof = {
        "base_sha": "0" * 40,
        "head_sha": SHA,
        "clean": True,
        "status_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "changed_files": ["app/a.py", "tests/test_a.py"],
        "allowed_files": ["app/**", "tests/**"],
        "scope_verified": True,
    }

    def verify_workspace(**kwargs: Any) -> dict[str, Any]:
        captured["proof_calls"] += 1
        captured["verify_kwargs"] = kwargs
        return dict(proof)

    def verify_checks(**kwargs: Any) -> None:
        captured["checks"] = kwargs

    def push(**kwargs: Any) -> None:
        captured["push"] = kwargs

    class NewlyPublishedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            # This test exercises the mutation path, not the separately
            # covered already-published read-only outcome.
            if "push" not in captured:
                return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}
            return await super().get_branch(owner, repo, branch)

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: NewlyPublishedClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify_checks)
    monkeypatch.setattr(remote, "push_exact_sha", push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**\ntests/**",
        required_checks="pytest -q\nruff check .",
    )

    assert result["ok"] is True
    assert captured["proof_calls"] == 3
    assert result["result"]["candidate_verified_after_push"] is True
    assert captured["checks"] == {
        "workspace_root": tmp_path,
        "expected_sha": SHA,
        "required_checks": ["pytest -q", "ruff check ."],
    }
    assert captured["push"]["project_root"] == str(tmp_path)
    assert captured["push"]["expected_sha"] == SHA
    assert captured["push"]["token"] == "managed-token"
    assert result["result"]["changed_files"] == ["app/a.py", "tests/test_a.py"]
    assert result["result"]["checks_verified"] is True
    assert result["result"]["remote_observed_sha"] == SHA


@pytest.mark.asyncio
async def test_verified_workspace_adapter_requires_checks_before_workspace_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITEA_TOKEN", "managed-token")

    def registry_must_not_run() -> Any:
        raise AssertionError("workspace registry must not run before required_checks validation")

    monkeypatch.setattr(remote, "_server_workspace_registry", registry_must_not_run)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks=" \n ",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert "required_checks" in result["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allowed_files,required_checks,expected_checks",
    [
        # required_checks is newline-separated only: a comma-separated
        # string stays a single command (commas are data in commands).
        ("app/**,tests/**", "pytest -q,ruff check .", ["pytest -q,ruff check ."]),
        # A comma inside a command must survive: newline is the only
        # separator for required_checks.
        ("app/**", "pytest -q tests/test_a.py,tests/test_b.py\nruff check .", ["pytest -q tests/test_a.py,tests/test_b.py", "ruff check ."]),
        # Mixed separators for allowed_files.
        ("app/**\ntests/**,docs/**", "pytest -q", ["pytest -q"]),
    ],
)
async def test_verified_push_splits_contract_fields_consistently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    allowed_files: str, required_checks: str, expected_checks: list[str],
) -> None:
    captured: dict[str, Any] = {}
    proof = {
        "base_sha": "0" * 40,
        "head_sha": SHA,
        "clean": True,
        "status_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "changed_files": ["app/a.py"],
        "allowed_files": ["app/**"],
        "scope_verified": True,
    }

    def verify_workspace(**kwargs: Any) -> dict[str, Any]:
        captured["allowed_files"] = kwargs["allowed_files"]
        return dict(proof)

    def verify_checks(**kwargs: Any) -> None:
        captured["checks"] = kwargs

    def push(**kwargs: Any) -> None:
        captured["push"] = kwargs

    class NewlyPublishedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            if "push" not in captured:
                return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}
            return await super().get_branch(owner, repo, branch)

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: NewlyPublishedClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify_checks)
    monkeypatch.setattr(remote, "push_exact_sha", push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files=allowed_files,
        required_checks=required_checks,
    )

    assert result["ok"] is True
    assert captured["checks"]["required_checks"] == expected_checks
    assert captured["allowed_files"] == [
        part.strip() for part in allowed_files.replace(",", "\n").splitlines() if part.strip()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["load", "lookup"])
async def test_verified_push_registry_policy_denial_is_distinct_and_redacted(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from app.workspace.policy import WorkspacePolicyError

    def deny(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkspacePolicyError("private-registry-path-and-secret")

    def must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("verification or remote access after registry denial")

    class DeniedRegistry:
        project_info = deny

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(
        remote, "_server_workspace_registry", deny if stage == "load" else DeniedRegistry
    )
    for name in (
        "verify_registered_delivery_workspace",
        "verify_workspace_via_docker",
        "_server_gitea_client",
        "push_exact_sha",
    ):
        monkeypatch.setattr(remote, name, must_not_run)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == "POLICY_DENIED"
    assert error["retryable"] is False
    assert error["details"]["phase"] == "workspace_registry"
    assert error["details"]["registry_stage"] == stage
    assert error["details"]["mutation_started"] is False
    assert error["details"]["mutation_occurred"] is False
    assert "private-registry-path-and-secret" not in str(result)


@pytest.mark.asyncio
async def test_verified_workspace_adapter_denial_happens_before_gitea(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny(**_kwargs: Any) -> dict[str, Any]:
        raise remote.VerifiedWorkspaceError("WORKSPACE_DIRTY", "delivery workspace must be clean")

    def client_must_not_run() -> Any:
        raise AssertionError("Gitea access must happen only after workspace verification")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", deny)
    monkeypatch.setattr(remote, "_server_gitea_client", client_must_not_run)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_DIRTY"


def _delivery_proof() -> dict[str, Any]:
    return {
        "base_sha": "0" * 40,
        "head_sha": SHA,
        "clean": True,
        "status_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "worktree_sha256": "a" * 64,
        "changed_files": ["app/a.py", "tests/test_a.py"],
        "allowed_files": ["app/**"],
        "scope_verified": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "check_code"),
    [
        ("dirty", "WORKSPACE_DIRTY"),
        ("proof_changed", "WORKSPACE_PROOF_CHANGED"),
        ("unavailable", "WORKSPACE_VERIFICATION_FAILED"),
    ],
)
async def test_verified_push_reports_candidate_drift_after_remote_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str, check_code: str
) -> None:
    state = {"checks": 0, "pushes": 0}

    def verify_workspace(**_kwargs: Any) -> dict[str, Any]:
        state["checks"] += 1
        if state["checks"] == 3:
            if failure == "dirty":
                raise remote.VerifiedWorkspaceError(
                    "WORKSPACE_DIRTY", "candidate became dirty after push"
                )
            if failure == "unavailable":
                raise OSError("private host path must not leak")
            return {**_delivery_proof(), "status_sha256": "f" * 64}
        return _delivery_proof()

    def push(**_kwargs: Any) -> None:
        state["pushes"] += 1

    class NewlyPublishedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            if state["pushes"] == 0:
                return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}
            return await super().get_branch(owner, repo, branch)

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: NewlyPublishedClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", lambda **_kwargs: None)
    monkeypatch.setattr(remote, "push_exact_sha", push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert state == {"checks": 3, "pushes": 1}
    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["retryable"] is False
    assert "private host path" not in str(result)
    assert "Do not repeat the push" in result["error"]["hint"]
    details = dict(result["error"]["details"])
    audit_intent_id = details.pop("audit_intent_id")
    assert isinstance(audit_intent_id, str) and len(audit_intent_id) == 32
    assert details == {
        "phase": "candidate_post_push",
        "audit_outcome_persisted": True,
        "mutation_started": True,
        "mutation_occurred": True,
        "expected_head_sha": SHA,
        "published_sha": SHA,
        "remote_observed_sha": SHA,
        "branch": "hardening/runtime-deploy",
        "workspace_check_code": check_code,
    }


@pytest.mark.asyncio
async def test_verified_commit_verifier_error_is_structured_no_push_no_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def verify_workspace(**kwargs: Any) -> dict[str, Any]:
        return _delivery_proof()

    def deny_checks(**kwargs: Any) -> None:
        raise remote.CandidateVerificationError(
            "a required verification check failed with exit code 83",
            code="CANDIDATE_CHECK_FAILED",
            phase="candidate_check",
            retryable=False,
            details={
                "phase": "candidate_check",
                "exit_code": 83,
                "check_index": 1,
                "failed_check": "ruff check .",
                "mutation_occurred": False,
                "output_tail": (
                    "fatal: /media/1TB/gpt-browser-bridge/app/main.py\n"
                    "Token: ghp_zzz\n"
                    "Authorization: Basic dXNlcjpzZWNyZXQ=\n"
                ),
            },
        )

    def must_not_push(**kwargs: Any) -> None:
        raise AssertionError("trusted push must not run after verification failure")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: _FakeGiteaClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", deny_checks)
    monkeypatch.setattr(remote, "push_exact_sha", must_not_push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q\nruff check .",
    )

    assert result["ok"] is False
    error = result["error"]
    assert error["code"] == "CANDIDATE_CHECK_FAILED"
    assert error["retryable"] is False
    assert error["message"] == "a required verification check failed with exit code 83"
    details = error["details"]
    assert details["phase"] == "candidate_check"
    assert details["failed_check"] == "ruff check ."
    assert details["check_index"] == 1
    assert details["mutation_occurred"] is False
    assert details["expected_base_sha"] == "0" * 40
    assert details["expected_head_sha"] == SHA
    assert details["branch"] == "hardening/runtime-deploy"
    assert details["allowed_files"] == ["app/**"]
    assert details["required_checks"] == ["pytest -q", "ruff check ."]

    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    assert "CandidateVerificationError" not in serialized
    assert "/media/1TB" not in serialized
    assert "ghp_zzz" not in serialized
    assert "dXNlcjpzZWNyZXQ=" not in serialized


@pytest.mark.asyncio
async def test_verified_commit_provenance_denial_is_typed_and_never_pushes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny_checks(**_kwargs: Any) -> None:
        raise remote.CandidateVerificationError(
            "unresolved or unsafe primary tool provenance in verifier receipt",
            code="VERIFIER_PROVENANCE_UNRESOLVED",
            phase="receipt_validation",
            retryable=False,
            details={
                "phase": "receipt_validation",
                "mutation_occurred": False,
                "check_index": 0,
                "provenance_reason": "not_found_on_trusted_path",
            },
        )

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("no remote mutation after provenance denial")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", lambda **_kw: _delivery_proof())
    monkeypatch.setattr(remote, "verify_workspace_via_docker", deny_checks)
    monkeypatch.setattr(remote, "push_exact_sha", must_not_push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="(git diff --check HEAD)",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "VERIFIER_PROVENANCE_UNRESOLVED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["phase"] == "receipt_validation"
    assert result["error"]["details"]["check_index"] == 0
    assert result["error"]["details"]["mutation_occurred"] is False
    assert result["error"]["details"]["provenance_reason"] == "not_found_on_trusted_path"


@pytest.mark.asyncio
async def test_verified_commit_clean_tree_failure_is_structured_no_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny(**_kwargs: Any) -> dict[str, Any]:
        raise remote.VerifiedWorkspaceError(
            "WORKSPACE_DIRTY",
            "delivery workspace must be clean before trusted push",
            retryable=False,
            details={"status_sha256": "a" * 64, "status_bytes": 12},
        )

    def client_must_not_run() -> Any:
        raise AssertionError("Gitea access must happen only after verification")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", deny)
    monkeypatch.setattr(remote, "_server_gitea_client", client_must_not_run)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_DIRTY"
    details = result["error"]["details"]
    assert details["phase"] == "clean_tree_check"
    assert details["mutation_occurred"] is False
    assert details["status_sha256"] == "a" * 64
    assert details["status_bytes"] == 12
    assert details["expected_head_sha"] == SHA


@pytest.mark.asyncio
async def test_verified_commit_post_push_mismatch_marks_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pushed = {"done": False}

    class WrongHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch,
                "protected": False,
                "commit": {"id": "0" * 40 if pushed["done"] else "1" * 40},
            }

    def verify_workspace(**kwargs: Any) -> dict[str, Any]:
        return _delivery_proof()

    def verify_checks(**kwargs: Any) -> None:
        return None

    def push(**kwargs: Any) -> None:
        pushed["done"] = True

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: WrongHeadClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify_checks)
    monkeypatch.setattr(remote, "push_exact_sha", push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert pushed["done"] is True
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_occurred"] is None
    assert result["error"]["details"]["phase"] == "push_postcondition"
    assert result["error"]["details"]["observed"]["head_sha"] == "0" * 40
    assert "Do not retry" in result["error"]["hint"]



def _install_verified_push_reconciliation_mocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    client_type: type[_FakeGiteaClient],
    push_impl: Any,
) -> None:
    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: client_type)
    monkeypatch.setattr(
        remote,
        "verify_registered_delivery_workspace",
        lambda **_kwargs: _delivery_proof(),
    )
    monkeypatch.setattr(remote, "verify_workspace_via_docker", lambda **_kwargs: None)
    monkeypatch.setattr(remote, "push_exact_sha", push_impl)
    monkeypatch.setattr(remote, "_GITEA_VERIFIED_PUSH_RECONCILE_DELAY_SECONDS", 0)


@pytest.mark.asyncio
async def test_verified_push_refuses_dispatch_when_durable_intent_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    push_calls = 0

    class OldBranchClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}

    def push(**_kwargs: Any) -> None:
        nonlocal push_calls
        push_calls += 1

    class UnavailableAudit:
        def append_required(self, _event: Any) -> None:
            raise remote.AuditWriteError("disk full; private secret")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, OldBranchClient, push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", UnavailableAudit)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert push_calls == 0
    assert result["ok"] is False
    assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert result["error"]["details"]["mutation_started"] is False
    assert "private secret" not in str(result)


@pytest.mark.asyncio
async def test_verified_push_records_durable_intent_before_dispatch_and_outcome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[Any] = []
    pushed = False

    class AuditedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch,
                "protected": False,
                "commit": {"id": SHA if pushed else "1" * 40},
            }

    class CapturingAudit:
        def append_required(self, event: Any) -> None:
            events.append(event)

        def append(self, event: Any) -> None:
            events.append(event)

    def push(**_kwargs: Any) -> None:
        nonlocal pushed
        assert len(events) == 1  # Durable intent must exist before transport.
        assert events[0].metadata["expected_head_sha"] == SHA
        pushed = True

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, AuditedClient, push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", CapturingAudit)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert result["ok"] is True
    assert pushed is True
    assert len(events) == 2
    intent, outcome = events
    assert intent.event_type == "mcp.gitea_verified_push_intent"
    assert outcome.event_type == "mcp.gitea_verified_push_outcome"
    intent_id = intent.metadata["correlation_id"]
    assert len(intent_id) == 32
    assert outcome.metadata["correlation_id"] == intent_id
    assert outcome.metadata["outcome"] == "remote_exact_head_verified"
    assert result["result"]["audit_intent_id"] == intent_id
    assert "managed-token" not in repr(events)


@pytest.mark.asyncio
async def test_verified_push_unknown_is_audited_without_retry_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[Any] = []
    pushes = 0

    class OldHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}

    class CapturingAudit:
        def append_required(self, event: Any) -> None:
            events.append(event)

        def append(self, event: Any) -> None:
            events.append(event)

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        assert len(events) == 1
        pushes += 1
        raise managed_git.ManagedGitMutationError(
            "private source path", transport_failure={"kind": "timeout"}
        )

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, OldHeadClient, push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", CapturingAudit)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert pushes == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_started"] is True
    assert len(events) == 2
    assert events[1].metadata["outcome"] == "remote_postcondition_unproven"
    assert "transport_failure" not in events[0].metadata
    assert events[1].metadata["transport_failure"] == {"kind": "timeout"}
    assert result["error"]["details"]["transport_failure"] == {"kind": "timeout"}
    intent_id = events[0].metadata["correlation_id"]
    assert events[1].metadata["correlation_id"] == intent_id
    assert result["error"]["details"]["audit_intent_id"] == intent_id
    assert "private source path" not in str(result)
    assert "private source path" not in repr(events)


@pytest.mark.asyncio
async def test_verified_push_reconcile_only_does_not_require_mutation_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("read-only reconcile must not run git push")

    class NoMutationAudit:
        def append_required(self, _event: Any) -> None:
            raise AssertionError("read-only reconcile must not need an intent")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, _FakeGiteaClient, must_not_push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", NoMutationAudit)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
        reconcile_only=True,
    )
    assert result["ok"] is True
    assert result["result"]["outcome"] == "already_published"
    assert result["result"]["mutation_started"] is False
    assert "audit_intent_id" not in result["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, managed_git.ManagedGitError])
async def test_verified_push_unexpected_postdispatch_error_remains_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error_type: type[Exception]
) -> None:
    pushes = 0
    events: list[Any] = []

    class OldHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}

    class CapturingAudit:
        def append_required(self, event: Any) -> None:
            events.append(event)

        def append(self, event: Any) -> None:
            events.append(event)

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        pushes += 1

    async def unexpected_reconciliation(*_args: Any, **_kwargs: Any) -> None:
        raise error_type("sensitive data that must never be exposed")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, OldHeadClient, push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", CapturingAudit)
    monkeypatch.setattr(
        remote, "_reconcile_verified_push_postcondition", unexpected_reconciliation
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert pushes == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_started"] is True
    assert result["error"]["details"]["mutation_occurred"] is None
    assert events[1].metadata["outcome"] == "remote_postcondition_unproven"
    assert result["error"]["details"]["audit_intent_id"] == events[0].metadata["correlation_id"]
    assert "sensitive data" not in str(result)


def _missing_branch_error() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://git.example.test/branch")
    response = httpx.Response(404, request=request)
    return httpx.HTTPStatusError("not found", request=request, response=response)


@pytest.mark.asyncio
@pytest.mark.parametrize("reconcile_only", [False, True])
async def test_verified_push_existing_exact_head_is_read_only_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reconcile_only: bool
) -> None:
    reads = {"count": 0}

    class ExistingHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            reads["count"] += 1
            return await super().get_branch(owner, repo, branch)

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("an already published exact SHA must not be pushed twice")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, ExistingHeadClient, must_not_push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
        reconcile_only=reconcile_only,
    )
    assert result["ok"] is True
    assert result["result"]["outcome"] == "already_published"
    assert result["result"]["remote_observed_sha"] == SHA
    assert result["result"]["checks_verified"] is True
    assert result["result"]["mutation_started"] is False
    assert result["result"]["candidate_verified_after_push"] is True
    assert reads["count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("second_state", ["changed", "missing", "transport_error"])
async def test_verified_push_existing_head_drift_never_mutates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    second_state: str,
) -> None:
    reads = {"count": 0}

    class ChangingHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            reads["count"] += 1
            if reads["count"] == 1:
                return await super().get_branch(owner, repo, branch)
            if second_state == "missing":
                raise _missing_branch_error()
            if second_state == "transport_error":
                raise TimeoutError("private provider diagnostics must not be echoed")
            return {"name": branch, "protected": False, "commit": {"id": "2" * 40}}

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("a changing positive branch receipt must never trigger push")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, ChangingHeadClient, must_not_push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["phase"] == "existing_push_postcondition"
    assert result["error"]["details"]["mutation_started"] is False
    assert "private provider" not in str(result)
    assert reads["count"] == 2


@pytest.mark.asyncio
async def test_verified_push_existing_head_workspace_drift_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = {"count": 0}

    def verify_workspace(**_kwargs: Any) -> dict[str, Any]:
        calls["count"] += 1
        if calls["count"] == 3:
            return {**_delivery_proof(), "status_sha256": "f" * 64}
        return _delivery_proof()

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("already published exact SHA must not be pushed")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, _FakeGiteaClient, must_not_push
    )
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_started"] is False
    assert result["error"]["details"]["published_sha"] == SHA
    assert calls["count"] == 3


@pytest.mark.asyncio
async def test_verified_push_post_push_digest_drift_is_contended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only ``worktree_sha256`` changes after the push (same HEAD, clean
    status, identical scope): the content digest must fail the post-push
    recheck closed with ``mutation_occurred=True``."""
    state = {"checks": 0, "pushes": 0}

    def verify_workspace(**_kwargs: Any) -> dict[str, Any]:
        state["checks"] += 1
        if state["checks"] == 3:
            return {**_delivery_proof(), "worktree_sha256": "b" * 64}
        return _delivery_proof()

    def push(**_kwargs: Any) -> None:
        state["pushes"] += 1

    class NewlyPublishedClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            if state["pushes"] == 0:
                return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}
            return await super().get_branch(owner, repo, branch)

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _Registry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: NewlyPublishedClient)
    monkeypatch.setattr(remote, "verify_registered_delivery_workspace", verify_workspace)
    monkeypatch.setattr(remote, "verify_workspace_via_docker", lambda **_kwargs: None)
    monkeypatch.setattr(remote, "push_exact_sha", push)

    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert state == {"checks": 3, "pushes": 1}
    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["retryable"] is False
    assert "Do not repeat the push" in result["error"]["hint"]
    details = result["error"]["details"]
    assert details["phase"] == "candidate_post_push"
    assert details["mutation_started"] is True
    assert details["mutation_occurred"] is True
    assert details["expected_head_sha"] == SHA
    assert details["published_sha"] == SHA
    assert details["remote_observed_sha"] == SHA
    assert details["workspace_check_code"] == "WORKSPACE_PROOF_CHANGED"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_head", ["absent", "wrong"])
async def test_verified_push_reconcile_only_never_writes_on_nonmatching_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    remote_head: str,
) -> None:
    reads = {"count": 0}

    class NonmatchingHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            reads["count"] += 1
            if remote_head == "absent":
                raise _missing_branch_error()
            return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("reconcile_only must never attempt a remote mutation")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, NonmatchingHeadClient, must_not_push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
        reconcile_only=True,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["phase"] == "existing_push_postcondition"
    assert result["error"]["details"]["mutation_started"] is False
    assert reads["count"] == 1


@pytest.mark.asyncio
async def test_verified_push_reconcile_only_rejects_wrong_type_before_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setattr(
        remote,
        "_server_workspace_registry",
        lambda: (_ for _ in ()).throw(AssertionError("workspace must not be read")),
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
        reconcile_only="yes",  # type: ignore[arg-type]
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_verified_commit_reconciles_response_lost_after_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state: dict[str, Any] = {"sha": "1" * 40, "push_calls": 0, "reads": 0}

    class ResponseLostClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            state["reads"] += 1
            return {"name": branch, "protected": False, "commit": {"id": state["sha"]}}

    def push(**_kwargs: Any) -> None:
        state["push_calls"] += 1
        state["sha"] = SHA
        raise managed_git.ManagedGitMutationError("managed Git push did not complete")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, ResponseLostClient, push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert state["push_calls"] == 1
    assert result["ok"] is True
    assert result["result"]["remote_observed_sha"] == SHA
    assert result["result"]["outcome"] == "completed_after_ambiguous_response"
    assert result["result"]["reconciliation_attempts"] == 1
    assert state["reads"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "push_response_lost",
    [True, False],
    ids=["lost-push-ack", "push-returned-success"],
)
@pytest.mark.parametrize(
    "initial_sha",
    [None, "1" * 40],
    ids=["branch-created-late", "old-tip-updated-late"],
)
async def test_verified_push_delayed_visibility_cannot_prove_no_mutation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_sha: str | None,
    push_response_lost: bool,
) -> None:
    """Three stale branch reads cannot authorize a retry of a started push."""
    state: dict[str, Any] = {"reads": 0, "push_calls": 0}

    class DelayedVisibilityClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            state["reads"] += 1
            # Preflight and all three bounded reconciliation reads still show
            # the old state. The actual pushed SHA appears on the next read.
            if state["reads"] <= 4:
                if initial_sha is None:
                    raise _missing_branch_error()
                return {
                    "name": branch,
                    "protected": False,
                    "commit": {"id": initial_sha},
                }
            return {"name": branch, "protected": False, "commit": {"id": SHA}}

    def push(**_kwargs: Any) -> None:
        state["push_calls"] += 1
        if push_response_lost:
            raise managed_git.ManagedGitMutationError("push response lost")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, DelayedVisibilityClient, push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )
    assert state["push_calls"] == 1
    assert state["reads"] == 4
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["mutation_started"] is True
    assert result["error"]["details"]["mutation_occurred"] is None
    assert result["error"]["details"]["reconciliation_attempts"] == 3
    assert "Do not retry" in result["error"]["hint"]

    # This is the observed #656 failure mode: a later authoritative read
    # reveals the branch after a false "unchanged" earlier response.
    client = DelayedVisibilityClient("managed-token")
    visible = await client.get_branch("gpakoh", "gpt-browser-bridge", "hardening/runtime-deploy")
    assert visible["commit"]["id"] == SHA


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_sha",
    [None, "1" * 40],
    ids=["branch-absent", "old-tip"],
)
async def test_verified_commit_keeps_unknown_after_push_timeout_and_stale_reads(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_sha: str | None,
) -> None:
    state: dict[str, Any] = {"sha": initial_sha, "push_calls": 0, "reads": 0}

    class TimeoutBeforeWriteClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            state["reads"] += 1
            if state["sha"] is None:
                raise _missing_branch_error()
            return {"name": branch, "protected": False, "commit": {"id": state["sha"]}}

    def push(**_kwargs: Any) -> None:
        state["push_calls"] += 1
        raise managed_git.ManagedGitMutationError("managed Git push did not complete")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, TimeoutBeforeWriteClient, push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert state["push_calls"] == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    details = result["error"]["details"]
    assert details["mutation_started"] is True
    assert details["mutation_occurred"] is None
    assert details["reconciliation_attempts"] == 3
    assert details["bounded_reads_match_pre_push_state"] is True
    assert details["previous"] == {
        "present": initial_sha is not None,
        "head_sha": initial_sha,
    }
    assert "Do not retry" in result["error"]["hint"]
    assert state["reads"] == 4


@pytest.mark.asyncio
async def test_verified_commit_returns_unknown_when_remote_moves_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unexpected_sha = "2" * 40
    state: dict[str, Any] = {"sha": "1" * 40, "push_calls": 0}

    class UnexpectedHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": False, "commit": {"id": state["sha"]}}

    def push(**_kwargs: Any) -> None:
        state["push_calls"] += 1
        state["sha"] = unexpected_sha
        raise managed_git.ManagedGitMutationError("managed Git push did not complete")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, UnexpectedHeadClient, push
    )
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert state["push_calls"] == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["retryable"] is False
    details = result["error"]["details"]
    assert details["mutation_started"] is True
    assert details["mutation_occurred"] is None
    assert details["observed"] == {"present": True, "head_sha": unexpected_sha}
    assert details["reconciliation_attempts"] == 3
    assert "Do not retry" in result["error"]["hint"]


def test_trusted_staging_push_never_clones_or_uses_another_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    staging = tmp_path / "trusted-staging"
    staging.mkdir()
    calls: list[tuple[list[str], Path]] = []
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        calls.append((list(argv), cwd))
        assert cwd == staging
        assert argv[1] != "clone"
        if argv[1:3] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{SHA}\n", stderr="")
        if argv[1:3] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{SHA}\n", stderr="")
        assert argv[1:3] == ["push", "--porcelain"]
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    monkeypatch.setattr(managed_git.subprocess, "run", fake_run)
    managed_git.push_trusted_staging_sha(staging_root=staging, owner="gpakoh", repo="gpt-browser-bridge", destination_branch="hardening/runtime-deploy", expected_sha=SHA, username="gpakoh", token="x", git_base="https://git.example.test")
    assert len(calls) == 3


# ── push adapter: verifier receipt gates every remote mutation ─────


class _PushRegistry:
    def __init__(self, root: Path) -> None:
        self.root = root

    def project_info(self, project: str) -> dict[str, Any]:
        assert project == "gpt-browser-bridge-hardening"
        return {"root": str(self.root), "type": "repository"}


@pytest.mark.asyncio
async def test_adapter_rejects_naked_checks_verified_before_any_remote_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = tmp_path / "trusted-candidate-staging"
    staging.mkdir()
    naked = {"candidate_head_sha": SHA, "checks_verified": True}

    def remote_must_not_run() -> Any:
        raise AssertionError("Gitea client must not run before trusted verifier evidence")

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("push must never run with an untrusted receipt")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _PushRegistry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", remote_must_not_run)
    monkeypatch.setattr(
        remote,
        "validate_task_candidate_for_push",
        lambda **_kwargs: (naked, staging),
    )
    monkeypatch.setattr(remote, "push_trusted_staging_sha", must_not_push)

    async def inline_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(remote.asyncio, "to_thread", inline_to_thread)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CANDIDATE_RECEIPT_INVALID"
    assert "verifier evidence" in result["error"]["message"]
    assert result["error"]["details"] == {"mutation_occurred": False}


@pytest.mark.asyncio
async def test_adapter_rejects_legacy_receipt_before_any_remote_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = tmp_path / "trusted-candidate-staging"
    staging.mkdir()
    legacy = dict(_trusted_receipt(SHA))
    legacy.pop("verifier_receipt_schema_version", None)

    def remote_must_not_run() -> Any:
        raise AssertionError("Gitea client must not run before trusted verifier evidence")

    def must_not_push(**_kwargs: Any) -> None:
        raise AssertionError("push must never run with a legacy receipt")

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _PushRegistry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", remote_must_not_run)
    monkeypatch.setattr(
        remote,
        "validate_task_candidate_for_push",
        lambda **_kwargs: (legacy, staging),
    )
    monkeypatch.setattr(remote, "push_trusted_staging_sha", must_not_push)

    async def inline_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(remote.asyncio, "to_thread", inline_to_thread)
    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CANDIDATE_RECEIPT_INVALID"
    assert result["error"]["details"] == {"mutation_occurred": False}


@pytest.mark.asyncio
async def test_adapter_trusted_receipt_yields_derived_checks_verified_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pushed = {"done": False}
    staging = tmp_path / "trusted-candidate-staging"
    staging.mkdir()

    def push(**_kwargs: Any) -> None:
        pushed["done"] = True

    monkeypatch.setenv("GITEA_TOKEN", "managed-token")
    monkeypatch.setenv("GITEA_GIT_BASE", "https://git.example.test")
    monkeypatch.setattr(remote, "_server_workspace_registry", lambda: _PushRegistry(tmp_path))
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: _FakeGiteaClient)
    monkeypatch.setattr(
        remote,
        "validate_task_candidate_for_push",
        lambda **_kwargs: (_trusted_receipt(SHA), staging),
    )
    monkeypatch.setattr(remote, "push_trusted_staging_sha", push)

    result = await remote.gitea_push_local_ref(
        project="gpt-browser-bridge-hardening",
        task_id="candidate-task-123",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_sha=SHA,
    )

    assert pushed["done"] is True
    assert result["ok"] is True
    assert result["result"]["verified"] is True
    assert result["result"]["checks_verified"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [True, False])
@pytest.mark.parametrize("scenario", ["published", "unknown", "preflight"])
async def test_verified_push_terminal_audit_durability_is_independent_of_remote_effect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, durable: bool, scenario: str
) -> None:
    attempts: list[Any] = []
    best_effort: list[Any] = []
    pushes = 0

    class OutcomeClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch,
                "protected": False,
                "commit": {"id": SHA if pushes and scenario == "published" else "1" * 40},
            }

    class OutcomeAudit:
        def append_required(self, event: Any) -> None:
            attempts.append(event)
            if len(attempts) == 2 and not durable:
                raise remote.AuditWriteError("private fsync failure")

        def append(self, event: Any) -> None:
            best_effort.append(event)

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        assert len(attempts) == 1
        pushes += 1
        if scenario == "unknown":
            raise managed_git.ManagedGitMutationError("ambiguous transport")
        if scenario == "preflight":
            raise managed_git.ManagedGitError("local precondition")

    _install_verified_push_reconciliation_mocks(
        monkeypatch, tmp_path, OutcomeClient, push
    )
    monkeypatch.setattr(remote, "_get_gitea_audit_logger", OutcomeAudit)
    result = await remote.gitea_push_verified_commit(
        project="gpt-browser-bridge-hardening",
        owner="gpakoh",
        repo="gpt-browser-bridge",
        destination_branch="hardening/runtime-deploy",
        expected_base_sha="0" * 40,
        expected_head_sha=SHA,
        allowed_files="app/**",
        required_checks="pytest -q",
    )

    assert pushes == 1
    assert best_effort == []
    assert [event.event_type for event in attempts] == [
        "mcp.gitea_verified_push_intent", "mcp.gitea_verified_push_outcome",
    ]
    assert attempts[0].metadata["correlation_id"] == attempts[1].metadata["correlation_id"]
    assert attempts[1].metadata["outcome"] == {
        "published": "remote_exact_head_verified",
        "unknown": "remote_postcondition_unproven",
        "preflight": "local_pre_mutation_failure",
    }[scenario]
    if scenario == "published":
        assert result["ok"] is True
        details = result["result"]
        assert details["verified"] is True
        assert details["remote_observed_sha"] == SHA
    else:
        assert result["ok"] is False
        error = result["error"]
        details = error["details"]
        assert error["code"] == (
            "MUTATION_OUTCOME_UNKNOWN" if scenario == "unknown" else "GIT_PUSH_FAILED"
        )
        assert error["retryable"] is (scenario == "preflight")
        assert details["mutation_occurred"] is (None if scenario == "unknown" else False)
    assert details["audit_intent_id"] == attempts[0].metadata["correlation_id"]
    assert details["audit_outcome_persisted"] is durable
    assert "private fsync failure" not in str(result)


def _keyed_push_args() -> dict[str, Any]:
    return {
        "project": "gpt-browser-bridge-hardening",
        "owner": "gpakoh",
        "repo": "gpt-browser-bridge",
        "destination_branch": "hardening/runtime-deploy",
        "expected_base_sha": "0" * 40,
        "expected_head_sha": SHA,
        "allowed_files": "app/**",
        "required_checks": "pytest -q",
        "operation_key": "delivery-973-test",
    }


@pytest.mark.asyncio
async def test_keyed_verified_push_can_read_durable_receipt_without_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pushes = 0
    verifications = 0
    args = _keyed_push_args()

    class JournalClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch, "protected": False,
                "commit": {"id": SHA if pushes else "1" * 40},
            }

    def record() -> dict[str, Any]:
        files = list((tmp_path / "verified-push").glob("*.json"))
        assert len(files) == 1
        return json.loads(files[0].read_text(encoding="utf-8"))

    def verify(**_kwargs: Any) -> None:
        nonlocal verifications
        verifications += 1
        assert record()["phase"] == "started"

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        assert record()["phase"] == "dispatching"
        assert len(record()["audit_intent_id"]) == 32
        pushes += 1

    _install_verified_push_reconciliation_mocks(monkeypatch, tmp_path, JournalClient, push)
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify)
    first = await remote.gitea_push_verified_commit(**args)
    assert first["ok"] is True
    assert first["result"]["operation_receipt_persisted"] is True
    assert record()["phase"] == "terminal"
    assert "pytest -q" not in str(record())
    assert "caller-a" not in str(record())
    assert "managed-token" not in str(record())

    status = await remote.gitea_push_verified_commit(**args, receipt_only=True)
    assert status["ok"] is True
    assert status["result"]["state"] == "terminal"
    assert status["result"]["remote_observed_sha"] == SHA
    assert status["result"]["audit_outcome_persisted"] is True
    assert status["result"]["authorizes_mutation"] is False
    duplicate = await remote.gitea_push_verified_commit(**args)
    assert duplicate["error"]["code"] == "OPERATION_KEY_ALREADY_USED"
    assert duplicate["error"]["retryable"] is False
    assert pushes == verifications == 1

    conflict = await remote.gitea_push_verified_commit(
        **{**args, "required_checks": "pytest -q tests"}, receipt_only=True
    )
    assert conflict["error"]["code"] == "OPERATION_KEY_CONFLICT"
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-b")
    denied = await remote.gitea_push_verified_commit(**args, receipt_only=True)
    assert denied["error"]["code"] == "AUTH_ERROR"
    assert pushes == verifications == 1


@pytest.mark.asyncio
async def test_keyed_verified_push_missing_receipt_is_not_retry_authority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    result = await remote.gitea_push_verified_commit(**_keyed_push_args(), receipt_only=True)
    assert result["ok"] is True
    assert result["result"]["state"] == "not_found"
    assert result["result"]["authorizes_mutation"] is False
    assert not (tmp_path / "verified-push").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["started", "dispatching", "terminal"])
async def test_keyed_push_journal_write_failure_preserves_mutation_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    from app import gitea_verified_push_journal as journal

    pushes = 0
    checks = 0
    real_save = journal.save_receipt

    class JournalClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch, "protected": False,
                "commit": {"id": SHA if pushes else "1" * 40},
            }

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        pushes += 1

    def verify(**_kwargs: Any) -> None:
        nonlocal checks
        checks += 1

    def fail_save(path: Path, record: dict[str, Any]) -> None:
        if record["phase"] == phase:
            raise OSError("private journal filesystem failure")
        real_save(path, record)

    _install_verified_push_reconciliation_mocks(monkeypatch, tmp_path, JournalClient, push)
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify)
    monkeypatch.setattr(journal, "save_receipt", fail_save)
    result = await remote.gitea_push_verified_commit(**_keyed_push_args())
    assert "private journal filesystem failure" not in str(result)
    status = await remote.gitea_push_verified_commit(**_keyed_push_args(), receipt_only=True)
    assert status["result"]["replay_allowed"] is False
    if phase == "started":
        assert result["error"]["code"] == "RECEIPT_UNAVAILABLE"
        assert checks == pushes == 0
        assert status["result"]["state"] == "not_found"
    elif phase == "dispatching":
        assert result["error"]["code"] == "RECEIPT_UNAVAILABLE"
        assert result["error"]["details"]["mutation_started"] is False
        assert checks == 1 and pushes == 0
        assert status["result"]["state"] == "terminal"
        assert status["result"]["mutation_started"] is False
        assert status["result"]["audit_intent_id"] == result["error"]["details"]["audit_intent_id"]
    else:
        assert result["ok"] is True
        assert result["result"]["operation_receipt_persisted"] is False
        assert result["result"]["audit_outcome_persisted"] is True
        assert result["result"]["remote_observed_sha"] == SHA
        assert checks == pushes == 1
        assert status["result"]["state"] == "dispatching"
        duplicate = await remote.gitea_push_verified_commit(**_keyed_push_args())
        assert duplicate["error"]["code"] == "OPERATION_KEY_ALREADY_USED"
        assert checks == pushes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatching", [False, True])
async def test_keyed_push_busy_and_cancelled_receipt_never_replays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dispatching: bool
) -> None:
    import asyncio
    from collections.abc import Callable

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def hold(*_args: Any, before_dispatch: Callable[[str], None]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if dispatching:
            before_dispatch("a" * 32)
        entered.set()
        await release.wait()
        raise AssertionError("cancelled test invocation must not finish")

    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    monkeypatch.setattr(remote, "_gitea_push_verified_commit_impl", hold)
    task = asyncio.create_task(remote.gitea_push_verified_commit(**_keyed_push_args()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        expected_phase = "dispatching" if dispatching else "started"
        status = await remote.gitea_push_verified_commit(**_keyed_push_args(), receipt_only=True)
        assert status["result"]["state"] == expected_phase
        assert status["result"]["terminal_observation"] is False
        assert status["result"]["operation_lock_observation"] == {
            "state": "held", "scope": "local_exclusive_writer_lock_inode", "atomic_with_receipt": False,
        }
        busy = await remote.gitea_push_verified_commit(**_keyed_push_args())
        assert busy["error"]["code"] == "OPERATION_BUSY"
        assert busy["error"]["retryable"] is False
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    status = await remote.gitea_push_verified_commit(**_keyed_push_args(), receipt_only=True)
    if dispatching:
        assert status["result"]["state"] == "dispatching"
        assert status["result"]["operation_lock_observation"]["state"] == "not_held"
        assert status["result"]["terminal_observation"] is False
    else:
        assert status["result"]["state"] == "terminal"
        assert status["result"]["terminal_observation"] is True
        assert status["result"]["error_code"] == "CANCELLED_BEFORE_DISPATCH"
        assert status["result"]["mutation_started"] is False
        assert status["result"]["mutation_occurred"] is False
        assert status["result"]["audit_intent_id"] is None
        assert "operation_lock_observation" not in status["result"]
    assert status["result"]["authorizes_mutation"] is False
    assert status["result"]["current_remote_state_verified"] is False
    assert status["result"]["replay_allowed"] is False
    duplicate = await remote.gitea_push_verified_commit(**_keyed_push_args())
    assert duplicate["error"]["code"] == "OPERATION_KEY_ALREADY_USED"
    assert calls == 1


@pytest.mark.asyncio
async def test_keyed_push_unsafe_receipt_refused_without_running_verifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.gitea_workflow_dispatch import digest

    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    root = tmp_path / "verified-push"
    root.mkdir(mode=0o700)
    path = root / (digest(_keyed_push_args()["operation_key"]) + ".json")
    other = tmp_path / "unrelated"
    other.write_text("private file", encoding="utf-8")
    path.symlink_to(other)
    for receipt_only in (True, False):
        result = await remote.gitea_push_verified_commit(
            **_keyed_push_args(), receipt_only=receipt_only
        )
        assert result["error"]["code"] == "RECEIPT_UNAVAILABLE"
        assert result["error"]["retryable"] is False
        assert "private file" not in str(result)
        assert path.is_symlink()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diagnostic",
    [None, {"kind": "timeout"}, {"kind": "os_error"}, {"kind": "nonzero_exit", "exit_code": 128}],
)
async def test_keyed_push_unknown_terminal_receipt_is_not_success_or_retry_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, diagnostic: dict[str, Any] | None
) -> None:
    pushes = 0

    class OldHeadClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {"name": branch, "protected": False, "commit": {"id": "1" * 40}}

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        pushes += 1
        raise managed_git.ManagedGitMutationError("ambiguous transport", transport_failure=diagnostic)

    _install_verified_push_reconciliation_mocks(monkeypatch, tmp_path, OldHeadClient, push)
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    args = _keyed_push_args()
    result = await remote.gitea_push_verified_commit(**args)
    assert result["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert result["error"]["details"]["operation_receipt_persisted"] is True
    status = await remote.gitea_push_verified_commit(**args, receipt_only=True)
    view = status["result"]
    assert view["state"] == "terminal"
    assert view["ok"] is False
    assert view["error_code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert view["mutation_started"] is True
    assert view["mutation_occurred"] is None
    assert view["remote_observed_sha"] is None
    assert view["current_remote_state_verified"] is False
    assert view["replay_allowed"] is False
    assert view["authorizes_mutation"] is False
    assert view.get("transport_failure") == diagnostic
    assert result["error"]["details"].get("transport_failure") == diagnostic
    assert (await remote.gitea_push_verified_commit(**args))["error"]["code"] == (
        "OPERATION_KEY_ALREADY_USED"
    )
    assert pushes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["verification", "transport"])
async def test_keyed_push_worker_lifetime_survives_repeated_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    pushes = 0

    class JournalClient(_FakeGiteaClient):
        async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
            return {
                "name": branch,
                "protected": False,
                "commit": {"id": SHA if pushes else "1" * 40},
            }

    def block() -> None:
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(timeout=10), "test must release worker"
        finally:
            loop.call_soon_threadsafe(finished.set)

    def verify(**_kwargs: Any) -> None:
        if phase == "verification":
            block()

    def push(**_kwargs: Any) -> None:
        nonlocal pushes
        if phase == "transport":
            block()
        pushes += 1

    _install_verified_push_reconciliation_mocks(monkeypatch, tmp_path, JournalClient, push)
    monkeypatch.setenv("MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(remote, "_caller_fingerprint", lambda: "caller-a")
    monkeypatch.setattr(remote, "verify_workspace_via_docker", verify)
    args = _keyed_push_args()
    task = asyncio.create_task(remote.gitea_push_verified_commit(**args))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            view = (await remote.gitea_push_verified_commit(**args, receipt_only=True))["result"]
            assert not task.done()
            assert view["state"] == ("started" if phase == "verification" else "dispatching")
            assert view["operation_lock_observation"]["state"] == "held"
            busy = await remote.gitea_push_verified_commit(**args)
            assert busy["error"]["code"] == "OPERATION_BUSY"
        assert not finished.is_set()
        assert pushes == 0
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=5)
        if phase == "verification":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif not task.cancelled():
            result = await task
            assert result["ok"] is True
            assert result["result"]["outcome"] == "completed_after_ambiguous_response"

    view = (await remote.gitea_push_verified_commit(**args, receipt_only=True))["result"]
    assert view["state"] == "terminal"
    assert view["replay_allowed"] is False
    if phase == "verification":
        assert view["error_code"] == "CANCELLED_BEFORE_DISPATCH"
        assert view["mutation_started"] is False
        assert pushes == 0
    else:
        assert view["remote_observed_sha"] == SHA
        assert pushes == 1
    duplicate = await remote.gitea_push_verified_commit(**args)
    assert duplicate["error"]["code"] == "OPERATION_KEY_ALREADY_USED"
