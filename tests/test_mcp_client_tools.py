"""Tests for ChatGPT-safe MCP tool profile."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from examples.mcp_server.tool_modes import TOOL_NAMES_BY_MODE, should_register_tool

EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "mcp_server"


def import_example_module(monkeypatch: pytest.MonkeyPatch, module_name: str):
    monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
    # Keep the pre-existing module object around so monkeypatch can restore
    # it at teardown; a bare pop() would leave the reloaded copy in
    # sys.modules and break import identity for later tests.
    old = sys.modules.get(module_name)
    monkeypatch.setitem(sys.modules, module_name, old)
    sys.modules.pop(module_name, None)
    return importlib.import_module(module_name)


class TestChatgptModeVisibility:
    def test_excludes_generic_execute(self):
        assert not should_register_tool("execute_restricted", "mcp_client")

    def test_includes_health(self):
        assert should_register_tool("health", "mcp_client")

    def test_includes_session_health(self):
        assert should_register_tool("session_health", "mcp_client")

    def test_includes_git_write_capabilities(self):
        assert should_register_tool("git_write_capabilities", "mcp_client")

    def test_includes_git_status(self):
        assert should_register_tool("git_status", "mcp_client")

    def test_includes_recent_commits(self):
        assert should_register_tool("recent_commits", "mcp_client")

    def test_includes_git_diff_stat(self):
        assert should_register_tool("git_diff_stat", "mcp_client")

    def test_includes_show_changes(self):
        assert should_register_tool("show_changes", "mcp_client")

    def test_includes_run_tests(self):
        assert should_register_tool("run_tests", "mcp_client")

    def test_includes_run_lint(self):
        assert should_register_tool("run_lint", "mcp_client")

    def test_includes_run_compileall(self):
        assert should_register_tool("run_compileall", "mcp_client")

    def test_includes_working_directory(self):
        assert should_register_tool("working_directory", "mcp_client")

    def test_includes_handoff_tools(self):
        assert should_register_tool("read_handoff", "mcp_client")
        assert should_register_tool("write_handoff_plan", "mcp_client")
        assert should_register_tool("show_handoff_status", "mcp_client")

    def test_includes_jobs(self):
        assert should_register_tool("job_status", "mcp_client")
        assert should_register_tool("job_result", "mcp_client")
        assert should_register_tool("wait_job", "mcp_client")

    def test_includes_read_file(self):
        assert should_register_tool("read_file", "mcp_client")

    def test_includes_repo_status(self):
        assert should_register_tool("repo_status", "mcp_client")

    def test_excludes_list_sessions(self):
        assert not should_register_tool("list_sessions", "mcp_client")

    def test_excludes_self_test(self):
        assert not should_register_tool("self_test", "mcp_client")

    def test_mcp_client_is_known_mode(self):
        assert "mcp_client" in TOOL_NAMES_BY_MODE


class _FakeClient:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def execute_restricted(self, command: str, session_id: str | None = None) -> dict:
        self.commands.append(command)
        return {"job_id": f"job-{len(self.commands)}"}

    def wait_job(self, job_id: str, **kwargs) -> dict:
        return {
            "job_id": job_id,
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
        }


class TestWorkingDirectoryNoHostPaths:
    """T2.3: working_directory must not return absolute host paths."""

    @pytest.fixture(autouse=True)
    def _registry(self, tmp_path):
        """The tool resolves the project through the workspace registry; on
        CI the real /media/1TB/Python root does not exist, so load a local
        registry containing web-ssh-gateway (audit T31 #13 regression)."""
        import app.workspace.registry as registry_module
        from app.workspace.registry import WorkspaceRegistry, reset_registry

        project_root = tmp_path / "web-ssh-gateway"
        project_root.mkdir()
        yaml_path = tmp_path / "projects.yaml"
        yaml_path.write_text(
            f"""
registry_root: {tmp_path}
projects:
  web-ssh-gateway:
    root: web-ssh-gateway
    type: fastapi
    description: test project
    tags: []
"""
        )
        reset_registry()
        registry_module.set_registry(WorkspaceRegistry.load(yaml_path), yaml_path)
        yield
        reset_registry()

    def test_returns_project_relative_dot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        result = mod.working_directory(_FakeClient(), "web-ssh-gateway")
        assert result["stdout"] == "."
        assert result["exit_code"] == 0
        assert result["outcome"] == "passed"

    def test_never_shells_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        called: list[str] = []

        class _Probe:
            def execute_project_command(self, project: str, command: str) -> dict:
                called.append(command)
                return {"exit_code": 0, "stdout": "/media/1TB/Python/web-ssh-gateway\n"}

        result = mod.working_directory(_Probe(), "web-ssh-gateway")
        assert result["stdout"] == "."
        assert called == []


class TestReadFileErrorCodes:
    """T25: read_file must distinguish a missing file (FILE_NOT_FOUND)
    from a policy denial (POLICY_DENIED) and preserve the secret-path
    and read-error codes instead of degrading them to INTERNAL_ERROR."""

    def test_read_file_missing_returns_file_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        def _raise_missing(*args, **kwargs):
            from app.workspace.policy import FileNotFoundInWorkspaceError

            raise FileNotFoundInWorkspaceError("File not found: nope.txt")

        monkeypatch.setattr(
            "app.workspace.files.project_file_read", _raise_missing
        )
        result = mod.read_file(_FakeClient(), "web-ssh-gateway", "nope.txt")
        assert result["error"]["code"] == "FILE_NOT_FOUND"

    def test_read_file_hidden_path_preserves_secret_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        def _raise_hidden(*args, **kwargs):
            from app.workspace.policy import HiddenPathError

            raise HiddenPathError("Denied: .env.local")

        monkeypatch.setattr(
            "app.workspace.files.project_file_read", _raise_hidden
        )
        result = mod.read_file(_FakeClient(), "web-ssh-gateway", ".env.local")
        assert result["error"]["code"] == "SECRET_PATH_DENIED"

    def test_read_file_generic_failure_preserves_read_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        def _raise_boom(*args, **kwargs):
            raise OSError("disk exploded")

        monkeypatch.setattr(
            "app.workspace.files.project_file_read", _raise_boom
        )
        result = mod.read_file(_FakeClient(), "web-ssh-gateway", "main.py")
        assert result["error"]["code"] == "FILE_READ_ERROR"


class TestReadFileBracketedFrameworkPaths:
    """read_file must accept legitimate framework dynamic-route filenames such
    as ``src/pages/[slug].astro``, while absolute paths, traversal/root escape
    and shell metacharacters stay rejected."""

    @pytest.fixture(autouse=True)
    def _registry(self, tmp_path: Path):
        import app.workspace.registry as registry_module
        from app.workspace.registry import WorkspaceRegistry, reset_registry

        project_root = tmp_path / "web-ssh-gateway"
        page = project_root / "src" / "pages" / "[slug].astro"
        page.parent.mkdir(parents=True)
        page.write_text("---\nlayout: base\n---\n<h1>post</h1>\n", encoding="utf-8")
        yaml_path = tmp_path / "projects.yaml"
        yaml_path.write_text(
            f"""
registry_root: {tmp_path}
projects:
  web-ssh-gateway:
    root: web-ssh-gateway
    type: fastapi
    description: test project
    tags: []
""",
            encoding="utf-8",
        )
        reset_registry()
        registry_module.set_registry(WorkspaceRegistry.load(yaml_path), yaml_path)
        yield
        reset_registry()

    def test_bracketed_dynamic_route_path_is_readable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        result = mod.read_file(
            _FakeClient(), "web-ssh-gateway", "src/pages/[slug].astro"
        )

        assert result["ok"] is True
        assert result["result"]["path"] == "src/pages/[slug].astro"
        assert "<h1>post</h1>" in result["result"]["content"]

    def test_traversal_component_still_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        with pytest.raises(ValueError, match="path traversal not allowed"):
            mod.read_file(
                _FakeClient(), "web-ssh-gateway", "src/pages/../[slug].astro"
            )

    def test_leading_parent_escape_still_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        with pytest.raises(ValueError, match="path traversal not allowed"):
            mod.read_file(_FakeClient(), "web-ssh-gateway", "../[slug].astro")

    def test_absolute_path_still_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        with pytest.raises(ValueError, match="absolute path not allowed"):
            mod.read_file(
                _FakeClient(), "web-ssh-gateway", "/var/www/src/[slug].astro"
            )

    def test_shell_metacharacters_still_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        with pytest.raises(ValueError, match="invalid characters in path"):
            mod.read_file(_FakeClient(), "web-ssh-gateway", "src/pages/$(id).astro")


class TestShowChangesErrorEnvelope:
    """show_changes must surface git diagnostics when both calls fail."""

    def test_both_fail_returns_error_envelope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        failed = {"exit_code": 128, "stdout": "fatal: not a git repository", "stderr": ""}

        monkeypatch.setattr(mod, "git_status", lambda client, project: failed)
        monkeypatch.setattr(mod, "git_diff_stat", lambda client, project: failed)

        result = mod.show_changes(_FakeClient(), "demo")
        assert result["ok"] is False
        assert result["error"]["code"] == "CHECK_FAILED"
        assert result["error"]["details"]["git_status"]["stdout"] == (
            "fatal: not a git repository"
        )

    def test_single_failure_still_reports_ok_with_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        ok = {"exit_code": 0, "stdout": " M main.py", "stderr": ""}
        failed = {"exit_code": 128, "stdout": "fatal: not a git repository", "stderr": ""}

        monkeypatch.setattr(mod, "git_status", lambda client, project: ok)
        monkeypatch.setattr(mod, "git_diff_stat", lambda client, project: failed)

        result = mod.show_changes(_FakeClient(), "demo")
        assert "ok" not in result
        assert result["git_status"]["exit_code"] == 0


class TestReadHandoffErrorDistinction:
    """read_handoff must not mask real errors as '(no handoff plan)'."""

    def test_missing_plan_reports_no_handoff(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
        mod = importlib.import_module("mcp_client_tools")
        monkeypatch.setattr(mod, "_resolve_project", lambda _project: tmp_path)
        (tmp_path / ".ai-bridge").mkdir()

        result = mod.read_handoff(_FakeClient(), "demo")
        assert result["exit_code"] == 0
        assert result["stdout"] == "(no handoff plan)"
        assert result["handoff_read"]["state"] == "absent"

    def test_permission_error_is_not_masked(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
        mod = importlib.import_module("mcp_client_tools")
        monkeypatch.setattr(mod, "_resolve_project", lambda _project: tmp_path)
        (tmp_path / ".ai-bridge").mkdir()
        original_stat = mod.os.stat

        def denied(path, *args, **kwargs):
            if path == "current-plan.md":
                raise PermissionError("Permission denied")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(mod.os, "stat", denied)
        result = mod.read_handoff(_FakeClient(), "demo")
        assert result["exit_code"] == 1
        assert result["handoff_read"]["state"] == "unavailable"
        assert result["stderr"] == "Handoff read: unavailable"
        assert result["stdout"] == ""


class TestProjectAwareHandoffWrite:
    class _NoSshClient:
        def __getattr__(self, name: str):
            raise AssertionError(f"handoff write must not use SSH client method {name}")

    @staticmethod
    def _registry(tmp_path: Path):
        from app.workspace.policy import ALL_SCOPES
        from app.workspace.registry import WorkspaceRegistry

        project_root = tmp_path / "host-project"
        project_root.mkdir()
        registry_path = tmp_path / "projects.yaml"
        registry_path.write_text(
            f"""registry_root: {tmp_path}\nprojects:\n  demo:\n    root: host-project\n""",
            encoding="utf-8",
        )
        return (
            WorkspaceRegistry.load(
                registry_path,
                granted_scopes=ALL_SCOPES,
            ),
            project_root,
        )

    @staticmethod
    def _enable_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
        from app.config import settings

        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
        monkeypatch.setattr(settings, "workspace_readonly", False)

    def test_fresh_project_writes_host_workspace_without_ssh(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Fix the host workspace",
            registry=registry,
        )

        plan_path = project_root / ".ai-bridge" / "current-plan.md"
        assert result["outcome"] == "passed"
        assert result["exit_code"] == 0
        assert "Fix the host workspace" in plan_path.read_text(encoding="utf-8")

    def test_direct_caller_without_write_registry_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import app.workspace.registry as registry_module
        from app.workspace.registry import WorkspaceRegistry

        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        write_registry, project_root = self._registry(tmp_path)
        registry_path = tmp_path / "projects.yaml"
        read_registry = WorkspaceRegistry.load(registry_path)
        monkeypatch.setattr(registry_module, "_registry", read_registry)

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Must not gain write scope",
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"
        assert not (project_root / ".ai-bridge").exists()
        assert write_registry is not read_registry

    def test_existing_handoff_directory_is_reused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)
        (project_root / ".ai-bridge").mkdir()

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Reuse coordination directory",
            registry=registry,
        )

        assert result["exit_code"] == 0
        assert (project_root / ".ai-bridge" / "current-plan.md").is_file()

    def test_symlinked_handoff_directory_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (project_root / ".ai-bridge").symlink_to(outside, target_is_directory=True)

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Must not escape",
            registry=registry,
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"
        assert str(tmp_path) not in result["error"]["message"]
        assert not (outside / "current-plan.md").exists()

    def test_regular_file_at_handoff_directory_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)
        (project_root / ".ai-bridge").write_text("not a directory", encoding="utf-8")

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Must fail closed",
            registry=registry,
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"
        assert str(tmp_path) not in result["error"]["message"]

    def test_non_writeable_project_root_fails_before_handoff_dir_creation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)
        monkeypatch.setattr(mod.os, "access", lambda path, mode: False)

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Must route away from read-only root",
            registry=registry,
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_NOT_WRITEABLE"
        assert result["error"]["details"]["required_write_plane"] == "writeable_candidate_clone"
        assert result["error"]["details"]["mutation_occurred"] is False
        assert not (project_root / ".ai-bridge").exists()
        assert str(tmp_path) not in result["error"]["message"]

    def test_permission_oserror_is_typed_as_non_writeable_workspace(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._enable_handoff(monkeypatch)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)
        monkeypatch.setattr(mod.os, "access", lambda path, mode: True)

        def _raise_rofs(*args, **kwargs):
            raise OSError(mod.errno.EROFS, "Read-only file system")

        monkeypatch.setattr("app.workspace.edit.project_file_write", _raise_rofs)

        result = mod.write_handoff_plan(
            self._NoSshClient(),
            "demo",
            "Must classify OS permission failure",
            registry=registry,
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_NOT_WRITEABLE"
        assert result["error"]["details"]["mutation_occurred"] is False
        assert (project_root / ".ai-bridge").is_dir()
        assert str(tmp_path) not in result["error"]["message"]

    def test_workspace_readonly_blocks_before_mutation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from write_modes import WritePermissionError

        from app.config import settings

        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
        monkeypatch.setattr(settings, "workspace_readonly", True)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)

        with pytest.raises(WritePermissionError, match="read-only"):
            mod.write_handoff_plan(
                self._NoSshClient(),
                "demo",
                "Blocked write",
                registry=registry,
            )

        assert not (project_root / ".ai-bridge").exists()

    def test_write_mode_off_blocks_before_mutation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from write_modes import WritePermissionError

        from app.config import settings

        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "off")
        monkeypatch.setattr(settings, "workspace_readonly", False)
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        registry, project_root = self._registry(tmp_path)

        with pytest.raises(WritePermissionError):
            mod.write_handoff_plan(
                self._NoSshClient(),
                "demo",
                "Blocked by mode",
                registry=registry,
            )

        assert not (project_root / ".ai-bridge").exists()


