"""Real Git regression coverage for guarded source-checkout sync (#1254)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import mcp_client_tools as tools
import pytest


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Feature branch checked out; local `main` absent; origin/main = main."""
    root = tmp_path / "git-project"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "tester@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "main")
    main = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", main)
    _git(root, "switch", "-c", "feature/review")
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feature")
    feature = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "-d", "refs/heads/main")
    return root, main, feature


class Client:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.scripts: list[str] = []
        self.before_switch = None
        self.fail_switch = False

    def execute_project_script(self, project: str, script: str, timeout_s: int = 30) -> dict:
        assert project == "demo"
        self.scripts.append(script)
        if "TARGET_BRANCH=" in script and "flock -n 9" in script:
            if self.before_switch is not None:
                self.before_switch()
            if self.fail_switch:
                return {"exit_code": 128, "stdout": "", "stderr": "fatal: rejected"}
        result = subprocess.run(
            ["sh"],
            input=script,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
        return {
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }


def _sync(client: Client, root: Path, *, branch="main", **overrides):
    state = tools._project_git_state(root)
    values = {
        "project": "demo",
        "remote": "origin",
        "branch": branch,
        "expected_remote_head": _git(root, "rev-parse", "refs/remotes/origin/main"),
        "expected_current_branch": state["branch"],
        "expected_current_head": state["head"],
        "expected_status_sha256": state["status_sha256"],
        "expected_index_sha256": state["index_sha256"],
    }
    values.update(overrides)
    return tools.git_sync_source_checkout(client, **values)


@pytest.fixture()
def synced(monkeypatch):
    def make(tmp_path: Path):
        root, main, feature = _repo(tmp_path)
        monkeypatch.setattr(tools, "_resolve_project", lambda _project: root)
        return root, main, feature

    return make


def _stub_fetch(monkeypatch, root: Path, main: str, *, fail_code: str | None = None):
    def fake_fetch(client, project, remote="origin", branch="main", expected_remote_head=None):
        assert (project, remote, branch) == ("demo", "origin", "main")
        assert expected_remote_head == main
        if fail_code:
            return {"ok": False, "error": {"code": fail_code, "retryable": False}}
        return {"ok": True, "outcome": "passed"}

    monkeypatch.setattr(tools, "git_fetch_ref", fake_fetch)


def test_missing_local_branch_restored_and_switched(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    client = Client(root)
    result = _sync(client, root)
    assert result["outcome"] == "passed", result
    assert result["new_head"] == main
    assert result["local_ref_restored"] is True
    assert result["mutation_occurred"] is True
    assert _git(root, "branch", "--show-current") == "main"
    assert _git(root, "rev-parse", "refs/heads/main") == main
    assert _git(root, "rev-parse", "refs/heads/feature/review") == feature
    assert _git(root, "rev-parse", "HEAD") == main
    assert _git(root, "status", "--porcelain=v1") == ""
    assert (root / "app.py").read_text(encoding="utf-8") == "value = 1\n"
    assert "RESTORE_LOCAL=1" in client.scripts[-1]


def test_existing_local_branch_at_target_switches_without_restore(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _git(root, "update-ref", "refs/heads/main", main)
    _stub_fetch(monkeypatch, root, main)
    result = _sync(Client(root), root)
    assert result["outcome"] == "passed", result
    assert result["local_ref_restored"] is False
    assert _git(root, "branch", "--show-current") == "main"
    assert _git(root, "rev-parse", "refs/heads/feature/review") == feature


def test_already_on_target_is_noop(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _git(root, "update-ref", "refs/heads/main", main)
    _git(root, "switch", "main")
    _stub_fetch(monkeypatch, root, main)
    client = Client(root)
    result = _sync(client, root)
    assert result["outcome"] == "passed" and result["already_current"]
    assert result["mutation_occurred"] is False
    assert client.scripts == []


def test_fetch_failure_is_fail_closed(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main, fail_code="HEAD_MISMATCH")
    result = _sync(Client(root), root)
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(root, "branch", "--show-current") == "feature/review"
    assert _git(root, "rev-parse", "HEAD") == feature


def test_tracking_ref_mismatch_is_fail_closed(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    _git(root, "update-ref", "refs/remotes/origin/main", feature)
    result = _sync(Client(root), root, expected_remote_head=main)
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(root, "branch", "--show-current") == "feature/review"


def test_existing_local_branch_at_other_commit_refused(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _git(root, "update-ref", "refs/heads/main", feature)
    _stub_fetch(monkeypatch, root, main)
    result = _sync(Client(root), root)
    assert result["error"]["code"] == "GIT_NON_FAST_FORWARD"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(root, "rev-parse", "refs/heads/main") == feature
    assert _git(root, "branch", "--show-current") == "feature/review"


def test_dirty_workspace_refused_without_discard(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    (root / "app.py").write_text("keep my work\n", encoding="utf-8")
    result = _sync(Client(root), root)
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert (root / "app.py").read_text(encoding="utf-8") == "keep my work\n"
    assert _git(root, "rev-parse", "HEAD") == feature


def test_stale_snapshot_rejected_before_fetch(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    called = []
    monkeypatch.setattr(
        tools,
        "git_fetch_ref",
        lambda *args, **kwargs: called.append(True) or {"ok": True},
    )
    result = _sync(Client(root), root, expected_index_sha256="a" * 64)
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert called == []


@pytest.mark.parametrize(
    "bad", ["--force", "main;touch", "refs/heads/main", "a..b", "x//y", "main.lock"]
)
def test_rejects_unsafe_names_without_mutation(synced, tmp_path, monkeypatch, bad):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        _sync(Client(root), root, branch=bad)
    assert _git(root, "rev-parse", "HEAD") == feature


def test_invalid_hash_rejected_locally(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        _sync(Client(root), root, expected_index_sha256="nope")
    assert _git(root, "rev-parse", "HEAD") == feature


def test_concurrent_edit_before_switch_is_retained(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    client = Client(root)
    client.before_switch = lambda: (root / "app.py").write_text(
        "concurrent edit\n", encoding="utf-8"
    )
    result = _sync(client, root)
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert (root / "app.py").read_text(encoding="utf-8") == "concurrent edit\n"
    assert _git(root, "rev-parse", "HEAD") == feature


def test_race_moved_tracking_ref_does_not_select_wrong_commit(synced, tmp_path, monkeypatch):
    root, main, feature = synced(tmp_path)
    _stub_fetch(monkeypatch, root, main)
    client = Client(root)
    client.before_switch = lambda: _git(root, "update-ref", "refs/remotes/origin/main", feature)
    result = _sync(client, root)
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["mutation_occurred"] is False
    assert _git(root, "rev-parse", "HEAD") == feature
