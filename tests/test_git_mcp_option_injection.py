"""Regression tests: git_add/create-branch validation and MCP git_push boundary."""

from __future__ import annotations

import pytest
from mcp_client_tools import (
    git_add,
    git_create_branch,
    git_fetch_ref,
    git_push,
    git_refresh_branch_to_head,
    git_update_branch_by_merge,
)


class _LocalGitClient:
    def __init__(self, root):
        self.root = root
        self.commands: list[str] = []
        self.scripts: list[str] = []

    def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
        if script.startswith("python3 - <<'PY'") or "# MCP_GIT_REFRESH_FAST_FORWARD_V1" in script:
            import subprocess

            if "# MCP_GIT_REFRESH_FAST_FORWARD_V1" in script:
                self.scripts.append(script)
            completed = subprocess.run(
                ["sh"], cwd=self.root, input=script, text=True,
                capture_output=True, timeout=timeout_s, check=False,
            )
            return {
                "exit_code": completed.returncode,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
            }
        return {
            "exit_code": 0,
            "stdout": "available=1\nindex=1\nobjects=1\nrefs=1\nhead=1\nfetch_head=1\ntracking_refs=1\ndetached=0\n",
            "stderr": "",
        }

    def execute_project_command(self, project: str, command: str) -> dict:
        import subprocess

        self.commands.append(command)
        completed = subprocess.run(
            command,
            shell=True,
            cwd=self.root,
            text=True,
            capture_output=True,
            check=False,
        )
        return {
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }


def _git(root, *args: str) -> str:
    import subprocess

    completed = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    )
    return completed.stdout.strip()


def _init_merge_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "switch", "-c", "feature/update")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-m", "feature")
    feature_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "master")
    (repo / "master.txt").write_text("master\n", encoding="utf-8")
    _git(repo, "add", "master.txt")
    _git(repo, "commit", "-m", "master")
    return repo, feature_head


class _StubClient:
    def __init__(self):
        self.commands: list[str] = []

    def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
        return {
            "exit_code": 0,
            "stdout": "available=1\nindex=1\nobjects=1\nrefs=1\nhead=1\nfetch_head=1\ntracking_refs=1\ndetached=0\n",
            "stderr": "",
        }

    def execute_project_command(self, project: str, command: str) -> dict:
        self.commands.append(command)
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}


def test_git_push_rejects_option_injection_remote():
    client = _StubClient()
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_push(client, "proj", remote="--mirror")


def test_git_push_rejects_option_injection_branch():
    client = _StubClient()
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_push(client, "proj", remote="origin", branch="--delete main")


def test_git_push_rejects_refspec_colon():
    client = _StubClient()
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_push(client, "proj", remote="origin:main")


def test_git_push_well_formed():
    client = _StubClient()
    from unittest.mock import patch

    with patch("mcp_client_tools.git_push_control_plane", return_value={"ok": True}) as push:
        git_push(client, "proj", remote="origin", branch="feature/x")
    push.assert_called_once_with(project="proj", remote="origin", branch="feature/x")
    assert client.commands == []


def test_git_fetch_ref_rejects_option_or_refspec_injection():
    client = _StubClient()
    for value in ("--all", "origin:main", "has space"):
        with pytest.raises(ValueError, match="INVALID_INPUT"):
            git_fetch_ref(client, "proj", remote=value)
    assert client.commands == []


def test_git_refresh_branch_to_head_fast_forwards_clean_current_branch(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    (repo / "next.txt").write_text("next\n", encoding="utf-8")
    _git(repo, "add", "next.txt")
    _git(repo, "commit", "-m", "next")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", feature_head)
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client,
            "proj",
            branch="feature/update",
            expected_current_head=feature_head,
            target_head=target_head,
        )

    assert result["exit_code"] == 0
    assert result["previous_head"] == feature_head
    assert result["new_head"] == target_head
    assert result["clean"] is True
    assert _git(repo, "rev-parse", "HEAD") == target_head
    assert client.commands == []
    assert len(client.scripts) == 1
    assert "git merge --ff-only --no-edit" in client.scripts[0]