class TestProjectCommandCwdMetadata:
    def test_run_project_command_reports_project_relative_cwd(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")

        class Client:
            def execute_project_command(self, project: str, command: str) -> dict[str, object]:
                assert project == "demo"
                assert command == "git status --short"
                return {"exit_code": 0, "stdout": "ok\n", "stderr": "", "duration": 0.01}

        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.run_project_command(Client(), "demo", "git status --short")

        assert result["cwd"] == "."
        assert "/" not in result["cwd"]


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return completed.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class TestProjectGitStateGuards:
    def test_info_exposes_git_state_snapshot_without_host_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        state = result["workspace"]["git_state"]
        assert state["available"] is True
        assert state["branch"] == "main"
        assert state["head"] == head
        assert state["dirty"] is False
        assert state["status_sha256"] == mod.hashlib.sha256(b"").hexdigest()
        index_bytes = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        ).stdout
        assert state["index_sha256"] == mod.hashlib.sha256(index_bytes).hexdigest()
        assert str(tmp_path) not in str(state)

    @pytest.mark.parametrize(("tracked", "untracked"), [(0, 0), (0, 2), (1, 0), (1, 2)])
    def test_info_distinguishes_tracked_and_untracked_status_entries(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tracked: int, untracked: int,
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        if tracked:
            (tmp_path / "README.md").write_text("modified\n", encoding="utf-8")
        if untracked:
            (tmp_path / ".ai-bridge").mkdir()
            (tmp_path / ".ai-bridge/current-plan.md").write_text("plan\n", encoding="utf-8")
            (tmp_path / "uv.lock").write_text("untracked\n", encoding="utf-8")
        raw_status = subprocess.run(
            ["git", "status", "--porcelain=v1"], cwd=tmp_path,
            capture_output=True, check=True,
        ).stdout
        state = mod.info(None, "demo")["workspace"]["git_state"]
        assert state["head"] == head
        assert state["dirty"] is bool(tracked or untracked)
        assert state["status_entries"] == tracked + untracked
        assert state["tracked_status_entries"] == tracked
        assert state["untracked_status_entries"] == untracked
        assert state["status_sha256"] == mod.hashlib.sha256(raw_status).hexdigest()

    def test_status_breakdown_counts_staged_rename_and_quoted_path_once(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        _init_git_repo(tmp_path)
        _git(tmp_path, "mv", "README.md", "renamed.md")
        (tmp_path / "odd\nname").write_text("untracked", encoding="utf-8")
        state = mod._project_git_state(tmp_path)
        assert state["dirty"] is True
        assert state["tracked_status_entries"] == 1
        assert state["untracked_status_entries"] == 1
        assert state["status_entries"] == 2

    def test_index_lease_hashes_raw_nul_delimited_path_bytes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        unusual_name = "odd\r\nname.txt"
        (tmp_path / unusual_name).write_text("path bytes matter\n", encoding="utf-8")
        _git(tmp_path, "add", "--", unusual_name)

        raw_index = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        ).stdout
        state = mod._project_git_state(tmp_path)

        assert b"odd\r\nname.txt\0" in raw_index
        assert state["index_sha256"] == mod.hashlib.sha256(raw_index).hexdigest()

    def test_info_git_state_uses_scoped_safe_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            args = list(argv[3:])
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return subprocess.CompletedProcess(argv, 0, stdout="main\n", stderr="")
            if args == ["rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(argv, 0, stdout=f"{'a' * 40}\n", stderr="")
            if args == ["status", "--porcelain=v1"]:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if args == ["ls-files", "--stage", "-z"]:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=f"100644 {'b' * 40} 0\tREADME.md\0".encode(),
                    stderr=b"",
                )
            raise AssertionError(f"unexpected git argv: {argv!r}")

        monkeypatch.setattr(mod.subprocess, "run", fake_run)

        result = mod.info(None, "demo")

        state = result["workspace"]["git_state"]
        assert state["available"] is True
        assert state["head"] == "a" * 40
        assert calls
        assert all(call[:3] == ["git", "-c", f"safe.directory={tmp_path}"] for call in calls)
        assert not any("safe.directory=*" in part for call in calls for part in call)

    def test_guarded_git_commit_rejects_branch_head_or_status_drift(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        class Client:
            def execute_project_command(self, project: str, command: str) -> dict[str, object]:
                raise AssertionError("commit must not run after guard mismatch")

        result = mod.git_commit(
            Client(),
            "demo",
            "should not commit",
            expected_branch="other",
            expected_head="0" * 40,
            expected_status_sha256="f" * 64,
            expected_index_sha256="e" * 64,
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        fields = {item["field"] for item in result["error"]["details"]["mismatches"]}
        assert fields == {"branch", "head", "status_sha256", "index_sha256"}

    def test_guarded_git_commit_runs_when_snapshot_matches(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        readme = tmp_path / "README.md"
        readme.write_text("reviewed staged bytes\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        reviewed = mod._project_git_state(tmp_path)

        class Client:
            def __init__(self) -> None:
                self.commands: list[str] = []

            def execute_project_script(
                self, project: str, script: str, timeout_s: int = 30
            ) -> dict[str, object]:
                if "MCP_GIT_GUARD" not in script:
                    return {
                        "exit_code": 0,
                        "stdout": "available=1\nindex=1\nobjects=1\nrefs=1\nhead=1\nfetch_head=1\ntracking_refs=1\ndetached=0\n",
                        "stderr": "",
                    }
                completed = subprocess.run(
                    ["sh"],
                    cwd=tmp_path,
                    input=script,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                )
                return {
                    "exit_code": completed.returncode,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }

            def execute_project_command(
                self, project: str, command: str
            ) -> dict[str, object]:
                self.commands.append(command)
                raise AssertionError("guarded commit must stay inside the critical-section script")

        client = Client()
        result = mod.git_commit(
            client,
            "demo",
            "commit after guard",
            expected_branch="main",
            expected_head=head,
            expected_status_sha256=reviewed["status_sha256"],
            expected_index_sha256=reviewed["index_sha256"],
        )

        assert result["exit_code"] == 0
        assert _git(tmp_path, "rev-parse", "HEAD") != head
        assert _git(tmp_path, "show", "HEAD:README.md") == "reviewed staged bytes"
        assert _git(tmp_path, "diff", "--cached") == ""
        assert client.commands == []

    def test_guarded_git_commit_requires_content_bound_index_lease(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        state = mod._project_git_state(tmp_path)

        class Client:
            def execute_project_command(self, project: str, command: str) -> dict[str, object]:
                raise AssertionError("commit must not run without an index lease")

        result = mod.git_commit(
            Client(),
            "demo",
            "missing content lease",
            expected_branch="main",
            expected_head=head,
            expected_status_sha256=state["status_sha256"],
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["error"]["details"]["mutation_occurred"] is False
        assert _git(tmp_path, "rev-parse", "HEAD") == head

    def test_staged_blob_drift_with_same_porcelain_status_is_rejected_without_mutation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        readme = tmp_path / "README.md"
        readme.write_text("reviewed staged bytes\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        reviewed = mod._project_git_state(tmp_path)

        readme.write_text("different staged bytes\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        current = mod._project_git_state(tmp_path)

        assert reviewed["status_sha256"] == current["status_sha256"]
        assert reviewed["index_sha256"] != current["index_sha256"]

        class Client:
            def execute_project_command(self, project: str, command: str) -> dict[str, object]:
                raise AssertionError("commit must not run after staged-byte lease drift")

        result = mod.git_commit(
            Client(),
            "demo",
            "must reject stale staged bytes",
            expected_branch="main",
            expected_head=head,
            expected_status_sha256=reviewed["status_sha256"],
            expected_index_sha256=reviewed["index_sha256"],
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert [item["field"] for item in result["error"]["details"]["mismatches"]] == [
            "index_sha256"
        ]
        assert _git(tmp_path, "rev-parse", "HEAD") == head
        assert "different staged bytes" in _git(tmp_path, "diff", "--cached")

    def test_guarded_git_commit_rejects_index_drift_during_preflight_without_commit(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        readme = tmp_path / "README.md"
        readme.write_text("reviewed staged bytes\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        reviewed = mod._project_git_state(tmp_path)

        class Client:
            def __init__(self) -> None:
                self.preflight_mutated = False
                self.commit_commands: list[str] = []

            def execute_project_script(
                self, project: str, script: str, timeout_s: int = 30
            ) -> dict[str, object]:
                if "MCP_GIT_GUARD" not in script:
                    assert not self.preflight_mutated
                    readme.write_text("raced staged bytes\n", encoding="utf-8")
                    _git(tmp_path, "add", "README.md")
                    self.preflight_mutated = True
                    return {
                        "exit_code": 0,
                        "stdout": "available=1\nindex=1\nobjects=1\nrefs=1\nhead=1\nfetch_head=1\ntracking_refs=1\ndetached=0\n",
                        "stderr": "",
                    }
                completed = subprocess.run(
                    ["sh"],
                    cwd=tmp_path,
                    input=script,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                )
                return {
                    "exit_code": completed.returncode,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }

            def execute_project_command(
                self, project: str, command: str
            ) -> dict[str, object]:
                self.commit_commands.append(command)
                completed = subprocess.run(
                    command,
                    shell=True,
                    cwd=tmp_path,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                return {
                    "exit_code": completed.returncode,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }

        client = Client()
        result = mod.git_commit(
            client,
            "demo",
            "must reject preflight race",
            expected_branch="main",
            expected_head=head,
            expected_status_sha256=reviewed["status_sha256"],
            expected_index_sha256=reviewed["index_sha256"],
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert _git(tmp_path, "rev-parse", "HEAD") == head
        assert "raced staged bytes" in _git(tmp_path, "diff", "--cached")
        assert client.commit_commands == []

    def test_guarded_git_commit_preserves_foreign_index_lock(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        head = _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        readme = tmp_path / "README.md"
        readme.write_text("reviewed staged bytes\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        reviewed = mod._project_git_state(tmp_path)
        index_path = Path(_git(tmp_path, "rev-parse", "--git-path", "index"))
        if not index_path.is_absolute():
            index_path = tmp_path / index_path
        lock_path = Path(f"{index_path}.lock")
        lock_path.write_text("foreign-owner\n", encoding="utf-8")

        class Client:
            def execute_project_script(
                self, project: str, script: str, timeout_s: int = 30
            ) -> dict[str, object]:
                if "MCP_GIT_GUARD" not in script:
                    return {
                        "exit_code": 0,
                        "stdout": "available=1\nindex=1\nobjects=1\nrefs=1\nhead=1\nfetch_head=1\ntracking_refs=1\ndetached=0\n",
                        "stderr": "",
                    }
                completed = subprocess.run(
                    ["sh"],
                    cwd=tmp_path,
                    input=script,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                )
                return {
                    "exit_code": completed.returncode,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }

            def execute_project_command(
                self, project: str, command: str
            ) -> dict[str, object]:
                raise AssertionError("guarded commit must not use unguarded command path")

        result = mod.git_commit(
            Client(),
            "demo",
            "must preserve foreign lock",
            expected_branch="main",
            expected_head=head,
            expected_status_sha256=reviewed["status_sha256"],
            expected_index_sha256=reviewed["index_sha256"],
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert result["error"]["details"]["mutation_occurred"] is False
        assert lock_path.read_text(encoding="utf-8") == "foreign-owner\n"
        assert _git(tmp_path, "rev-parse", "HEAD") == head

    def test_index_lease_changes_when_only_staged_mode_changes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        _init_git_repo(tmp_path)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        readme = tmp_path / "README.md"
        readme.write_text("same content, first index mode\n", encoding="utf-8")
        _git(tmp_path, "add", "README.md")
        before_mode = mod._project_git_state(tmp_path)

        before_entry = _git(tmp_path, "ls-files", "--stage", "README.md")
        _git(tmp_path, "update-index", "--chmod=+x", "README.md")
        after_mode = mod._project_git_state(tmp_path)
        after_entry = _git(tmp_path, "ls-files", "--stage", "README.md")

        assert before_entry.startswith("100644 ")
        assert after_entry.startswith("100755 ")
        assert before_mode["index_sha256"] != after_mode["index_sha256"]


_VERBATIM_STUB_UV = """#!/bin/sh
python3 - "$0" "$@" <<'PY'
import json
import os
import sys

captured = [os.path.basename(sys.argv[1]), *sys.argv[2:]]
with open(os.environ["VERBATIM_CAPTURE_FILE"], "w", encoding="utf-8") as handle:
    json.dump(captured, handle)
PY
"""

_DEV_MYPY_PYPROJECT = """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["pytest", "ruff", "mypy"]
""".strip()


def _advertised_verification_round_trip(
    mod,
    monkeypatch: pytest.MonkeyPatch,
    project_root: Path,
) -> tuple[dict[str, object], list[list[str]]]:
    """Execute every advertised verification command verbatim (direct argv,
    no shell) against a stubbed ``uv`` that records the argv it received.

    Returns the raw ``info()`` payload and the recorded argv list so callers
    can assert the round trip advertised == executed, plus per-command
    properties such as required mypy targets.
    """
    stub_bin = project_root / "stub-bin"
    stub_bin.mkdir(exist_ok=True)
    stub_uv = stub_bin / "uv"
    stub_uv.write_text(_VERBATIM_STUB_UV, encoding="utf-8")
    stub_uv.chmod(0o755)
    monkeypatch.setattr(mod, "_resolve_project", lambda project: project_root)

    result = mod.info(None, "demo")
    env = dict(os.environ)
    env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
    capture_file = stub_bin / "captured.json"
    env["VERBATIM_CAPTURE_FILE"] = str(capture_file)

    recorded: list[list[str]] = []
    for command in result["verification"]["commands"]:
        completed = subprocess.run(
            command["argv"],
            cwd=project_root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert completed.returncode == 0, (
            command["name"],
            command["argv"],
            completed.stdout,
            completed.stderr,
        )
        recorded.append(json.loads(capture_file.read_text(encoding="utf-8")))
    return result, recorded


class TestProjectInfoVerificationHints:
    @pytest.mark.parametrize("metadata", ["declared", "configuration_only", "absent"])
    def test_info_distinguishes_verification_capability_planes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, metadata: str
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        if metadata == "declared":
            (tmp_path / "pyproject.toml").write_text(_DEV_MYPY_PYPROJECT, encoding="utf-8")
            (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        elif metadata == "configuration_only":
            (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        verification = mod.info(None, "demo")["verification"]
        provenance = verification["capability_provenance"]
        assert provenance["commands_source"] == "local_project_metadata"
        assert provenance["ci_equivalence"] == "unverified"
        planes = provenance["planes"]
        assert set(planes) == {"ssh_project", "isolated_candidate_verifier", "gitea_actions"}
        assert all(plane["status"] == "not_probed" for plane in planes.values())
        assert planes["ssh_project"]["evidence_tools"] == ["run_pytest", "run_ruff", "run_mypy"]
        assert planes["isolated_candidate_verifier"]["evidence_tools"] == ["gitea_push_verified_commit"]
        assert planes["gitea_actions"]["evidence_tools"] == [
            "gitea_get_action_run", "gitea_list_action_run_jobs", "gitea_get_action_job_logs",
        ]
        assert all(plane["evidence_required"] for plane in planes.values())
        assert bool(verification["commands"]) is (metadata == "declared")
        assert str(tmp_path) not in str(provenance)

    def test_config_only_pyproject_does_not_advertise_unbound_uv_tools(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
            '[tool.ruff]\nline-length = 88\n',
            encoding="utf-8",
        )
        docker = tmp_path / "docker"
        docker.mkdir()
        (docker / "requirements.txt").write_text("pytest==8.3.3\n", encoding="utf-8")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        verification = mod.info(None, "demo")["verification"]

        assert verification["commands"] == []
        assert {entry["name"] for entry in verification["omitted_commands"]} == {
            "pytest", "ruff",
        }
        assert all("CI" in entry["reason"] for entry in verification["omitted_commands"])

    def test_dependency_groups_keep_uv_verification_hints(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            '[dependency-groups]\ndev = ["pytest", "ruff"]\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        verification = mod.info(None, "demo")["verification"]

        assert {entry["name"] for entry in verification["commands"]} == {"pytest", "ruff"}

    def test_info_exposes_cwd_bound_uv_verification_hints(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["pytest", "pytest-asyncio", "ruff", "mypy"]
""".strip(),
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        assert result["root"] == "."
        assert result["resolved_path"] == "."
        verification = result["verification"]
        assert verification["cwd"] == "."
        assert verification["cwd_required"] is True
        assert "--project" not in " ".join(
            part for command in verification["commands"] for part in command["argv"]
        )
        assert {command["name"] for command in verification["commands"]} == {
            "pytest",
            "ruff",
        }
        assert ["uv", "run", "--extra", "dev", "pytest"] in [
            command["argv"] for command in verification["commands"]
        ]
        assert verification["omitted_commands"] == [
            {
                "name": "mypy",
                "reason": (
                    "mypy is configured/installed but no project-owned target set was found; "
                    "not advertising a bare command that can fail with Missing target module/package/files"
                ),
            }
        ]

    def test_info_uses_repo_owned_makefile_mypy_target(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["pytest", "ruff", "mypy"]
""".strip(),
            encoding="utf-8",
        )
        (tmp_path / "Makefile").write_text(
            "mypy:\n\tuv run mypy app scripts tests\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        mypy_command = next(
            command
            for command in result["verification"]["commands"]
            if command["name"] == "mypy"
        )
        assert mypy_command == {
            "name": "mypy",
            "argv": ["uv", "run", "--extra", "dev", "mypy", "app", "scripts", "tests"],
            "contract_source": "Makefile:mypy",
        }
        assert "omitted_commands" not in result["verification"]

    def test_info_rejects_complex_makefile_mypy_recipe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["mypy"]
""".strip(),
            encoding="utf-8",
        )
        (tmp_path / "Makefile").write_text(
            "mypy:\n\tuv run mypy app && echo unsafe-shell-tail\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        assert not any(
            command["name"] == "mypy"
            for command in result["verification"]["commands"]
        )
        assert result["verification"]["omitted_commands"][0]["name"] == "mypy"

    def test_info_uses_pyproject_mypy_files_when_make_target_is_absent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["pytest", "ruff", "mypy"]
[tool.mypy]
files = ["app", "scripts", "tests"]
""".strip(),
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        mypy_command = next(
            command
            for command in result["verification"]["commands"]
            if command["name"] == "mypy"
        )
        assert mypy_command == {
            "name": "mypy",
            "argv": ["uv", "run", "--extra", "dev", "mypy"],
            "contract_source": "pyproject.toml:[tool.mypy].files",
        }
        assert "omitted_commands" not in result["verification"]

    def test_every_advertised_verification_command_executes_verbatim_from_project_root(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            """
[project]
name = "demo"
[project.optional-dependencies]
dev = ["pytest", "ruff", "mypy"]
""".strip(),
            encoding="utf-8",
        )
        (tmp_path / "Makefile").write_text(
            "mypy:\n\tuv run mypy app scripts tests\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_uv = fake_bin / "uv"
        fake_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_uv.chmod(0o755)
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")
        commands = result["verification"]["commands"]
        assert {command["name"] for command in commands} == {"pytest", "ruff", "mypy"}

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
        for command in commands:
            assert str(tmp_path) not in " ".join(command["argv"])
            completed = subprocess.run(
                command["argv"],
                cwd=tmp_path,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            assert completed.returncode == 0, (
                command["name"],
                command["argv"],
                completed.stdout,
                completed.stderr,
            )

    def test_round_trip_makefile_mypy_target_executes_verbatim(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(_DEV_MYPY_PYPROJECT, encoding="utf-8")
        (tmp_path / "Makefile").write_text(
            "mypy:\n\tuv run mypy app scripts tests\n", encoding="utf-8"
        )

        result, recorded = _advertised_verification_round_trip(mod, monkeypatch, tmp_path)

        verification = result["verification"]
        commands = verification["commands"]
        assert {command["name"] for command in commands} == {"pytest", "ruff", "mypy"}
        assert "omitted_commands" not in verification
        assert recorded == [command["argv"] for command in commands]
        mypy_command = next(command for command in commands if command["name"] == "mypy")
        assert mypy_command["contract_source"] == "Makefile:mypy"
        assert mypy_command["argv"][mypy_command["argv"].index("mypy") + 1 :] == [
            "app",
            "scripts",
            "tests",
        ]
        for command in commands:
            assert str(tmp_path) not in " ".join(command["argv"])
            assert command["argv"][:2] == ["uv", "run"]

    def test_round_trip_pyproject_mypy_files_executes_verbatim(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import tomllib

        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            _DEV_MYPY_PYPROJECT + "\n[tool.mypy]\nfiles = ['app', 'scripts', 'tests']",
            encoding="utf-8",
        )

        result, recorded = _advertised_verification_round_trip(mod, monkeypatch, tmp_path)

        verification = result["verification"]
        commands = verification["commands"]
        assert "omitted_commands" not in verification
        assert recorded == [command["argv"] for command in commands]
        mypy_command = next(command for command in commands if command["name"] == "mypy")
        assert mypy_command == {
            "name": "mypy",
            "argv": ["uv", "run", "--extra", "dev", "mypy"],
            "contract_source": "pyproject.toml:[tool.mypy].files",
        }
        parsed = tomllib.loads((tmp_path / "pyproject.toml").read_text(encoding="utf-8"))
        assert parsed["tool"]["mypy"]["files"] == ["app", "scripts", "tests"]

    def test_round_trip_mypy_without_target_set_is_omitted_with_reason(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(_DEV_MYPY_PYPROJECT, encoding="utf-8")

        result, recorded = _advertised_verification_round_trip(mod, monkeypatch, tmp_path)

        verification = result["verification"]
        commands = verification["commands"]
        assert {command["name"] for command in commands} == {"pytest", "ruff"}
        assert recorded == [command["argv"] for command in commands]
        omitted = verification["omitted_commands"]
        assert [entry["name"] for entry in omitted] == ["mypy"]
        assert omitted[0]["reason"].strip()
        assert "Missing target" in omitted[0]["reason"]

    @pytest.mark.parametrize(
        "shell_only_tail",
        [
            "2>/dev/null",
            ">/dev/null",
            "2>&1",
            "&",
            "app;echo unsafe-shell-tail",
            "# type-check",
            "~/app",
            "app/*",
        ],
    )
    def test_info_omits_makefile_mypy_recipe_requiring_shell_interpretation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        shell_only_tail: str,
    ) -> None:
        """A recipe token that only means something to a shell is passed
        through literally by a verbatim argv execution, so the advertised
        command cannot run as written and must be omitted with a reason.
        """
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(_DEV_MYPY_PYPROJECT, encoding="utf-8")
        (tmp_path / "Makefile").write_text(
            f"mypy:\n\tuv run mypy {shell_only_tail}\n", encoding="utf-8"
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")
        verification = result["verification"]

        assert "mypy" not in {command["name"] for command in verification["commands"]}
        omitted = verification.get("omitted_commands", [])
        assert [entry["name"] for entry in omitted] == ["mypy"]
        assert omitted[0]["reason"].strip()

    def test_info_does_not_invent_dev_extra_from_unrelated_text(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "demo"\ndescription = "developer tooling without a dev extra"\ndependencies = ["pytest", "ruff", "mypy"]\n[project.optional-dependencies]\ndocs = ["mkdocs"]',
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        for command in result["verification"]["commands"]:
            assert "--extra" not in command["argv"]
            assert "dev" not in command["argv"]

    def test_info_without_pyproject_keeps_empty_verification_commands(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = import_example_module(monkeypatch, "mcp_client_tools")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)

        result = mod.info(None, "demo")

        assert result["verification"]["cwd"] == "."
        assert result["verification"]["commands"] == []

    def test_info_exposes_workspace_write_plane_hints_without_host_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from app.config import settings

        mod = import_example_module(monkeypatch, "mcp_client_tools")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        monkeypatch.setattr(settings, "workspace_readonly", True)
        monkeypatch.setattr(mod.os, "access", lambda path, mode: False)

        result = mod.info(None, "demo")

        workspace = result["workspace"]
        assert workspace["root"] == "."
        assert workspace["configured_readonly"] is True
        assert workspace["filesystem_writeable"] is False
        assert workspace["recommended_write_plane"] == "writeable_candidate_clone"
        assert str(tmp_path) not in str(workspace)

    def test_info_reports_workspace_plane_when_config_and_filesystem_are_writeable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from app.config import settings

        mod = import_example_module(monkeypatch, "mcp_client_tools")
        monkeypatch.setattr(mod, "_resolve_project", lambda project: tmp_path)
        monkeypatch.setattr(settings, "workspace_readonly", False)
        monkeypatch.setattr(mod.os, "access", lambda path, mode: True)

        result = mod.info(None, "demo")

        workspace = result["workspace"]
        assert workspace["configured_readonly"] is False
        assert workspace["filesystem_writeable"] is True
        assert workspace["recommended_write_plane"] == "workspace"
