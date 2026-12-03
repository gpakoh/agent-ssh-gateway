"""Regression coverage for AO-004 Git metadata write-capability preflight."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest
from git_write_capabilities import probe_git_write_capabilities
from mcp_client_tools import (
    _git_runtime_permission_components,
    git_add,
    git_commit,
    git_create_branch,
    git_fetch_ref,
    git_update_branch_by_merge,
)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return completed.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    # Keep Git's automatic maintenance synchronous in this fixture.  Some CI
    # runners detach it after commit, leaving objects/maintenance.lock alive
    # just long enough for the pre-probe snapshot to observe it and the
    # post-probe snapshot to observe its disappearance.
    _git(repo, "config", "maintenance.autoDetach", "false")
    _git(repo, "config", "gc.autoDetach", "false")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "base")
    return repo


def _repo_metadata_snapshot(repo: Path) -> dict[str, object]:
    git_dir = repo / ".git"
    refs = {
        str(path.relative_to(git_dir)): path.read_bytes()
        for path in sorted((git_dir / "refs").rglob("*"))
        if path.is_file()
    }
    objects = tuple(
        sorted(
            str(path.relative_to(git_dir))
            for path in (git_dir / "objects").rglob("*")
            if path.is_file()
        )
    )
    index = git_dir / "index"
    return {
        "head": (git_dir / "HEAD").read_bytes(),
        "fetch_head": (git_dir / "FETCH_HEAD").read_bytes() if (git_dir / "FETCH_HEAD").exists() else None,
        "index_sha256": hashlib.sha256(index.read_bytes()).hexdigest(),
        "refs": refs,
        "objects": objects,
        "status": _git(repo, "status", "--porcelain=v1"),
        "commit": _git(repo, "rev-parse", "HEAD"),
    }


class _LocalScriptClient:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
        assert project == "demo"
        completed = subprocess.run(
            ["sh"],
            cwd=self.repo,
            input=script,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        return {
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }


def _probe_stdout(
    *,
    index: bool = True,
    objects: bool = True,
    refs: bool = True,
    head: bool = True,
    fetch_head: bool = True,
    tracking_refs: bool = True,
    detached: bool = False,
) -> str:
    return (
        "available=1\n"
        f"index={int(index)}\n"
        f"objects={int(objects)}\n"
        f"refs={int(refs)}\n"
        f"head={int(head)}\n"
        f"fetch_head={int(fetch_head)}\n"
        f"tracking_refs={int(tracking_refs)}\n"
        f"detached={int(detached)}\n"
    )


class _CapabilityClient:
    def __init__(self, probe_stdout: str, mutation_result: dict | None = None) -> None:
        self.probe_stdout = probe_stdout
        self.mutation_result = mutation_result or {"exit_code": 0, "stdout": "ok\n", "stderr": ""}
        self.probe_calls = 0
        self.scripts: list[str] = []
        self.commands: list[str] = []

    def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
        self.probe_calls += 1
        self.scripts.append(script)
        return {"exit_code": 0, "stdout": self.probe_stdout, "stderr": ""}

    def execute_project_command(self, project: str, command: str) -> dict:
        self.commands.append(command)
        return dict(self.mutation_result)


@pytest.mark.parametrize(
    ("relation", "expected_local", "expected_remote", "can_fast_forward"),
    [
        ("up_to_date", 0, 0, True),
        ("behind", 0, 1, True),
        ("ahead", 1, 0, False),
        ("diverged", 1, 1, False),
    ],
)
def test_cached_origin_alignment_uses_real_git_ancestry_without_mutating(
    tmp_path: Path, relation: str, expected_local: int,
    expected_remote: int, can_fast_forward: bool,
) -> None:
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    if relation in {"behind", "diverged"}:
        _git(repo, "switch", "-c", "remote-tip")
        (repo / "remote.txt").write_text("remote revision\n", encoding="utf-8")
        _git(repo, "add", "remote.txt")
        _git(repo, "commit", "-m", "remote revision")
        remote_head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "switch", "main")
    else:
        remote_head = base
    _git(repo, "update-ref", "refs/remotes/origin/main", remote_head)
    if relation in {"ahead", "diverged"}:
        (repo / "local.txt").write_text("local revision\n", encoding="utf-8")
        _git(repo, "add", "local.txt")
        _git(repo, "commit", "-m", "local revision")

    before = _repo_metadata_snapshot(repo)
    result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
    assert _repo_metadata_snapshot(repo) == before
    assert result["fully_writeable"] is True  # Permission != safe ref alignment.
    assert result["cached_origin_alignment"] == {
        "status": relation,
        "tracking_ref": "refs/remotes/origin/main",
        "local_only_commits": expected_local,
        "tracking_only_commits": expected_remote,
        "fast_forward_possible": can_fast_forward,
        "authoritative_remote": False,
    }


@pytest.mark.parametrize("detached", [False, True])
def test_cached_origin_alignment_missing_or_detached_is_unknown(
    tmp_path: Path, detached: bool,
) -> None:
    repo = _init_repo(tmp_path)
    if detached:
        _git(repo, "switch", "--detach")
    before = _repo_metadata_snapshot(repo)
    result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
    assert _repo_metadata_snapshot(repo) == before
    assert result["cached_origin_alignment"]["status"] == (
        "detached" if detached else "missing_tracking"
    )
    assert result["cached_origin_alignment"]["fast_forward_possible"] is None
    assert result["cached_origin_alignment"]["authoritative_remote"] is False


def test_malformed_or_legacy_alignment_does_not_fake_fast_forward() -> None:
    for suffix in [
        "",  # Older output: never infer safe fast-forward.
        "tracking_status=diverged\ntracking_branch=main\ntracking_local_only=no\ntracking_remote_only=2\n",
        "tracking_status=behind\ntracking_branch=main\ntracking_local_only=2\ntracking_remote_only=2\n",
    ]:
        client = _CapabilityClient(_probe_stdout() + suffix)
        result = probe_git_write_capabilities(client, "demo")
        assert result["fully_writeable"] is True
        assert result["cached_origin_alignment"]["status"] == "unavailable"
        assert result["cached_origin_alignment"]["fast_forward_possible"] is None


def test_probe_is_non_mutating_on_real_repository(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    before = _repo_metadata_snapshot(repo)

    result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")

    after = _repo_metadata_snapshot(repo)
    assert result["available"] is True
    assert result["fully_writeable"] is True
    assert result["blocked_components"] == []
    assert result["non_mutating"] is True
    assert result["execution_plane"] == "ssh_project"
    assert result["components"] == {
        "index": {"writeable": True},
        "objects": {"writeable": True},
        "refs": {"writeable": True},
        "head": {"writeable": True},
        "fetch_head": {"writeable": True},
        "tracking_refs": {"writeable": True},
    }
    assert after == before



@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod-based write denial")
def test_existing_unwriteable_fetch_head_is_reported_before_git_fetch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    fetch_head = repo / ".git" / "FETCH_HEAD"
    fetch_head.write_text("previous fetch evidence\n", encoding="utf-8")
    fetch_head.chmod(0o400)
    before = _repo_metadata_snapshot(repo)
    try:
        result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
        assert _repo_metadata_snapshot(repo) == before
    finally:
        fetch_head.chmod(0o600)
    assert result["available"] is True
    assert result["components"]["fetch_head"] == {"writeable": False}
    assert result["components"]["refs"] == {"writeable": True}
    assert result["blocked_components"] == ["fetch_head"]
    assert result["fully_writeable"] is False


def test_fetch_head_symlink_refused_without_mutating_repository(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    fetch_head = repo / ".git" / "FETCH_HEAD"
    fetch_head.symlink_to(repo / "file.txt")
    before = _repo_metadata_snapshot(repo)
    result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
    assert _repo_metadata_snapshot(repo) == before
    assert result["components"]["fetch_head"] == {"writeable": False}
    assert result["blocked_components"] == ["fetch_head"]


def test_git_fetch_preflight_blocks_unwriteable_fetch_head_before_remote_access() -> None:
    client = _CapabilityClient(_probe_stdout(fetch_head=False))
    result = git_fetch_ref(client, "demo", remote="origin", branch="main")
    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    assert result["error"]["details"]["required_components"] == ["objects", "refs", "fetch_head", "tracking_refs"]
    assert result["error"]["details"]["blocked_components"] == ["fetch_head"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []
    assert client.probe_calls == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod-based write denial")
@pytest.mark.parametrize("relative_path", [
    "refs/remotes/origin",
    "logs/refs/remotes/origin",
    "logs/refs/remotes/origin/main",
])
def test_tracking_ref_permissions_reported_without_mutation(tmp_path: Path, relative_path: str) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "update-ref", "--create-reflog", "refs/remotes/origin/main", "HEAD")
    target = repo / ".git" / relative_path
    mode = target.stat().st_mode & 0o777
    target.chmod(0o555 if target.is_dir() else 0o444)
    before = _repo_metadata_snapshot(repo)
    try:
        result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
        assert _repo_metadata_snapshot(repo) == before
    finally:
        target.chmod(mode)
    assert result["components"]["refs"]["writeable"] is True
    assert result["components"]["tracking_refs"]["writeable"] is False
    assert result["blocked_components"] == ["tracking_refs"]
    assert result["fully_writeable"] is False


def test_tracking_reflog_symlink_is_not_write_capability(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "update-ref", "--create-reflog", "refs/remotes/origin/main", "HEAD")
    log = repo / ".git/logs/refs/remotes/origin/main"
    log.unlink()
    log.symlink_to(repo / ".git/logs/HEAD")
    before = _repo_metadata_snapshot(repo)
    result = probe_git_write_capabilities(_LocalScriptClient(repo), "demo")
    assert _repo_metadata_snapshot(repo) == before
    assert result["components"]["tracking_refs"]["writeable"] is False
    assert result["fully_writeable"] is False


def test_fetch_checks_exact_requested_tracking_ref_before_remote_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "update-ref", "--create-reflog", "refs/remotes/upstream/feature/topic", "HEAD")
    log = repo / ".git/logs/refs/remotes/upstream/feature/topic"
    log.unlink()
    log.symlink_to(repo / ".git/logs/HEAD")
    before = _repo_metadata_snapshot(repo)
    monkeypatch.setattr(
        "mcp_client_tools.git_fetch_ref_control_plane",
        lambda **_kwargs: pytest.fail("fetch must not dispatch with blocked tracking ref"),
    )
    result = git_fetch_ref(_LocalScriptClient(repo), "demo", remote="upstream", branch="feature/topic")
    assert result["ok"] is False
    assert result["error"]["details"]["blocked_components"] == ["tracking_refs"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _repo_metadata_snapshot(repo) == before


def test_fetch_head_permission_drift_classified_without_host_path_leak() -> None:
    assert _git_runtime_permission_components(
        "fatal: cannot open '.git/FETCH_HEAD': Permission denied"
    ) == ["fetch_head"]

def test_git_create_branch_blocks_refs_before_any_git_mutation() -> None:
    client = _CapabilityClient(_probe_stdout(refs=False))

    result = git_create_branch(client, "demo", "feature/blocked")

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    details = result["error"]["details"]
    assert details["blocked_components"] == ["refs"]
    assert details["mutation_occurred"] is False
    assert client.commands == []
    assert client.probe_calls == 1
    assert "target_ref=refs/heads/feature/blocked" in client.scripts[0]


def test_git_add_blocks_objects_before_index_or_object_mutation() -> None:
    client = _CapabilityClient(_probe_stdout(objects=False))

    result = git_add(client, "demo", ["file.txt"])

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    assert result["error"]["details"]["blocked_components"] == ["objects"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []


def test_detached_commit_does_not_require_refs_when_index_objects_head_are_writeable() -> None:
    client = _CapabilityClient(_probe_stdout(refs=False, detached=True))

    result = git_commit(client, "demo", "detached commit")

    assert result["exit_code"] == 0
    assert client.probe_calls == 1
    assert len(client.commands) == 1
    assert "commit -m 'detached commit'" in client.commands[0]


def test_attached_commit_requires_refs_and_fails_before_mutation() -> None:
    client = _CapabilityClient(_probe_stdout(refs=False, detached=False))

    result = git_commit(client, "demo", "attached commit")

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    assert result["error"]["details"]["required_components"] == ["index", "objects", "refs"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.probe_calls == 1
    assert client.commands == []


def test_preflight_transport_failure_refuses_mutation() -> None:
    class Client:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            raise RuntimeError("transport unavailable")

        def execute_project_command(self, project: str, command: str) -> dict:
            self.commands.append(command)
            return {"exit_code": 0, "stdout": "unexpected", "stderr": ""}

    client = Client()
    result = git_add(client, "demo", ["file.txt"])

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_PREFLIGHT_UNAVAILABLE"
    assert result["error"]["retryable"] is True
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []


def test_permission_drift_after_green_preflight_is_typed_and_not_blindly_retryable() -> None:
    client = _CapabilityClient(
        _probe_stdout(),
        mutation_result={
            "exit_code": 128,
            "stdout": "",
            "stderr": "fatal: cannot lock ref 'refs/heads/feature/x': Permission denied",
        },
    )

    result = git_create_branch(client, "demo", "feature/x")

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    details = result["error"]["details"]
    assert details["blocked_components"] == ["refs"]
    assert details["mutation_occurred"] == "unknown"
    assert result["error"]["retryable"] is True
    assert "Do not blindly retry" in result["error"]["hint"]
    assert client.commands == ["git switch -c feature/x"]


def test_malformed_probe_output_fails_closed() -> None:
    client = _CapabilityClient("available=1\nindex=yes\n")

    result = git_add(client, "demo", ["file.txt"])

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_PREFLIGHT_UNAVAILABLE"
    assert result["error"]["details"]["preflight"]["reason"] == "malformed_probe_output"
    assert client.commands == []


def test_merge_update_blocks_before_first_git_mutation_when_refs_unwriteable(
    monkeypatch, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "switch", "-c", "feature/update")
    feature_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "main")
    client = _CapabilityClient(_probe_stdout(refs=False))
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda project: repo)

    result = git_update_branch_by_merge(
        client,
        "demo",
        branch="feature/update",
        source_branch="main",
        expected_head=feature_head,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED"
    assert result["error"]["details"]["blocked_components"] == ["refs"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []
    assert "target_ref=refs/heads/feature/update" in client.scripts[0]
    assert _git(repo, "branch", "--show-current") == "main"
    assert _git(repo, "rev-parse", "feature/update") == feature_head

@pytest.mark.parametrize(
    ("registered_type", "expected"),
    [
        ("fastapi", "CANONICAL_WRITE_PLANE_UNAVAILABLE"),
        ("candidate-clone", "GIT_WRITE_CAPABILITY_BLOCKED"),
        ("coordination-only", "GIT_WRITE_CAPABILITY_BLOCKED"),
        (None, "GIT_WRITE_CAPABILITY_BLOCKED"),
    ],
)
def test_canonical_write_plane_registry_classification(
    monkeypatch: pytest.MonkeyPatch, registered_type: str | None, expected: str
) -> None:
    from types import SimpleNamespace

    import mcp_client_tools as tools

    monkeypatch.setattr(
        "app.workspace.registry.get_registry",
        lambda: SimpleNamespace(project_info=lambda _name: {"type": registered_type}),
    )
    assert tools._git_write_plane_block_code("demo") == expected


def test_canonical_metadata_block_is_typed_without_executing_git(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "app.workspace.registry.get_registry",
        lambda: SimpleNamespace(project_info=lambda _name: {"type": "fastapi"}),
    )
    client = _CapabilityClient(_probe_stdout(refs=False))
    result = git_create_branch(client, "demo", "feature/blocked")
    assert result["error"]["code"] == "CANONICAL_WRITE_PLANE_UNAVAILABLE"
    assert "owner-controlled" in result["error"]["hint"]
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []


def test_canonical_refresh_blocked_worktree_is_typed_and_non_mutating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    import mcp_client_tools as tools

    repo = _init_repo(tmp_path)
    old_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-c", "future")
    (repo / "future.txt").write_text("future\\n", encoding="utf-8")
    _git(repo, "add", "future.txt")
    _git(repo, "commit", "-m", "future")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "main")
    before = _repo_metadata_snapshot(repo)
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _name: repo)
    monkeypatch.setattr(
        "app.workspace.registry.get_registry",
        lambda: SimpleNamespace(project_info=lambda _name: {"type": "fastapi"}),
    )
    monkeypatch.setattr(
        tools,
        "probe_git_refresh_worktree_paths",
        lambda *_a, **_kw: {
            "available": True,
            "checked_count": 1,
            "blocked_count": 1,
            "blocked_paths": [{"path": "future.txt", "reason": "parent_not_writeable"}],
        },
    )
    result = tools.git_refresh_branch_to_head(
        _LocalScriptClient(repo), "demo", "main", old_head, target_head
    )
    assert result["error"]["code"] == "CANONICAL_WRITE_PLANE_UNAVAILABLE"
    assert result["error"]["details"]["blocked_paths"][0]["path"] == "future.txt"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _repo_metadata_snapshot(repo) == before