def test_git_refresh_branch_refuses_unwriteable_new_tracked_path_before_checkout(tmp_path):
    """Reproduce root-owned scripts/: old HEAD and index must not drift."""
    import os
    from unittest.mock import patch

    repo, old_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    scripts = repo / "scripts"
    scripts.mkdir()
    (scripts / "new_runner.py").write_text("print('new')\\n", encoding="utf-8")
    _git(repo, "add", "scripts/new_runner.py")
    _git(repo, "commit", "-m", "new deploy runner")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", old_head)
    scripts.mkdir(exist_ok=True)
    scripts.chmod(0o555)
    client = _LocalGitClient(repo)
    old_index = (repo / ".git" / "index").read_bytes()
    try:
        assert not os.access(scripts, os.W_OK)
        with patch("mcp_client_tools._resolve_project", return_value=repo):
            result = git_refresh_branch_to_head(
                client, "proj", "feature/update", old_head, target_head
            )
        assert result["ok"] is False
        assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED", result
        assert result["error"]["details"]["mutation_occurred"] is False
        assert result["error"]["details"]["blocked_paths"] == [
            {"path": "scripts/new_runner.py", "reason": "parent_not_writeable"}
        ]
        assert client.commands == []
        assert _git(repo, "rev-parse", "HEAD") == old_head
        assert (repo / ".git" / "index").read_bytes() == old_index
        assert _git(repo, "status", "--porcelain=v1") == ""
        assert not (scripts / "new_runner.py").exists()
    finally:
        scripts.chmod(0o755)

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        success = git_refresh_branch_to_head(
            client, "proj", "feature/update", old_head, target_head
        )
    assert success["exit_code"] == 0
    assert _git(repo, "rev-parse", "HEAD") == target_head
    assert _git(repo, "status", "--porcelain=v1") == ""


def test_git_refresh_refuses_unwriteable_deleted_tracked_path_before_checkout(tmp_path):
    """Deleting a tracked file needs its parent's write permission too."""
    import os
    from unittest.mock import patch

    repo, _ = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    scripts = repo / "scripts"
    scripts.mkdir()
    old_runner = scripts / "old_runner.py"
    old_runner.write_text("print('old')\\n", encoding="utf-8")
    _git(repo, "add", "scripts/old_runner.py")
    _git(repo, "commit", "-m", "old deploy runner")
    old_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "scripts/old_runner.py")
    _git(repo, "commit", "-m", "remove deploy runner")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", old_head)
    old_index = (repo / ".git" / "index").read_bytes()
    scripts.chmod(0o555)
    client = _LocalGitClient(repo)
    try:
        assert not os.access(scripts, os.W_OK)
        with patch("mcp_client_tools._resolve_project", return_value=repo):
            result = git_refresh_branch_to_head(
                client, "proj", "feature/update", old_head, target_head
            )
        assert result["ok"] is False
        assert result["error"]["code"] == "GIT_WRITE_CAPABILITY_BLOCKED", result
        assert result["error"]["details"]["blocked_paths"] == [
            {"path": "scripts/old_runner.py", "reason": "parent_not_writeable"}
        ]
        assert result["error"]["details"]["mutation_occurred"] is False
        assert client.commands == []
        assert _git(repo, "rev-parse", "HEAD") == old_head
        assert (repo / ".git" / "index").read_bytes() == old_index
        assert _git(repo, "status", "--porcelain=v1") == ""
        assert old_runner.read_text(encoding="utf-8") == "print('old')\\n"
    finally:
        scripts.chmod(0o755)


def test_git_refresh_branch_fails_closed_if_path_probe_unavailable(tmp_path):
    """A broken same-plane path probe never falls back to an unsafe reset."""
    from unittest.mock import patch

    repo, old_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")

    class _UnavailableProbeClient(_LocalGitClient):
        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            if script.startswith("python3 - <<'PY'"):
                return {"exit_code": 127, "stdout": "", "stderr": "python3: not found"}
            return super().execute_project_script(project, script, timeout_s)

    client = _UnavailableProbeClient(repo)
    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client, "proj", "feature/update", old_head, old_head
        )
    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_WRITE_PREFLIGHT_UNAVAILABLE"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert client.commands == []
    assert _git(repo, "rev-parse", "HEAD") == old_head


def test_git_refresh_refuses_concurrent_checkout_without_touching_other_branch(tmp_path):
    """A different current branch must never receive the reviewed fast-forward."""
    repo, previous_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    (repo / "target.txt").write_text("target\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "target")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", previous_head)
    _git(repo, "branch", "other-local")

    class _ConcurrentSwitchClient(_LocalGitClient):
        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            if "# MCP_GIT_REFRESH_FAST_FORWARD_V1" in script:
                _git(self.root, "switch", "other-local")
            return super().execute_project_script(project, script, timeout_s)

    client = _ConcurrentSwitchClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client, "proj", "feature/update", previous_head, target_head
        )

    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(repo, "branch", "--show-current") == "other-local"
    assert _git(repo, "rev-parse", "HEAD") == previous_head
    assert _git(repo, "rev-parse", "feature/update") == previous_head
    assert not (repo / "target.txt").exists()
    assert _git(repo, "status", "--porcelain=v1") == ""


def test_git_refresh_ff_only_cas_preserves_commit_arriving_after_preflight(tmp_path):
    """Git's ref compare-and-swap must reject a commit racing the final merge."""
    import os
    import shutil
    import subprocess
    from unittest.mock import patch

    repo, previous_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    (repo / "target.txt").write_text("published target\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "target")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", previous_head)

    real_git = shutil.which("git")
    assert real_git is not None
    wrapper_dir = tmp_path / "git-wrapper"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "merge" ]; then\n'
        "  printf 'concurrent local data\\n' > after-preflight.txt\n"
        f'  "{real_git}" add after-preflight.txt\n'
        f'  "{real_git}" commit -m "commit after refresh preflight"\n'
        "fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    class _CommitDuringMergeClient(_LocalGitClient):
        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            if "# MCP_GIT_REFRESH_FAST_FORWARD_V1" not in script:
                return super().execute_project_script(project, script, timeout_s)
            self.scripts.append(script)
            env = os.environ.copy()
            env["PATH"] = f"{wrapper_dir}:{env['PATH']}"
            completed = subprocess.run(
                ["sh"], cwd=self.root, input=script, text=True,
                capture_output=True, timeout=timeout_s, check=False, env=env,
            )
            return {
                "exit_code": completed.returncode,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
            }

    client = _CommitDuringMergeClient(repo)
    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client, "proj", "feature/update", previous_head, target_head
        )

    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    concurrent_head = _git(repo, "rev-parse", "HEAD")
    assert concurrent_head != previous_head
    assert _git(repo, "rev-parse", "feature/update") == concurrent_head
    assert (repo / "after-preflight.txt").read_text(encoding="utf-8") == "concurrent local data\n"
    assert not (repo / "target.txt").exists()
    assert _git(repo, "status", "--porcelain=v1") == ""
    assert len(client.scripts) == 1


def test_git_refresh_never_discards_concurrent_local_commit(tmp_path):
    """A commit written after preflight must remain reachable from this branch."""
    repo, previous_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    (repo / "target.txt").write_text("published target\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "target")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", previous_head)

    class _ConcurrentCommitClient(_LocalGitClient):
        concurrent_head: str | None = None

        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            if "# MCP_GIT_REFRESH_FAST_FORWARD_V1" in script:
                (self.root / "local-only.txt").write_text("critical local data\n", encoding="utf-8")
                _git(self.root, "add", "local-only.txt")
                _git(self.root, "commit", "-m", "concurrent local work")
                self.concurrent_head = _git(self.root, "rev-parse", "HEAD")
            return super().execute_project_script(project, script, timeout_s)

    client = _ConcurrentCommitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client, "proj", "feature/update", previous_head, target_head
        )

    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert len(client.scripts) == 1
    assert client.concurrent_head is not None
    assert _git(repo, "rev-parse", "HEAD") == client.concurrent_head
    assert (repo / "local-only.txt").read_text(encoding="utf-8") == "critical local data\n"
    assert not (repo / "target.txt").exists()
    assert _git(repo, "status", "--porcelain=v1") == ""


def test_git_refresh_branch_to_head_preserves_concurrent_tracked_edit(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    (repo / "feature.txt").write_text("target\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-m", "target")
    target_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "--hard", feature_head)

    class _ConcurrentEditClient(_LocalGitClient):
        def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
            if "# MCP_GIT_REFRESH_FAST_FORWARD_V1" in script:
                (self.root / "feature.txt").write_text("concurrent\n", encoding="utf-8")
            return super().execute_project_script(project, script, timeout_s)

    client = _ConcurrentEditClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client,
            "proj",
            branch="feature/update",
            expected_current_head=feature_head,
            target_head=target_head,
        )

    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(repo, "rev-parse", "HEAD") == feature_head
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "concurrent\n"
    assert client.commands == []
    assert len(client.scripts) == 1


def test_git_refresh_branch_to_head_rejects_non_fast_forward(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    master_head = _git(repo, "rev-parse", "master")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client,
            "proj",
            branch="feature/update",
            expected_current_head=feature_head,
            target_head=master_head,
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "GIT_NON_FAST_FORWARD"
    details = result["error"]["details"]
    assert details["common_ancestor_sha"] == _git(repo, "merge-base", feature_head, master_head)
    assert details["local_only_commits"] == 1
    assert details["target_only_commits"] == 1
    assert details["mutation_occurred"] is False
    assert client.commands == []
    assert _git(repo, "rev-parse", "HEAD") == feature_head


def test_git_refresh_divergence_fails_closed_when_diagnostics_unavailable(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    master_head = _git(repo, "rev-parse", "master")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    from mcp_client_tools import _local_git_output

    def missing_diagnostics(root, args):
        if args[0] == "rev-list" or (args[0] == "merge-base" and "--is-ancestor" not in args):
            return None
        return _local_git_output(root, args)

    with (
        patch("mcp_client_tools._resolve_project", return_value=repo),
        patch("mcp_client_tools._local_git_output", side_effect=missing_diagnostics),
    ):
        result = git_refresh_branch_to_head(
            client, "proj", "feature/update", feature_head, master_head
        )

    assert result["error"]["code"] == "GIT_NON_FAST_FORWARD"
    details = result["error"]["details"]
    assert details["common_ancestor_sha"] is None
    assert details["local_only_commits"] is None
    assert details["target_only_commits"] is None
    assert details["mutation_occurred"] is False
    assert client.commands == []
    assert _git(repo, "rev-parse", "HEAD") == feature_head


def test_git_refresh_branch_to_head_rejects_stale_expected_head(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    _git(repo, "switch", "feature/update")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_refresh_branch_to_head(
            client,
            "proj",
            branch="feature/update",
            expected_current_head="0" * 40,
            target_head=feature_head,
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert client.commands == []


def test_git_create_branch_well_formed():
    client = _StubClient()
    git_create_branch(client, "proj", branch="ai/fleet-hardening")
    assert client.commands == ["git switch -c ai/fleet-hardening"]


def test_git_create_branch_rejects_protected_names():
    client = _StubClient()
    for branch in ("main", "master"):
        with pytest.raises(ValueError, match="POLICY_DENIED"):
            git_create_branch(client, "proj", branch=branch)
    assert client.commands == []


def test_git_create_branch_rejects_option_or_refspec_injection():
    client = _StubClient()
    for branch in ("--orphan", "HEAD:feature"):
        with pytest.raises(ValueError, match="INVALID_INPUT"):
            git_create_branch(client, "proj", branch=branch)
    assert client.commands == []


def test_git_add_rejects_option_paths():
    client = _StubClient()
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_add(client, "proj", paths=["-A"])
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_add(client, "proj", paths=["--patch"])


def test_git_add_uses_separator():
    client = _StubClient()
    git_add(client, "proj", paths=["app/foo.py", "tests/"])
    assert client.commands == ["git add -- app/foo.py tests/"]


def test_git_add_empty_paths_rejected():
    client = _StubClient()
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        git_add(client, "proj", paths=[])


def test_git_update_branch_by_merge_merges_source_into_existing_branch(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_update_branch_by_merge(
            client,
            "proj",
            branch="feature/update",
            source_branch="master",
            expected_head=feature_head,
        )

    assert result["exit_code"] == 0
    assert result["branch"] == "feature/update"
    assert result["source_branch"] == "master"
    assert result["previous_head"] == feature_head
    assert _git(repo, "branch", "--show-current") == "feature/update"
    assert _git(repo, "merge-base", "--is-ancestor", "master", "HEAD") == ""
    assert client.commands == [
        "git switch feature/update",
        "git merge --no-ff --no-edit master",
        "git rev-parse HEAD",
    ]


def test_git_update_branch_by_merge_rejects_protected_target_before_commands():
    client = _StubClient()
    with pytest.raises(ValueError, match="POLICY_DENIED"):
        git_update_branch_by_merge(client, "proj", branch="master", source_branch="feature/x")
    assert client.commands == []


def test_git_update_branch_by_merge_rejects_option_or_refspec_injection():
    client = _StubClient()
    for value in ("--merge", "origin:master", "has space"):
        with pytest.raises(ValueError, match="INVALID_INPUT"):
            git_update_branch_by_merge(client, "proj", branch="feature/x", source_branch=value)
    assert client.commands == []


def test_git_update_branch_by_merge_rejects_expected_head_mismatch(tmp_path):
    repo, feature_head = _init_merge_repo(tmp_path)
    client = _LocalGitClient(repo)
    wrong_head = "0" * 40
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_update_branch_by_merge(
            client,
            "proj",
            branch="feature/update",
            source_branch="master",
            expected_head=wrong_head,
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["actual_head"] == feature_head
    assert client.commands == []


def test_git_update_branch_by_merge_rejects_dirty_worktree(tmp_path):
    repo, _feature_head = _init_merge_repo(tmp_path)
    (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_update_branch_by_merge(
            client,
            "proj",
            branch="feature/update",
            source_branch="master",
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert client.commands == []


def _init_conflict_repo(tmp_path, start_branch: str):
    """Build a repo where feature/update and master modified the same file.

    Returns (repo, feature_head, master_head) with the repo left on
    ``start_branch`` so the caller's original branch is predictable.
    """
    repo = tmp_path / "conflict-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "same.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "same.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "switch", "-c", "feature/update")
    (repo / "same.txt").write_text("feature\n", encoding="utf-8")
    _git(repo, "add", "same.txt")
    _git(repo, "commit", "-m", "feature change")
    feature_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "master")
    (repo / "same.txt").write_text("master\n", encoding="utf-8")
    _git(repo, "add", "same.txt")
    _git(repo, "commit", "-m", "master change")
    master_head = _git(repo, "rev-parse", "HEAD")
    if start_branch == "feature/update":
        _git(repo, "switch", start_branch)
    else:
        _git(repo, "switch", "-c", start_branch)
    return repo, feature_head, master_head


def test_git_update_branch_by_merge_conflict_recovers_to_target_branch(tmp_path):
    repo, feature_head, master_head = _init_conflict_repo(tmp_path, "feature/update")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_update_branch_by_merge(
            client,
            "proj",
            branch="feature/update",
            source_branch="master",
            expected_head=feature_head,
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "MERGE_CONFLICT"
    assert result["error"]["retryable"] is True
    details = result["error"]["details"]
    assert details["branch"] == "feature/update"
    assert details["source_branch"] == "master"
    assert details["previous_head"] == feature_head
    assert details["source_head"] == master_head
    assert details["original_branch"] == "feature/update"
    assert details["original_head"] == feature_head
    assert details["conflicted_paths"] == ["same.txt"]
    recovery = details["recovery"]
    assert recovery["merge_aborted"] is True
    assert recovery["restored_original_ref"] is True
    assert recovery["final_branch"] == "feature/update"
    assert recovery["final_head"] == feature_head
    assert recovery["final_status_entries"] == 0

    assert _git(repo, "branch", "--show-current") == "feature/update"
    assert _git(repo, "rev-parse", "HEAD") == feature_head
    assert _git(repo, "status", "--porcelain=v1") == ""
    assert _git(repo, "rev-parse", "master") == master_head


def test_git_update_branch_by_merge_conflict_recovers_to_original_branch(tmp_path):
    repo, feature_head, master_head = _init_conflict_repo(tmp_path, "staging")
    client = _LocalGitClient(repo)
    from unittest.mock import patch

    with patch("mcp_client_tools._resolve_project", return_value=repo):
        result = git_update_branch_by_merge(
            client,
            "proj",
            branch="feature/update",
            source_branch="master",
            expected_head=feature_head,
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "MERGE_CONFLICT"
    assert result["error"]["retryable"] is True
    details = result["error"]["details"]
    assert details["branch"] == "feature/update"
    assert details["source_branch"] == "master"
    assert details["previous_head"] == feature_head
    assert details["source_head"] == master_head
    assert details["original_branch"] == "staging"
    assert details["original_ref"] == "refs/heads/staging"
    assert details["original_head"] == master_head
    assert details["conflicted_paths"] == ["same.txt"]
    recovery = details["recovery"]
    assert recovery["merge_aborted"] is True
    assert recovery["restored_original_ref"] is True
    assert recovery["final_branch"] == "staging"
    assert recovery["final_head"] == master_head
    assert recovery["final_status_entries"] == 0

    assert _git(repo, "branch", "--show-current") == "staging"
    assert _git(repo, "rev-parse", "HEAD") == master_head
    assert _git(repo, "status", "--porcelain=v1") == ""
    assert _git(repo, "rev-parse", "feature/update") == feature_head
