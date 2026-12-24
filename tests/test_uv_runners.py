"""Tests for uv runner argv builder and target validation."""

import os
import pwd
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import pytest

EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "mcp_server"

sys.path.insert(0, str(EXAMPLE_DIR))
from mcp_client_tools import _build_uv_argv, _validate_targets  # noqa: E402


@pytest.fixture
def trusted_verifier_root(monkeypatch, tmp_path):
    def safe_writable_parent(path: Path) -> bool:
        try:
            if not path.is_dir() or not os.access(path, os.W_OK):
                return False
            current = path
            while True:
                mode = current.lstat().st_mode
                if stat.S_ISLNK(mode) or mode & (stat.S_IWGRP | stat.S_IWOTH):
                    return False
                if current == current.parent:
                    return True
                current = current.parent
        except OSError:
            return False

    passwd_home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    candidates = [passwd_home, Path.home()]
    if os.geteuid() == 0:
        candidates.insert(0, Path("/root"))
    parent = next((path for path in candidates if safe_writable_parent(path)), None)
    if parent is None:
        pytest.skip("no writable parent with trusted ancestry for verifier integration fixture")

    root = Path(tempfile.mkdtemp(prefix=f".mcp-verifier-test-{tmp_path.name}-", dir=parent))
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(root))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_build_ruff_argv():
    argv = _build_uv_argv("ruff", "/project", ["src/"])
    assert argv == [
        "uv", "run", "--frozen", "--all-extras", "--directory", "/project", "--",
        "ruff", "check", "--", "src/",
    ]


def test_build_mypy_argv():
    argv = _build_uv_argv("mypy", "/project", ["src/main.py"])
    assert argv == [
        "uv", "run", "--frozen", "--all-extras", "--directory", "/project", "--",
        "mypy", "--", "src/main.py",
    ]


def test_build_pytest_argv():
    argv = _build_uv_argv("pytest", "/project", ["tests/"])
    assert argv == [
        "uv", "run", "--frozen", "--all-extras", "--directory", "/project", "--",
        "pytest", "--", "tests/",
    ]


def test_build_compileall_argv():
    argv = _build_uv_argv("compileall", "/project", ["src/"])
    assert argv[:7] == [
        "uv", "run", "--no-project", "--directory", "/project", "--",
        "python3",
    ]
    assert argv[7] == "-c"
    walk_code = argv[8]
    assert "os.walk" in walk_code, "compileall must use the pruning walk, not -m compileall"
    assert "-m" not in walk_code
    assert argv[-2:] == ["--", "src/"]


@pytest.mark.parametrize("tool", ["pytest", "ruff", "mypy"])
@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("missing", "VERIFIER_BOOTSTRAP_FAILED"),
        ("wrong_tool", "TOOL_EXECUTION_FAILED"),
        ("wrong_errno", "TOOL_EXECUTION_FAILED"),
        ("no_phase", "TOOL_EXECUTION_FAILED"),
        ("sync_only", "VERIFIER_BOOTSTRAP_FAILED"),
        ("after_collection", "TOOL_EXECUTION_FAILED"),
        ("check_failed", "CHECK_FAILED"),
    ],
)
def test_missing_verifier_executable_is_typed_without_replaying_check(
    monkeypatch, tool, case, expected_code
):
    """Distinguish uv launcher failure from a completed check."""
    from mcp_client_tools import _fallback_result, _run_uv_tool

    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
    monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
    executable = "another-tool" if case == "wrong_tool" else tool
    cause = (
        "Permission denied (os error 13)"
        if case == "wrong_errno"
        else "No such file or directory (os error 2)"
    )
    prefix = "Using CPython 3.12.16 interpreter\nResolved in 6ms\nChecked in 0.00ms\n"
    if case == "after_collection":
        prefix += "============================= test session starts ==============================\ncollected 1 item\n"
    raw = {
        "exit_code": 1 if case == "check_failed" else 2,
        "stdout": prefix + f"error: Failed to spawn: `{executable}`\n  Caused by: {cause}\n",
        "stderr": (
            ""
            if case == "no_phase"
            else "VERIFIER_CHECK_PHASE: sync\n"
            if case == "sync_only"
            else "VERIFIER_CHECK_PHASE: sync\nVERIFIER_CHECK_PHASE: execute\n"
        ),
        "job_id": "check",
    }

    class Client:
        def __init__(self):
            self.commands = []

        def execute_raw(self, command, **kwargs):
            self.commands.append(command)
            return {"job_id": "uv" if len(self.commands) == 1 else "check"}

        def wait_job(self, job_id, **kwargs):
            if job_id == "uv":
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
            return raw

        def execute_project_script(self, *args, **kwargs):
            raise AssertionError("A launched verifier check must not be replayed")

    client = Client()
    primary = _run_uv_tool(client, "proj", tool, f"run_{tool}", target=["."])
    fallback = _fallback_result(tool, f"run_{tool}", raw, "/project")
    assert len(client.commands) == 2
    for response in (primary, fallback):
        assert response["ok"] is False
        assert response["error"]["code"] == expected_code
        assert response["result"]["exit_code"] == raw["exit_code"]
        assert response["result"]["stdout"] == raw["stdout"]
        assert response["result"]["job_id"] == "check"
        if case == "missing":
            assert response["error"]["retryable"] is False
            assert response["result"]["outcome"] == "error"
            assert "CI" in response["error"]["hint"]


@pytest.mark.parametrize("tool", ["pytest", "ruff", "mypy"])
@pytest.mark.parametrize("phase", ["sync", "execute", "sync_then_execute"])
def test_failed_sync_is_not_reported_as_a_failed_code_check(monkeypatch, tool, phase):
    from mcp_client_tools import _fallback_result, _run_uv_tool

    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
    monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
    phases = (
        "VERIFIER_CHECK_PHASE: sync\nVERIFIER_CHECK_PHASE: execute\n"
        if phase == "sync_then_execute"
        else f"VERIFIER_CHECK_PHASE: {phase}\n"
    )
    raw = {
        "exit_code": 1,
        "stdout": "error: No solution found when resolving dependencies\n",
        "stderr": phases,
        "job_id": "verifier-job",
    }

    class Client:
        def execute_raw(self, command, **kwargs):
            return {"job_id": "uv" if command == "command -v uv" else "verifier-job"}

        def wait_job(self, job_id, **kwargs):
            return {"exit_code": 0} if job_id == "uv" else raw

        def execute_project_script(self, *args, **kwargs):
            raise AssertionError("This failure must not trigger a replay")

    primary = _run_uv_tool(Client(), "proj", tool, f"run_{tool}", target=["."])
    fallback = _fallback_result(tool, f"run_{tool}", raw, "/project")
    for response in (primary, fallback):
        assert response["ok"] is False
        assert response["result"]["exit_code"] == 1
        assert response["result"]["job_id"] == "verifier-job"
        if phase == "sync":
            assert response["error"]["code"] == "VERIFIER_BOOTSTRAP_FAILED"
            assert response["result"]["outcome"] == "error"
            assert response["error"]["retryable"] is False
        else:
            assert response["error"]["code"] == "CHECK_FAILED"
            assert response["result"]["outcome"] == "failed"


@pytest.mark.parametrize("primary", [True, False])
def test_real_uv_invalid_manifest_is_typed_bootstrap_failure(
    tmp_path, trusted_verifier_root, monkeypatch, primary,
):
    """Run the actual uv binary and verifier shell, offline, before any check."""
    import subprocess

    from mcp_client_tools import (
        _build_primary_script,
        _build_readonly_fallback_script,
        _fallback_result,
        _run_uv_tool,
    )

    if shutil.which("uv") is None:
        pytest.skip("actual uv executable required")
    project = tmp_path / "invalid-manifest"
    project.mkdir()
    manifest = project / "pyproject.toml"
    original = b"[project\nname = 'invalid'\n"
    manifest.write_bytes(original)
    if primary:
        (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in project.iterdir()}
    builder = _build_primary_script if primary else _build_readonly_fallback_script
    script = builder("pytest", str(project), ["."])
    env = dict(os.environ, UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
    completed = subprocess.run(
        ["sh", "-c", script], env=env, text=True, capture_output=True,
        timeout=15, check=False,
    )
    assert completed.returncode == 2, completed.stdout + completed.stderr
    assert "VERIFIER_CHECK_PHASE: sync" in completed.stderr
    assert "VERIFIER_CHECK_PHASE: execute" not in completed.stderr
    assert "pyproject.toml" in completed.stdout
    raw = {
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "job_id": "invalid-manifest-check",
    }

    class Client:
        def execute_raw(self, command, **kwargs):
            return {"job_id": "uv" if command == "command -v uv" else raw["job_id"]}

        def wait_job(self, job_id, **kwargs):
            return {"exit_code": 0} if job_id == "uv" else raw

        def execute_project_script(self, *args, **kwargs):
            raise AssertionError("Invalid metadata is not a reason to replay the check")

    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project)
    response = (
        _run_uv_tool(Client(), "proj", "pytest", "run_pytest", ["."])
        if primary else _fallback_result("pytest", "run_pytest", raw, str(project))
    )
    assert response["ok"] is False
    assert response["error"]["code"] == "VERIFIER_BOOTSTRAP_FAILED"
    assert response["error"]["retryable"] is False
    assert response["result"]["outcome"] == "error"
    assert response["result"]["exit_code"] == 2
    assert response["result"]["job_id"] == raw["job_id"]
    assert {path.name: path.read_bytes() for path in project.iterdir()} == before


@pytest.mark.parametrize("diagnostic", [
    "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.",
    "error: No `pyproject.toml` found in current directory or any parent directory",
])
def test_sync_exit_two_preserves_primary_fallback_but_not_fallback_replay(diagnostic):
    from mcp_client_tools import _fallback_result, _verifier_environment_failure

    raw = {
        "exit_code": 2,
        "stderr": "VERIFIER_CHECK_PHASE: sync\n",
        "stdout": diagnostic,
        "job_id": "sync-failed",
    }
    assert _verifier_environment_failure(
        "pytest", raw, allow_external_fallback=True,
    ) is None
    response = _fallback_result("pytest", "run_pytest", raw)
    assert response["error"]["code"] == "VERIFIER_BOOTSTRAP_FAILED"
    assert response["result"]["job_id"] == "sync-failed"
    assert response["error"]["retryable"] is False


@pytest.mark.parametrize("diagnostic", [
    # Real uv output for a corrupt lockfile (verified against uv locally).
    "error: Failed to parse `uv.lock`\n  Caused by: TOML parse error at line 1, column 1\n",
    # Real uv output for an unresolvable dependency graph.
    "error: No solution found when resolving dependencies\n",
])
@pytest.mark.parametrize("stream", ["stderr", "stdout"])
def test_sync_only_bootstrap_failure_is_typed_when_phase_or_marker_in_stdout(
    diagnostic, stream,
):
    """A sync-only failure must be a typed VERIFIER_* diagnostic, not a
    code failure, even when the SSH job adapter merges uv stderr into
    stdout and the phase marker is not in stderr (#882 residual)."""
    from mcp_client_tools import _verifier_environment_failure

    raw = {
        "exit_code": 2 if "Failed to parse" in diagnostic else 1,
        "stderr": diagnostic if stream == "stderr" else "VERIFIER_CHECK_PHASE: sync\n",
        "stdout": diagnostic if stream == "stdout" else "",
        "job_id": "sync-bootstrap",
    }
    assert _verifier_environment_failure(
        "pytest", raw, allow_external_fallback=True,
    ) == "VERIFIER_BOOTSTRAP_FAILED"


def test_sync_only_bootstrap_failure_with_phase_only_in_stdout():
    """Phase marker merged into stdout (2>&1 in the verifier script) still
    proves the failure happened before the check started (#882 residual)."""
    from mcp_client_tools import _verifier_environment_failure

    raw = {
        "exit_code": 1,
        "stderr": "",
        "stdout": "VERIFIER_CHECK_PHASE: sync\nerror: No solution found when resolving dependencies\n",
        "job_id": "sync-bootstrap-stdout-phase",
    }
    assert _verifier_environment_failure(
        "pytest", raw, allow_external_fallback=True,
    ) == "VERIFIER_BOOTSTRAP_FAILED"


def test_execute_phase_bootstrap_text_in_stdout_is_not_typed():
    """Once execute was reached, bootstrap-looking text in stdout is the
    check's own output and must not be re-typed as a bootstrap failure."""
    from mcp_client_tools import _verifier_environment_failure

    raw = {
        "exit_code": 1,
        "stderr": "VERIFIER_CHECK_PHASE: sync\nVERIFIER_CHECK_PHASE: execute\n",
        "stdout": "error: No solution found when resolving dependencies\n",
        "job_id": "execute-phase",
    }
    assert _verifier_environment_failure(
        "pytest", raw, allow_external_fallback=True,
    ) is None


@pytest.mark.parametrize("tool", ["pytest", "ruff", "mypy", "compileall"])
@pytest.mark.parametrize("diagnostic_stream", ["stdout", "stderr"])
def test_execute_phase_lockfile_diagnostic_does_not_replay_check(
    monkeypatch, tool, diagnostic_stream,
):
    """Even exact uv text can originate from an already running check."""
    from mcp_client_tools import _run_uv_tool

    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
    monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
    diagnostic = "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n"
    raw = {
        "exit_code": 2,
        "stdout": diagnostic if diagnostic_stream == "stdout" else "",
        "stderr": (
            "VERIFIER_CHECK_PHASE: sync\nVERIFIER_CHECK_PHASE: execute\n"
            + (diagnostic if diagnostic_stream == "stderr" else "")
        ),
        "job_id": "original-check",
    }

    class Client:
        def execute_raw(self, command, **kwargs):
            return {"job_id": "uv" if command == "command -v uv" else "original-check"}

        def wait_job(self, job_id, **kwargs):
            return {"exit_code": 0} if job_id == "uv" else raw

        def execute_project_script(self, *args, **kwargs):
            raise AssertionError("A check that reached execute must not be replayed")

    response = _run_uv_tool(Client(), "proj", tool, f"run_{tool}", target=["."])
    assert response["ok"] is False
    assert response["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert response["result"]["exit_code"] == 2
    assert response["result"]["job_id"] == "original-check"


@pytest.mark.parametrize(
    ("stderr", "stdout_prefix", "status", "wait_timed_out", "expected"),
    [
        ("VERIFIER_CHECK_PHASE: sync\n", "", "failed", False, True),
        ("VERIFIER_CHECK_PHASE: execute\n", "", "failed", False, False),
        ("VERIFIER_CHECK_PHASE: unknown\n", "", "failed", False, False),
        ("", "collected 1 item\n", "failed", False, False),
        ("", "", "ambiguous", False, False),
        ("", "", "cancelling", False, False),
        ("", "", "running", True, False),
        ("VERIFIER_CHECK_PHASE: sync\n", "", "failed", True, False),
    ],
)
def test_fallback_requires_consistent_pre_execution_evidence(
    stderr, stdout_prefix, status, wait_timed_out, expected,
):
    from mcp_client_tools import _uv_run_needs_external_fallback

    assert _uv_run_needs_external_fallback({
        "exit_code": 2,
        "stderr": stderr,
        "stdout": stdout_prefix
        + "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n",
        "status": status,
        "wait_timed_out": wait_timed_out,
    }) is expected


def test_compileall_uses_stdlib_without_source_dependency_bootstrap(tmp_path):
    """No pyproject.toml or uv.lock is needed for syntax-only verification."""
    from mcp_client_tools import _build_primary_script, _build_uv_argv

    (tmp_path / "syntax.py").write_text("x = 1\n", encoding="utf-8")
    assert not (tmp_path / "pyproject.toml").exists()
    assert not (tmp_path / "uv.lock").exists()

    script = _build_primary_script("compileall", str(tmp_path), ["syntax.py"])
    assert "uv run --no-project --directory" in script
    assert "python3 -c" in script
    assert "uv run --frozen" not in script
    assert "uv sync" not in script
    assert "PYTHONPYCACHEPREFIX=" in script
    assert ".sync.lock" in script  # the trusted verifier root remains serialized

    argv = _build_uv_argv("compileall", str(tmp_path), ["syntax.py"])
    assert "--no-project" in argv
    assert "--frozen" not in argv
    assert "--all-extras" not in argv


def test_compileall_syntax_failure_retains_product_failure_classification(
    tmp_path, monkeypatch
):
    from mcp_client_tools import _run_uv_tool

    broken = tmp_path / "broken.py"
    broken.write_text("def broken(:\n", encoding="utf-8")
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: tmp_path)

    class Client:
        def __init__(self):
            self.commands = []

        def execute_raw(self, command, **kwargs):
            self.commands.append((command, kwargs))
            return {"job_id": str(len(self.commands))}

        def wait_job(self, job_id, **kwargs):
            if job_id == "1":
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
            return {
                "exit_code": 1,
                "stdout": "SyntaxError: invalid syntax",
                "stderr": "",
                "job_id": job_id,
            }

    client = Client()
    result = _run_uv_tool(
        client, "without-root-pyproject", "compileall", "run_compileall",
        target=["broken.py"],
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert "SyntaxError" in result["result"]["stdout"]
    assert len(client.commands) == 2
    primary = client.commands[1][1]["stdin"]
    assert "uv run --no-project --directory" in primary
    assert "uv run --frozen" not in primary


def test_build_compileall_argv_prunes_service_dirs():
    from mcp_client_tools import _build_compileall_walk_code

    argv = _build_uv_argv("compileall", "/project", ["."])
    assert argv[-2:] == ["--", "."]
    code = _build_compileall_walk_code()
    assert "dirnames[:]" in code, "walk must prune dirs at the descent level"
    assert "os.walk" in code
    for path in (
        ".venv",
        ".git",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".benchmarks",
    ):
        assert path in code, f"excluded dir {path} must be baked into the walk"
    assert "_LIMIT" in code and "truncated" in code, "walk output must be capped"


def test_compileall_walk_code_prunes_dirs_and_reports_errors(tmp_path, monkeypatch, capsys):
    """Run the generated walk code for real (no uv): excluded service dirs
    must never be compiled, and a syntax error must surface with the real
    message and a failing exit code."""
    from mcp_client_tools import _build_compileall_walk_code

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text("x = 1\n")
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "bad.py").write_text("def f(:\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "x.py").write_text("y = \n")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "z.py").write_text("z = \n")

    code = compile(_build_compileall_walk_code(), "walk", "exec")

    monkeypatch.setattr("sys.argv", ["-c", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        exec(code, {})
    out = capsys.readouterr().out
    assert exc.value.code == 0, out
    assert "ok.py" in out and "Compiling" in out
    assert "bad.py" not in out, "walk descended into .venv"
    assert "x.py" not in out, "walk descended into .git"
    assert "z.py" not in out, "walk descended into node_modules"

    (tmp_path / "broken.py").write_text("def broken(:\n")
    monkeypatch.setattr("sys.argv", ["-c", str(tmp_path / "broken.py")])
    with pytest.raises(SystemExit) as exc:
        exec(code, {})
    out = capsys.readouterr().out
    assert exc.value.code == 1, out
    assert "broken.py" in out
    assert "failed" in out.lower() or "error" in out.lower()


def test_invalid_target_with_traversal():
    with pytest.raises(ValueError, match="POLICY_DENIED"):
        _build_uv_argv("ruff", "/project", ["../outside"])


def test_invalid_target_absolute():
    result = _validate_targets("/project", ["/etc/passwd"])
    assert result == ["etc/passwd"]


@pytest.mark.parametrize("tool", ["pytest", "ruff", "mypy", "compileall"])
@pytest.mark.parametrize("target", ["missing.py", "tests/missing.py::test_case"])
def test_explicit_missing_python_target_fails_before_ssh(tmp_path, monkeypatch, tool, target):
    """A misspelled file selector is input failure, not a failed code check."""
    from mcp_client_tools import _run_uv_tool

    (tmp_path / "tests").mkdir()
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: tmp_path)

    class NoSSH:
        def execute_raw(self, *_args, **_kwargs):
            raise AssertionError("invalid target must not open an SSH job")

    result = _run_uv_tool(NoSSH(), "project", tool, f"run_{tool}", target)
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert result["error"]["retryable"] is False


@pytest.mark.parametrize(
    ("tool", "target"),
    [
        ("pytest", "tests/existing.py::test_case"),
        ("ruff", "tests/existing.py"),
        ("mypy", "tests/existing.py"),
        ("compileall", "tests/existing.py"),
        ("ruff", "tests/*.py"),
        ("pytest", "tests"),
    ],
)
def test_accepted_targets_still_reach_executor(tmp_path, monkeypatch, tool, target):
    from mcp_client_tools import _run_uv_tool

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/existing.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: tmp_path)

    class ReachedSSH:
        def execute_raw(self, *_args, **_kwargs):
            raise RuntimeError("ssh-entry-reached")

    with pytest.raises(RuntimeError, match="ssh-entry-reached"):
        _run_uv_tool(ReachedSSH(), "project", tool, f"run_{tool}", target)


def test_compileall_walk_truncation_marker_appears(tmp_path, monkeypatch, capsys):
    """Regression: the truncation marker used to be unreachable — lines were
    only appended while len(out) < _LIMIT, so len(out) > _LIMIT never held
    and diagnostics silently disappeared. With a low limit the marker must
    appear when more lines were produced than the cap allows."""
    import mcp_client_tools
    from mcp_client_tools import _build_compileall_walk_code

    monkeypatch.setattr(mcp_client_tools, "_OUTPUT_LINE_LIMIT", 3)
    code = compile(_build_compileall_walk_code(), "walk", "exec")

    for i in range(5):
        (tmp_path / f"m{i}.py").write_text(f"x = {i}\n")

    monkeypatch.setattr("sys.argv", ["-c", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        exec(code, {})
    out = capsys.readouterr().out
    assert exc.value.code == 0, out
    assert "output truncated" in out
    assert "2 more lines not shown" in out


class TestReadOnlyFallbackNoPathTraversal:
    """Bug 1: absolute target must not pass through _build_readonly_fallback_script."""

    def test_readonly_fallback_strips_absolute_targets(self):
        """Fallback script must convert /etc/passwd → <project_dir>/etc/passwd."""
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["/etc/passwd"])
        assert "/project/etc/passwd" in script
        last_line = [ln for ln in script.splitlines() if "pytest" in ln and "target_args" not in ln][-1]
        assert last_line.endswith("/project/etc/passwd 2>&1; then")

    def test_readonly_fallback_strips_absolute_targets_mypy(self):
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("mypy", "/project", ["/etc/shadow"])
        assert "/project/etc/shadow" in script


class TestReadOnlyFallbackMypyPackageBase:
    """Regression: mypy (explicit_package_bases=true in pyproject.toml)
    infers each file's package base relative to CWD. The fallback script
    used to leave CWD at tmp_root (an unrelated dir holding only symlinked
    app/tests) while passing mypy the project_dir's absolute path as the
    target -- confirmed live to break package-base inference and collapse
    examples/mcp_server/server.py and examples/mcp_client_remote/server.py
    (sibling non-package dirs, no __init__.py) to the same bare module name
    "server": "Duplicate module named 'server'", aborting the whole check.
    mypy must instead run with CWD at project_dir (matching how it resolves
    correctly everywhere else), using tmp_root's synced venv via
    `uv run --project` (which, unlike --directory, does not chdir).
    """

    def test_all_tool_invocations_cd_back_to_project_dir(self):
        from mcp_client_tools import _build_readonly_fallback_script

        for tool in ("pytest", "ruff", "mypy"):
            script = _build_readonly_fallback_script(tool, "/project", ["."])
            lines = script.splitlines()
            cd_index = lines.index('cd "$PROJECT_DIR"')
            run_index = max(i for i, ln in enumerate(lines) if "uv run" in ln)
            assert cd_index < run_index

    def test_mypy_invocation_uses_project_flag_not_directory_flag(self):
        """--project (not --directory) is required: --directory would chdir
        back into tmp_root, reintroducing the exact bug this fixes."""
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("mypy", "/project", ["."])
        mypy_line = [ln for ln in script.splitlines() if "mypy" in ln and "uv run" in ln][-1]
        assert "--project " in mypy_line
        assert "--directory" not in mypy_line

    def test_mypy_project_flag_uses_prepared_sync_project(self):
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("mypy", "/project", ["."])
        mypy_line = [ln for ln in script.splitlines() if "mypy" in ln and "uv run" in ln][-1]
        assert '--project "$SYNC_PROJECT"' in mypy_line
        assert "--no-sync" in mypy_line

    def test_external_venv_path_expands_remote_identity_safely(self):
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("mypy", "/project", ["."])
        assert "${_MCP_UID}" in script
        assert "${_MCP_USER}" in script
        assert 'export UV_PROJECT_ENVIRONMENT="$TMP_ROOT/.venv"' in script
        assert 'TMP_ROOT=/var/lib/mcp-agent/verifier/project-' in script

    def test_mypy_uses_cache_dir_since_project_dir_is_read_only(self):
        """mypy's own .mypy_cache write must not land on the read-only
        project_dir now that CWD points there again."""
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("mypy", "/project", ["."])
        mypy_line = [ln for ln in script.splitlines() if "mypy" in ln and "uv run" in ln][-1]
        assert "--cache-dir /var/lib/mcp-agent/verifier/" in mypy_line
        assert "/cache/mypy" in mypy_line

    def test_pytest_and_ruff_use_external_env_without_syncing_again(self):
        from mcp_client_tools import _build_readonly_fallback_script

        for tool in ("pytest", "ruff"):
            script = _build_readonly_fallback_script(tool, "/project", ["."])
            run_line = [
                ln for ln in script.splitlines() if tool in ln and "uv run" in ln
            ][-1]
            assert '--project "$SYNC_PROJECT"' in run_line
            assert "--no-sync" in run_line
        pytest_script = _build_readonly_fallback_script("pytest", "/project", ["."])
        ruff_script = _build_readonly_fallback_script("ruff", "/project", ["."])
        assert "cache_dir=/var/lib/mcp-agent/verifier/" in pytest_script
        assert "/cache/pytest" in pytest_script
        assert "--cache-dir /var/lib/mcp-agent/verifier/" in ruff_script
        assert "/cache/ruff" in ruff_script

    def test_readonly_fallback_uses_locked_real_project_without_dev_extra_assumption(self):
        """A locked read-only project must sync from its real metadata into
        the external venv.  The runner must not assume an optional extra is
        literally named ``dev``; all declared extras are safe to request and
        uv's normal default dependency group semantics remain intact.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        sync_lines = [ln for ln in script.splitlines() if "uv sync" in ln]
        # A locked read-only source still provides its lock and dependencies,
        # but editable-install can write .egg-info into the source checkout.
        assert "    verifier_uv uv sync --all-extras --frozen --no-install-project --link-mode copy 2>&1" in sync_lines
        assert "--extra dev" not in script
        assert 'export UV_PROJECT_ENVIRONMENT="$TMP_ROOT/.venv"' in script
        assert 'cd "$PROJECT_DIR"' in script
        assert 'cp "$PROJECT_DIR/uv.lock" "$SOURCE_LOCK"' in script

    def test_readonly_fallback_no_lock_installs_legacy_requirement_files(self):
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        assert "uv sync --all-extras --no-install-project" in script
        assert "requirements.txt requirements-dev.txt requirements-test.txt" in script
        assert (
            'uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python3" '
            '-r "$req_src"'
        ) in script
        assert 'diff -q "$req_src" "$req_cache"' in script

    def test_readonly_fallback_installs_torch_cpu_before_requirements(self):
        """torch has no musllinux wheels on the Alpine executor; projects
        whose CI installs `torch==2.14.1+cpu` from download.pytorch.org
        (deep-researcher) must get the CPU wheel pre-installed before the
        requirements cycle, or `uv pip install -r` fails to resolve
        sentence-transformers -> torch (#882 residual)."""
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        pre = (
            'verifier_uv uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python3" '
            '"torch==2.14.1+cpu" --index https://download.pytorch.org/whl/cpu --link-mode copy'
        )
        assert pre in script
        # Pre-step must run before the requirements install cycle (the
        # `uv pip install -r` invocation), not merely before some `for req in`.
        assert script.index(pre) < script.index('-r "$req_src"')
        # Detection is content-based, not name-based: a manifest that only
        # mentions torch in a comment must not trigger the pre-step. torch
        # is usually transitive via sentence-transformers, so both names
        # must trigger it.
        assert 'grep -Eiq' in script and '(torch|sentence-transformers)' in script
        # Locked projects resolve torch from uv.lock; no pre-step there.
        locked = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        assert locked.count(pre) == 1

    def test_readonly_fallback_uv_lock_change_triggers_resync(self):
        """The stamp diff-check must also cover uv.lock: a lockfile change
        (e.g. after `uv lock`/`uv add`) must invalidate the cached venv even
        when pyproject.toml is untouched.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        assert "uv.lock" in script
        assert "NEED_SYNC=1" in script
        lock_check = [ln for ln in script.splitlines() if "uv.lock" in ln and "diff" in ln]
        assert lock_check, "uv.lock must participate in the NEED_SYNC diff check"

    def test_readonly_fallback_tmp_root_scoped_by_project_path(self):
        """Regression: tmp_root was keyed only by basename, so two projects
        that happen to share a name (/work/a/proj and /home/b/proj) collided
        in /tmp/.mcp-test/proj — the second reused the first's venv and,
        because symlinks are only created when the destination is missing,
        ran the first project's code instead of its own. tmp_root must be
        scoped by a stable hash of the full project path.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        def tmp_root(script):
            for ln in script.splitlines():
                if ln.startswith("TMP_ROOT=/var/lib/mcp-agent/verifier/"):
                    return ln.split("=", 1)[1]
            raise AssertionError("no TMP_ROOT assignment in script")

        root_a1 = tmp_root(_build_readonly_fallback_script("pytest", "/work/a/proj", ["tests"]))
        root_b = tmp_root(_build_readonly_fallback_script("pytest", "/home/b/proj", ["tests"]))
        root_a2 = tmp_root(_build_readonly_fallback_script("pytest", "/work/a/proj", ["tests"]))
        assert root_a1 == root_a2, "same project path must map to a stable tmp_root"
        assert root_a1 != root_b, "same basename from different parents must not collide"
        assert "proj" in root_a1, "tmp_root should stay human-readable"
        assert root_a1.startswith("/var/lib/mcp-agent/verifier/")

    def test_readonly_fallback_tmp_root_scoped_by_remote_identity(self):
        """Regression (audit P0-3): the cache key must include the remote
        UID/user identity. Two SSH identities sharing the same project path
        (e.g. the read-only sshd container) previously reused one shared
        /tmp/.mcp-test/<name>-<hash> venv — a chmod'd/foreign interpreter
        then killed the other user's run_tests with Permission denied. The
        script must derive the identity on the target and embed it in
        tmp_root.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        assert '_MCP_UID="$(id -u)"' in script
        assert '_MCP_USER="$(id -un)"' in script
        root_lines = [
            ln for ln in script.splitlines()
            if ln.startswith("TMP_ROOT=/var/lib/mcp-agent/verifier/")
        ]
        assert root_lines, "expected external TMP_ROOT assignment"
        root = root_lines[0].split("=", 1)[1]
        assert "-u${_MCP_UID}-${_MCP_USER}" in root

    def test_readonly_fallback_rebuilds_broken_venv(self):
        """Regression (audit P0-3): a stale/broken cached venv (dangling
        interpreter symlink, unreadable base python, partial sync from a
        killed run) must be detected and dropped before resync — the poison
        must not persist past the next invocation.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
        probe = [
            ln for ln in script.splitlines() if ".venv/bin/python3" in ln and "! -x" in ln
        ]
        assert probe, "expected interpreter health probe"
        assert 'begin_rebuild "$TMP_ROOT"' in script
        assert 'rm -rf "$TMP_ROOT/.venv"' not in script
        assert 'rm -f "$STAMP"' in script, "stamp must be cleared with a broken venv"

    def test_readonly_fallback_does_not_build_synthetic_source_tree(self):
        """The fallback must keep the real checkout as source-of-truth.
        Symlinking only conventional ``app``/``tests`` directories produced
        incorrect roots for projects with other layouts such as KOJO.
        """
        from mcp_client_tools import _build_readonly_fallback_script

        script = _build_readonly_fallback_script("pytest", "/home/b/proj", ["tests"])
        assert "ln -sf" not in script
        assert 'cd "$PROJECT_DIR"' in script
        assert '--project "$SYNC_PROJECT" --no-sync' in script

    def test_run_uv_tool_validates_targets_early(self, monkeypatch):
        """_run_uv_tool must validate targets before any SSH call."""
        from mcp_client_tools import _run_uv_tool

        call_log = []

        class FakeClient:
            def execute_raw(self, cmd, **kw):
                call_log.append((cmd, kw))
                return {"job_id": "j1"}

            def wait_job(self, job_id, **kw):
                return {"exit_code": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(
            "mcp_client_tools._resolve_project",
            lambda _: Path("/project"),
        )
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        client = FakeClient()
        result = _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["/etc/passwd"])

        assert result["ok"] is True
        assert "etc/passwd" in str(call_log)
        assert "/etc/passwd" not in str(call_log)


def test_readonly_fallback_locked_project_executes_from_source_with_external_venv(
    tmp_path, trusted_verifier_root
):
    """Execute the generated shell against a fake uv binary.

    This catches shell/CWD/environment regressions that string assertions miss:
    the source tree must remain byte-for-byte unchanged, uv sync must run from
    the real checkout with --frozen, and the final tool must reuse the external
    environment without another synchronization pass.
    """
    import os
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "project with spaces"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")

    before = {
        path.relative_to(project): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    log_path = tmp_path / "uv.log"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf 'cwd=%s|env=%s|args=%s\\n' \"$PWD\" \"$UV_PROJECT_ENVIRONMENT\" \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = sync ]; then\n"
        "  mkdir -p \"$UV_PROJECT_ENVIRONMENT/bin\"\n"
        "  touch \"$UV_PROJECT_ENVIRONMENT/pyvenv.cfg\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "  chmod +x \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    script = _build_readonly_fallback_script("pytest", str(project), ["tests"])
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["UV_LOG"] = str(log_path)
    completed = subprocess.run(
        ["sh", "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout

    calls = log_path.read_text(encoding="utf-8").splitlines()
    sync_call = next(line for line in calls if "args=sync " in line)
    run_call = next(line for line in calls if "args=run " in line)
    assert f"cwd={project}|" in sync_call
    assert "--all-extras --frozen" in sync_call
    assert str(trusted_verifier_root) in sync_call and "|args=" in sync_call
    assert f"cwd={project}|" in run_call
    assert "--no-sync pytest" in run_call

    after = {
        path.relative_to(project): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert not (project / ".venv").exists()


@pytest.mark.parametrize("damage", ["legacy_alias", "install_alias", "unknown_fifo"])
def test_fallback_copy_admission_rejects_or_migrates_aliases(
    tmp_path, trusted_verifier_root, damage,
):
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "source"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.0.0"\n')
    (project / "uv.lock").write_text("version = 1\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    cache = tmp_path / "cached-wheel-payload"
    cache.write_text("unchanged")
    log = tmp_path / "uv.log"
    uv = fake_bin / "uv"
    uv.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$UV_LOG"\n'
        'if [ "$1" = sync ]; then\n'
        '  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        '  touch "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        '  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        '  if [ "$MCP_TEST_ALIAS" = 1 ]; then\n'
        '    ln "$MCP_TEST_CACHE" "$UV_PROJECT_ENVIRONMENT/payload"\n'
        '  else\n'
        '    cp "$MCP_TEST_CACHE" "$UV_PROJECT_ENVIRONMENT/payload"\n'
        '  fi\n'
        'fi\n'
        'exit 0\n'
    )
    uv.chmod(0o755)
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}",
               UV_LINK_MODE="hardlink", UV_LOG=str(log),
               MCP_TEST_CACHE=str(cache), MCP_TEST_ALIAS="0")
    script = _build_readonly_fallback_script("pytest", str(project), ["."])

    def invoke(alias=False):
        return subprocess.run(
            ["sh", "-c", script], env={**env, "MCP_TEST_ALIAS": str(int(alias))},
            text=True, capture_output=True, timeout=20,
        )

    if damage == "install_alias":
        result = invoke(alias=True)
        assert result.returncode == 90, result.stdout + result.stderr
        assert "VERIFIER_CHECK_PHASE: execute" not in result.stderr
        assert not list(trusted_verifier_root.glob("*/fallback-u*/.uv_sync_stamp"))
        assert cache.read_text() == "unchanged"
        result = invoke()
        assert result.returncode == 0, result.stdout + result.stderr
        payload, = trusted_verifier_root.glob("*/fallback-u*/.venv/payload")
        assert payload.stat().st_ino != cache.stat().st_ino
        return

    result = invoke()
    assert result.returncode == 0, result.stdout + result.stderr
    payload, = trusted_verifier_root.glob("*/fallback-u*/.venv/payload")
    lock = payload.parents[2] / ".sync.lock"
    inode = lock.stat().st_ino
    if damage == "unknown_fifo":
        os.mkfifo(payload.parent / "unknown-fifo")
        previous = log.read_text()
        result = invoke()
        assert result.returncode == 90, result.stdout + result.stderr
        assert previous == log.read_text()
        assert (payload.parent / "unknown-fifo").exists()
        return
    payload.unlink()
    os.link(cache, payload)
    result = invoke()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "VERIFIER_SYNC_RECOVERED" in result.stderr
    assert payload.stat().st_ino != cache.stat().st_ino
    assert cache.read_text() == "unchanged"
    assert lock.stat().st_ino == inode
    assert "--link-mode copy" in log.read_text()
    assert not list(trusted_verifier_root.glob("*/fallback-u*/.sync-incomplete-v1"))
    result = invoke()
    assert result.returncode == 0
    assert "VERIFIER_CHECK_PHASE: sync" not in result.stderr


@pytest.mark.parametrize("locked", [False, True])
def test_fallback_reuse_requires_same_toolchain_selection(
    tmp_path, trusted_verifier_root, locked,
):
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.0.0"\n')
    if locked:
        (project / "uv.lock").write_text("version = 1\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    fake = (
        '#!/bin/sh\n'
        'if [ "$1" = sync ]; then\n'
        '  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        '  touch "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        '  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        'fi\n'
        'exit 0\n'
    )
    uv.write_text(fake)
    uv.chmod(0o755)
    env = dict(
        os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}",
        UV_PYTHON="3.12", UV_LINK_MODE="hardlink",
    )
    script = _build_readonly_fallback_script("pytest", str(project), ["."])

    def run(expect_sync):
        result = subprocess.run(
            ["sh", "-c", script], env=env, text=True, capture_output=True,
            timeout=15, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert ("VERIFIER_CHECK_PHASE: sync" in result.stderr) is expect_sync

    run(True)
    run(False)
    env["UV_PYTHON"] = "3.13"
    run(True)
    run(False)
    env["UV_LINK_MODE"] = "copy"
    run(True)
    run(False)
    uv.write_text(fake + "# changed executable\n")
    run(True)
    run(False)
    stamp = next(trusted_verifier_root.glob("*/fallback-u*/.uv_sync_stamp"))
    assert len(stamp.read_text().strip()) == 64

    # A legacy stamp is migrated once; identical inputs then reuse again.
    stamp.write_text("")
    run(True)
    run(False)

    # A changed installer during sync must not publish a success stamp.
    uv.write_text(fake.replace('if [ "$1" = sync ]; then', 'if [ "$1" = sync ]; then\n'
                              '  printf "# changed during sync\\n" >> "$0"'))
    failed = subprocess.run(
        ["sh", "-c", script], env=env, text=True, capture_output=True,
        timeout=15, check=False,
    )
    assert failed.returncode == 90, failed.stdout + failed.stderr
    assert "toolchain selection changed during sync" in failed.stderr
    assert "VERIFIER_CHECK_PHASE: execute" not in failed.stderr
    assert not stamp.exists()
    uv.write_text(fake)
    run(True)
    run(False)


@pytest.mark.parametrize("with_pyproject", [False, True])
def test_readonly_fallback_legacy_requirements_execute_without_source_mutation(
    tmp_path, trusted_verifier_root, with_pyproject
):
    """Both requirements-only and pyproject projects can check without uv.lock."""
    import os
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "legacy-project"
    project.mkdir()
    if with_pyproject:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "legacy"\nversion = "0.0.0"\nrequires-python = ">=3.12"\n',
            encoding="utf-8",
        )
    (project / "requirements.txt").write_text("pytest>=8\nruff>=0.11\n", encoding="utf-8")
    (project / "tests").mkdir()
    before = {
        path.relative_to(project): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }

    fake_bin = tmp_path / "legacy-fake-bin"
    fake_bin.mkdir()
    log_path = tmp_path / "legacy-uv.log"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf 'cwd=%s|env=%s|args=%s\\n' \"$PWD\" \"$UV_PROJECT_ENVIRONMENT\" \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = sync ]; then\n"
        "  mkdir -p \"$UV_PROJECT_ENVIRONMENT/bin\"\n"
        "  touch \"$UV_PROJECT_ENVIRONMENT/pyvenv.cfg\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "  chmod +x \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    script = _build_readonly_fallback_script("pytest", str(project), ["tests"])
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["UV_LOG"] = str(log_path)
    completed = subprocess.run(
        ["sh", "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout

    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert any("args=sync --all-extras --no-install-project" in line for line in calls)
    pip_call = next(line for line in calls if "args=pip install " in line)
    assert f"-r {project}/requirements.txt" in pip_call
    run_call = next(line for line in calls if "args=run " in line)
    assert f"cwd={project}|" in run_call
    assert "--no-sync pytest" in run_call

    def check_target(target):
        result = subprocess.run(
            ["sh", "-c", _build_readonly_fallback_script("pytest", str(project), [target])],
            env=env, text=True, capture_output=True, timeout=10, check=False,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        return sum(
            "args=sync " in line
            for line in log_path.read_text(encoding="utf-8").splitlines()
        )

    # Different target components with the same actual manifests reuse the
    # environment. Adding, editing, and removing a scoped manifest must not.
    app = project / "app"
    app.mkdir()
    assert check_target("app") == 1
    scoped = app / "requirements.txt"
    scoped.write_bytes((project / "requirements.txt").read_bytes())
    assert check_target("app") == 2
    scoped.write_text("pytest>=9\n", encoding="utf-8")
    assert check_target("app") == 3
    scoped.unlink()
    assert check_target("app") == 4
    assert check_target("tests") == 4

    after = {
        path.relative_to(project): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert not (project / ".venv").exists()
    assert not (project / "uv.lock").exists()


def test_target_scoped_requirement_paths_do_not_include_sibling_services():
    from mcp_client_tools import _verifier_requirement_paths

    paths = _verifier_requirement_paths(["master_server/tests/core/test_config.py"])
    assert "requirements-dev.txt" in paths
    assert "master_server/requirements.txt" in paths
    assert "master_server/requirements-dev.txt" in paths
    assert not any(path.startswith("payment_service/") for path in paths)
    assert _verifier_requirement_paths(["."]) == (
        "requirements.txt",
        "requirements-dev.txt",
        "requirements-test.txt",
        "docker/requirements.txt",
        "docker/requirements-dev.txt",
        "docker/requirements-test.txt",
    )


@pytest.mark.parametrize("targets", [["."], ["tests"], ["tests/test_graph.py"], ["client/src"]])
def test_docker_requirements_are_scoped_manifests(targets):
    """Projects whose CI installs `docker/requirements.txt` (deep-researcher,
    NOD master_server, gateway_client) must have that manifest visible to
    the verifier fallback; otherwise `uv sync` resolves an empty project
    and pytest fails on imports instead of a typed bootstrap diagnostic
    (#882 residual)."""
    from mcp_client_tools import _verifier_requirement_paths

    paths = _verifier_requirement_paths(targets)
    assert "docker/requirements.txt" in paths
    assert "docker/requirements-dev.txt" in paths
    assert "docker/requirements-test.txt" in paths
    # Sibling-service isolation is unchanged: only the requested scope's
    # docker/ manifest is added, never another component's.
    assert not any(path.startswith("payment_service/") for path in paths)


@pytest.mark.parametrize("root_metadata", [False, True])
def test_readonly_fallback_nested_requirements_resync_without_source_mutation(
    tmp_path, trusted_verifier_root, root_metadata
):
    """Only the requested service gets installed, and its manifest changes resync."""
    import os
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "monorepo"
    service = project / "master_server"
    sibling = project / "payment_service"
    (service / "tests").mkdir(parents=True)
    sibling.mkdir()
    if root_metadata:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "monorepo"\nversion = "0.0.0"\n', encoding="utf-8"
        )
        (project / "requirements-dev.txt").write_text("pytest>=8\n", encoding="utf-8")
    (service / "requirements.txt").write_text("pydantic==2.10.6\n", encoding="utf-8")
    (service / "requirements-dev.txt").write_text("fakeredis\n", encoding="utf-8")
    (sibling / "requirements.txt").write_text("not-requested\n", encoding="utf-8")
    before = {
        p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()
    }

    fake_bin = tmp_path / "fake-uv-bin"
    fake_bin.mkdir()
    log_path = tmp_path / "fake-uv.log"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf 'cwd=%s|args=%s\\n' \"$PWD\" \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = sync ]; then\n"
        "  mkdir -p \"$UV_PROJECT_ENVIRONMENT/bin\"\n"
        "  touch \"$UV_PROJECT_ENVIRONMENT/pyvenv.cfg\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "  chmod +x \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["UV_LOG"] = str(log_path)

    def run(target):
        script = _build_readonly_fallback_script("pytest", str(project), [target])
        result = subprocess.run(
            ["sh", "-c", script], env=env, capture_output=True,
            text=True, check=False, timeout=10,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        return log_path.read_text(encoding="utf-8").splitlines()

    if not root_metadata:
        # A service-only manifest is selected only by an explicit target.
        # Full-root checks must not guess among sibling dependency graphs.
        rejected = subprocess.run(
            ["sh", "-c", _build_readonly_fallback_script("pytest", str(project), ["."])],
            env=env, capture_output=True, text=True, check=False, timeout=10,
        )
        assert rejected.returncode == 90
        assert "VERIFIER_BOOTSTRAP_FAILED" in rejected.stderr
        assert not log_path.exists()

    log = run("master_server/tests/test_config.py")
    assert any(f"-r {service}/requirements.txt" in line for line in log)
    assert any(f"-r {service}/requirements-dev.txt" in line for line in log)
    assert not any(str(sibling / "requirements.txt") in line for line in log)
    first_syncs = sum("args=sync " in line for line in log)
    assert first_syncs == 1
    log = run("master_server/tests/test_config.py")
    assert sum("args=sync " in line for line in log) == first_syncs

    (service / "requirements.txt").write_text("pydantic==2.10.6\nuvloop\n", encoding="utf-8")
    log = run("master_server/tests/test_config.py")
    assert sum("args=sync " in line for line in log) == first_syncs + 1

    log = run("payment_service/tests/test_api.py")
    assert sum("args=sync " in line for line in log) == first_syncs + 2
    assert any(f"-r {sibling}/requirements.txt" in line for line in log)
    after = {
        p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()
    }
    expected = dict(before)
    expected[service.relative_to(project) / "requirements.txt"] = (
        b"pydantic==2.10.6\nuvloop\n"
    )
    assert after == expected
    assert not (project / "uv.lock").exists()
    assert not (project / ".venv").exists()


@pytest.mark.parametrize("link_mode", ["copy", "clone", "hardlink"])
def test_real_uv_cross_checkout_wheel_reuse(
    tmp_path, trusted_verifier_root, link_mode, capsys,
):
    """Production copy runner and direct uv negative controls for link modes."""
    import json
    import subprocess
    import time
    import zipfile

    from mcp_client_tools import _build_readonly_fallback_script, _verifier_project_root

    if shutil.which("uv") is None:
        pytest.skip("actual uv executable required")
    # Keep cache and environments on the same filesystem: a cross-device
    # fallback would hide the hardlink aliasing risk we intend to exercise.
    cache = trusted_verifier_root / "isolated-wheel-cache"
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel = wheels / "verifier_reuse_fixture-1.0-py3-none-any.whl"
    dist = "verifier_reuse_fixture-1.0.dist-info"
    payload = b"fixture-data" * 32768
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("verifier_reuse_fixture.py", "def main(): print('REUSE_FIXTURE_OK')\n")
        archive.writestr("verifier_reuse_payload.bin", payload)
        archive.writestr(f"{dist}/METADATA", "Metadata-Version: 2.1\nName: verifier-reuse-fixture\nVersion: 1.0\n")
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/entry_points.txt", "[console_scripts]\npytest = verifier_reuse_fixture:main\n")
        archive.writestr(f"{dist}/RECORD", "")
    env = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    env.update(
        UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_NO_INDEX="1",
        UV_NO_CONFIG="1", UV_LINK_MODE="hardlink" if link_mode == "copy" else link_mode,
        UV_CACHE_DIR=str(cache),
        UV_FIND_LINKS=str(wheels), UV_PYTHON=sys.executable,
    )

    elapsed_ms = []

    def run(project):
        before = {path.name: path.read_bytes() for path in project.iterdir()}
        script = _build_readonly_fallback_script("pytest", str(project), ["."])
        start = time.monotonic_ns()
        if link_mode == "copy":
            result = subprocess.run(
                ["sh", "-c", script], env=env, text=True, capture_output=True,
                timeout=30, check=False,
            )
        else:
            # Exercise deliberately unsafe modes only via direct fixture uv,
            # never by disabling the production runner's copy admission.
            root = Path(_verifier_project_root(str(project)))
            venv = root / f"fallback-u{os.geteuid()}-{pwd.getpwuid(os.geteuid()).pw_name}" / ".venv"
            venv.parent.mkdir(parents=True, mode=0o700)
            commands = [
                ["uv", "venv", "--python", sys.executable, str(venv)],
                ["uv", "pip", "install", "--link-mode", link_mode, "--python",
                 str(venv / "bin/python3"), "-r", str(project / "requirements.txt")],
                [str(venv / "bin/pytest")],
            ]
            outputs = []
            for command in commands:
                result = subprocess.run(
                    command, cwd=project, env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
                )
                assert result.returncode == 0, result.stdout
                outputs.append(result.stdout)
            result.stdout = "\n".join(outputs)
            result.stderr = ""
        elapsed_ms.append((time.monotonic_ns() - start) // 1_000_000)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "REUSE_FIXTURE_OK" in result.stdout
        assert {path.name: path.read_bytes() for path in project.iterdir()} == before
        return result

    store = tmp_path / ".mcp-candidate-clones"
    store.mkdir()
    first, second = store / "candidate-a", store / "candidate-b"
    for project in (first, second):
        project.mkdir()
        (project / "requirements.txt").write_text("verifier-reuse-fixture==1.0\n")
    cold = run(first)
    cached, = cache.rglob("verifier_reuse_payload.bin")
    initial = cached.stat()
    warm = run(second)
    assert "Prepared 1 package" in cold.stdout
    assert "Prepared 1 package" not in warm.stdout
    assert list(cache.rglob("verifier_reuse_payload.bin")) == [cached]
    final = cached.stat()
    assert (initial.st_dev, initial.st_ino, initial.st_mtime_ns) == (
        final.st_dev, final.st_ino, final.st_mtime_ns,
    )
    installed = []
    for project in (first, second):
        root, = trusted_verifier_root.glob(project.name + "-*")
        file, = root.glob("fallback-u*/.venv/lib/python*/site-packages/verifier_reuse_payload.bin")
        installed.append(file)
    a, b = installed
    assert a.stat().st_dev == b.stat().st_dev == cached.stat().st_dev
    assert a.read_bytes() == b.read_bytes() == cached.read_bytes() == payload
    # Only copy is qualified for a reusable mutable checkout environment.
    # Clone is deliberately observational: on a filesystem without reflink
    # support uv can fall back to hardlinks. Never treat its name as proof
    # of isolation. Record actual file identity rather than assuming mode.
    def identity(path):
        value = path.stat()
        return value.st_dev, value.st_ino

    a_id, b_id, cache_id = map(identity, (a, b, cached))
    if link_mode == "copy":
        assert len({a_id, b_id, cache_id}) == 3
    a.write_bytes(b"changed")
    assert b.read_bytes() == (b"changed" if a_id == b_id else payload)
    assert cached.read_bytes() == (b"changed" if a_id == cache_id else payload)
    if link_mode == "copy":
        # Warm cache reuse did not alias either writable installation.
        assert b.read_bytes() == cached.read_bytes() == payload

        # Qualify the actual terminal-verifier primitive with generated uv
        # environments. This fixture owns all sources; it is not the Git
        # delivery/registry admission transaction or a production GC run.
        from examples.mcp_server.verifier_storage import (
            terminal_verifier_lease,
            verifier_project_root,
        )

        def allocated(path):
            seen = set()
            total = 0
            for entry in (path, *path.rglob("*")):
                value = entry.lstat()
                key = (value.st_dev, value.st_ino)
                if key not in seen:
                    total += value.st_blocks * 512
                    seen.add(key)
            return total

        # Restore the first private fixture installation so every peak
        # measures the same dependency payload.
        # Actual legacy hardlink migration, with unchanged source and stamp.
        # The production runner must observe the alias even on a warm hit.
        a.unlink()
        os.link(cached, a)
        assert a.stat().st_ino == cached.stat().st_ino
        migrated = run(first)
        migration_ms = elapsed_ms.pop()
        assert "VERIFIER_SYNC_RECOVERED" in migrated.stderr
        assert a.stat().st_ino != cached.stat().st_ino
        assert a.read_bytes() == b.read_bytes() == cached.read_bytes() == payload
        cache_bytes = allocated(cache)
        cache_breakdown_before = {path.name: allocated(path) for path in cache.iterdir()}
        cache_totals = []
        peaks = []
        residuals = []
        retained_totals = []

        def reclaim(project):
            root = Path(verifier_project_root(str(project)))
            lock = root / ".sync.lock"
            inode = lock.stat().st_ino
            peaks.append(allocated(root))
            with terminal_verifier_lease(project) as lease:
                assert lease.state == "locked"
                assert lease.reclaim(project) == {
                    "state": "deferred_unsafe", "removed_trees": 0,
                }
                # Only test-owned, exact source; never an actual checkout.
                (project / "requirements.txt").unlink()
                project.rmdir()
                result = lease.reclaim(project)
                assert result["state"] == "reclaimed"
                assert result["removed_trees"] >= 1
                assert lease.reclaim(project) == {
                    "state": "reclaimed", "removed_trees": 0,
                }
            assert lock.stat().st_ino == inode
            assert not list(root.rglob(".venv"))
            assert not list(root.rglob(".pycache"))
            assert cached.read_bytes() == payload
            residuals.append(allocated(root))
            assert residuals[-1] < peaks[-1]
            retained_totals.append(sum(residuals))
            cache_totals.append(allocated(cache))

        # A/B simultaneously live before the first reclaim; then 8 fresh
        # independent checkout identities against the same prepared wheel.
        reclaim(first)
        assert b.read_bytes() == payload
        reclaim(second)
        for index in range(8):
            project = store / f"candidate-cycle-{index}"
            project.mkdir()
            (project / "requirements.txt").write_text("verifier-reuse-fixture==1.0\n")
            result = run(project)
            assert "Prepared 1 package" not in result.stdout
            assert list(cache.rglob("verifier_reuse_payload.bin")) == [cached]
            file, = Path(verifier_project_root(str(project))).rglob("verifier_reuse_payload.bin")
            assert file.stat().st_nlink == 1
            assert file.stat().st_ino != cached.stat().st_ino
            assert file.read_bytes() == payload
            reclaim(project)
        assert len(residuals) == 10
        # Prepared payload is immutable across cycles; uv can retain small
        # per-project metadata even when it reuses the actual wheel.
        observed = cached.stat()
        assert (observed.st_dev, observed.st_ino, observed.st_mtime_ns) == (
            initial.st_dev, initial.st_ino, initial.st_mtime_ns,
        )
        assert sum(residuals) < sum(peaks)
        # Report actual allocated directory blocks, not unique extents or
        # global disk delta. Stable wheel storage does not mean total zero
        # growth: lock/metadata roots intentionally survive reclamation.
        with capsys.disabled():
            print("VERIFIER_REUSE_CYCLES " + json.dumps({
                "cycles": len(residuals),
                "cache_allocated_bytes_after_ab": cache_bytes,
                "cache_allocated_bytes_per_cycle": cache_totals,
                "cache_breakdown_before": cache_breakdown_before,
                "cache_breakdown_after": {path.name: allocated(path) for path in cache.iterdir()},
                "cold_ms": elapsed_ms[0],
                "legacy_migration_ms": migration_ms,
                "warm_ms": elapsed_ms[1:],
                "peak_allocated_bytes_per_root": peaks,
                "residual_allocated_bytes_per_root": residuals,
                "cumulative_residual_bytes": retained_totals,
                "sum_per_root_allocated_reduction_bytes": sum(peaks) - sum(residuals),
            }, sort_keys=True))


def test_real_uv_hash_pinned_wheelhouse_without_persistent_cache(
    tmp_path, capsys,
):
    """Qualify the offline consumer primitive before adding a trusted image producer."""
    import hashlib
    import json
    import subprocess
    import time
    import zipfile
    from dataclasses import replace

    from examples.mcp_server.verifier_wheelhouse import (
        WheelhouseIdentity,
        build_offline_install_plan,
        observe_wheel_index,
    )

    uv_path = shutil.which("uv")
    if uv_path is None:
        pytest.skip("actual uv executable required")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    cache = tmp_path / "persistent-uv-cache"
    cache.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    payload = b"immutable-dependency" * 32768
    records = []
    for name in ("wheelhouse_dependency", "wheelhouse_consumer"):
        wheel = wheelhouse / f"{name}-1.0-py3-none-any.whl"
        dist = f"{name}-1.0.dist-info"
        metadata = f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: 1.0\n"
        with zipfile.ZipFile(wheel, "w") as archive:
            if name == "wheelhouse_consumer":
                metadata += "Requires-Dist: wheelhouse-dependency==1.0\n"
                archive.writestr(
                    f"{name}.py",
                    "from wheelhouse_dependency import VALUE\n",
                )
            else:
                archive.writestr(f"{name}.py", "VALUE = 'WHEELHOUSE_OK'\n")
                archive.writestr("wheelhouse_payload.bin", payload)
            archive.writestr(f"{dist}/METADATA", metadata)
            archive.writestr(
                f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            archive.writestr(f"{dist}/RECORD", "")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        records.append(f"{name.replace('_', '-')}==1.0 --hash=sha256:{digest}\n")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("".join(records))
    expected = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in wheelhouse.iterdir()}
    manifest_sha = hashlib.sha256(requirements.read_bytes()).hexdigest()

    # Fixture-only descriptor; the real producer must attest the base
    # image, complete dependency inputs and runtime. Never publish this key.
    identity = WheelhouseIdentity(
        trust_domain="fixture:no-production",
        effective_inputs_sha256=manifest_sha,
        requirements_sha256=manifest_sha,
        wheel_index_sha256=observe_wheel_index(wheelhouse, requirements.read_bytes(), manifest_sha),
        base_image_sha256="0" * 64,
        python_runtime_sha256=hashlib.sha256(sys.version.encode()).hexdigest(),
        installer_sha256=hashlib.sha256(Path(uv_path).read_bytes()).hexdigest(),
        selection=(),
    )
    expected_key = identity.key()

    # The fixture directory belongs to the test UID. Mode bits are not a
    # security boundary; production must mount the artifact read-only.
    # No production cache, network, or privileged mount is involved.
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    env.update(
        UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
        UV_CACHE_DIR=str(cache), TMPDIR=str(scratch),
    )

    def call(args, *, content=None):
        return subprocess.run(
            args, env=env, input=content, text=True, capture_output=True,
            timeout=30, check=False,
        )

    def install(root, *, manifest=requirements):
        content = manifest.read_bytes()
        selected = identity if manifest == requirements else replace(
            identity, requirements_sha256=hashlib.sha256(content).hexdigest(),
        )
        plan = build_offline_install_plan(
            uv=Path(uv_path), python=Path(sys.executable),
            wheelhouse=wheelhouse, destination=root, content=content,
            identity=selected,
            expected_key=expected_key if manifest == requirements else selected.key(),
        )
        created = call(plan.create_argv)
        assert created.returncode == 0, created.stdout + created.stderr
        return call(plan.install_argv, content=plan.requirements.decode("ascii"))

    def snapshot():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in wheelhouse.iterdir()}

    def allocated(root):
        return sum(p.lstat().st_blocks * 512 for p in (root, *root.rglob("*")))

    roots = []
    timings = []
    cache_before = allocated(cache)
    artifact_before = allocated(wheelhouse)
    for index in range(10):
        root = tmp_path / f"environment-{index}"
        started = time.monotonic_ns()
        result = install(root)
        timings.append((time.monotonic_ns() - started) // 1_000_000)
        assert result.returncode == 0, result.stdout + result.stderr
        checked = call([str(root / "bin/python3"), "-I", "-c",
                        "import wheelhouse_consumer; print(wheelhouse_consumer.VALUE)"])
        assert checked.returncode == 0, checked.stdout + checked.stderr
        assert checked.stdout.strip() == "WHEELHOUSE_OK"
        installed, = root.rglob("wheelhouse_payload.bin")
        assert installed.stat().st_nlink == 1
        assert installed.read_bytes() == payload
        installed.write_bytes(b"private-mutation")
        assert snapshot() == expected
        roots.append(root)
        if index > 0:
            previous, = roots[-2].rglob("wheelhouse_payload.bin")
            assert previous.read_bytes() == b"private-mutation"
            assert previous.stat().st_ino != installed.stat().st_ino
            shutil.rmtree(roots[-2])
        assert not list(cache.iterdir()), "no-cache must not retain interpreter metadata"
        assert not list(scratch.iterdir()), "uv transient cache must be removed after normal exit"
    shutil.rmtree(roots[-1])
    assert allocated(cache) == cache_before
    assert allocated(wheelhouse) == artifact_before

    # Missing transitive pin cannot fall back to a live index or sdist.
    incomplete = tmp_path / "incomplete.txt"
    incomplete.write_text(records[1])
    with pytest.raises(ValueError, match="exact pin"):
        install(tmp_path / "incomplete-env", manifest=incomplete)
    assert not (tmp_path / "incomplete-env").exists()

    # Retain an actual uv negative control after preflight, to exercise
    # defense in depth if an admitted artifact is subsequently corrupted.
    tampered_root = tmp_path / "tampered-env"
    plan = build_offline_install_plan(
        uv=Path(uv_path), python=Path(sys.executable), wheelhouse=wheelhouse,
        destination=tampered_root, content=requirements.read_bytes(),
        identity=identity, expected_key=expected_key,
    )

    # A different valid wheel with the same filename/version must not be
    # admitted under the old hash. Test valid ZIP replacement, not just
    # malformed archive handling.
    wheel = wheelhouse / "wheelhouse_dependency-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("tampered.txt", b"changed")
    assert snapshot() != expected
    with pytest.raises(ValueError, match="hash"):
        install(tampered_root)
    assert not tampered_root.exists()
    created = call(plan.create_argv)
    assert created.returncode == 0, created.stdout + created.stderr
    result = call(plan.install_argv, content=plan.requirements.decode("ascii"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "hash" in result.stderr.lower(), result.stdout + result.stderr
    assert not list((tmp_path / "tampered-env").rglob("wheelhouse_payload.bin"))
    assert not list(cache.iterdir())
    assert not list(scratch.iterdir())

    with capsys.disabled():
        print("VERIFIER_WHEELHOUSE_NO_CACHE " + json.dumps({
            "cycles": len(timings),
            "install_ms": timings,
            "artifact_allocated_bytes": artifact_before,
            "persistent_cache_before": cache_before,
            "persistent_cache_after": allocated(cache),
            "missing_transitive_pin_refused": True,
            "tampered_wheel_refused": True,
        }, sort_keys=True))


@pytest.mark.parametrize("directive", ["-r", "--requirement", "-c", "--constraint"])
def test_real_uv_requirements_include_change_invalidates_cached_environment(
    tmp_path, trusted_verifier_root, directive,
):
    """Use real uv, local wheel fixtures and no index/network dependencies."""
    import subprocess
    import zipfile

    from mcp_client_tools import _build_readonly_fallback_script

    if shutil.which("uv") is None:
        pytest.skip("actual uv executable required")
    project = tmp_path / "requirements-project"
    project.mkdir()
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    for version in ("1.0", "2.0"):
        dist = f"verifier_fixture-{version}.dist-info"
        with zipfile.ZipFile(wheels / f"verifier_fixture-{version}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(
                "verifier_fixture.py",
                "def main():\n"
                "    import os\n"
                "    from pathlib import Path\n"
                "    payload = Path(__file__).with_name('verifier_fixture_payload.py')\n"
                "    os.utime(payload, (1735689600, 1735689600))\n"
                "    print('FIXTURE_SOURCE=' + payload.read_text().strip())\n"
                "    from verifier_fixture_payload import VERSION\n"
                "    print('FIXTURE_VERSION=' + VERSION)\n",
            )
            # Deliberately equal length and mtime after import, as can occur
            # when two wheel versions are installed in the same second.
            wheel.writestr("verifier_fixture_payload.py", f"VERSION = '{version}'\n")
            wheel.writestr(
                f"{dist}/METADATA",
                f"Metadata-Version: 2.1\nName: verifier-fixture\nVersion: {version}\n",
            )
            wheel.writestr(
                f"{dist}/WHEEL",
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            # A tiny deterministic stand-in check; real uv installs/launches it.
            wheel.writestr(f"{dist}/entry_points.txt", "[console_scripts]\npytest = verifier_fixture:main\n")
            wheel.writestr(f"{dist}/RECORD", "")
    top = project / "requirements.txt"
    nested = project / "selected.txt"
    is_constraint = directive in {"-c", "--constraint"}
    top_content = (
        f"verifier-fixture\n{directive} selected.txt\n"
        if is_constraint else f"{directive} selected.txt\n"
    )
    top.write_text(top_content, encoding="utf-8")

    def selection(version):
        if is_constraint:
            return f"verifier-fixture=={version}\n"
        return str(wheels / f"verifier_fixture-{version}-py3-none-any.whl") + "\n"

    nested.write_text(selection("1.0"), encoding="utf-8")
    script = _build_readonly_fallback_script("pytest", str(project), ["."])
    env = dict(
        os.environ, UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
        UV_NO_INDEX="1", UV_LINK_MODE="copy", UV_FIND_LINKS=str(wheels),
    )

    def run():
        before = {path.name: path.read_bytes() for path in project.iterdir()}
        result = subprocess.run(
            ["sh", "-c", script], env=env, text=True, capture_output=True,
            timeout=30, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert {path.name: path.read_bytes() for path in project.iterdir()} == before
        return result

    first = run()
    assert "FIXTURE_VERSION=1.0" in first.stdout
    fallback = next(trusted_verifier_root.glob("*/fallback-u*"))
    # Simulate a pre-existing, owned fallback root with inherited group
    # write permissions. Migration must not refuse a valid old environment.
    fallback.chmod(stat.S_IMODE(fallback.stat().st_mode) | 0o020)
    nested.write_text(selection("2.0"), encoding="utf-8")
    second = run()
    assert "FIXTURE_SOURCE=VERSION = '2.0'" in second.stdout
    assert "FIXTURE_VERSION=2.0" in second.stdout, second.stdout + second.stderr
    assert "VERIFIER_CHECK_PHASE: sync" in second.stderr
    assert top.read_text(encoding="utf-8") == top_content
    assert not fallback.stat().st_mode & 0o022

    # A symlink at the owned bytecode-cache path must fail closed, not
    # redirect cache invalidation or Python writes to another directory.
    cache = fallback / ".pycache"
    assert cache.is_dir()
    cache.rename(fallback / ".saved-pycache")
    sentinel = tmp_path / "unrelated-cache"
    sentinel.mkdir()
    (sentinel / "keep").write_text("unchanged", encoding="utf-8")
    cache.symlink_to(sentinel, target_is_directory=True)
    rejected = subprocess.run(
        ["sh", "-c", script], env=env, text=True, capture_output=True,
        timeout=15, check=False,
    )
    assert rejected.returncode == 90, rejected.stdout + rejected.stderr
    assert "VERIFIER_ROOT_UNSAFE: invalid fallback bytecode cache" in rejected.stderr
    assert (sentinel / "keep").read_text(encoding="utf-8") == "unchanged"
    assert cache.is_symlink()


@pytest.mark.parametrize("locked", [False, True])
def test_readonly_fallback_does_not_reuse_interrupted_sync_after_source_revert(
    tmp_path, trusted_verifier_root, locked,
):
    """A previous success stamp must not bless a partly mutated environment."""
    import os
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "interrupted-fallback"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\n', encoding="utf-8",
    )
    manifest = project / ("uv.lock" if locked else "requirements.txt")
    old = "version = 1\n" if locked else "pytest==8.3.3\n"
    new = "version = 2\n" if locked else "pytest==9.1.1\n"
    manifest.write_text(old, encoding="utf-8")
    (project / "tests").mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "case \"$1\" in\n"
        "  sync)\n"
        "    mkdir -p \"$UV_PROJECT_ENVIRONMENT/bin\"\n"
        "    touch \"$UV_PROJECT_ENVIRONMENT/pyvenv.cfg\"\n"
        "    printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "    chmod +x \"$UV_PROJECT_ENVIRONMENT/bin/python3\"\n"
        "    printf 'sync\\n' >> \"$UV_LOG\"\n"
        "    if [ \"$FAIL_PHASE\" = sync ]; then\n"
        "      touch \"$UV_PROJECT_ENVIRONMENT/partial\"; exit 7\n"
        "    fi\n"
        "    rm -f \"$UV_PROJECT_ENVIRONMENT/partial\" ;;\n"
        "  pip)\n"
        "    if [ \"$FAIL_PHASE\" = pip ]; then\n"
        "      touch \"$UV_PROJECT_ENVIRONMENT/partial\"; exit 7\n"
        "    fi ;;\n"
        "  run) test ! -e \"$UV_PROJECT_ENVIRONMENT/partial\" ;;\n"
        "  *) exit 99 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    log = tmp_path / "sync.log"
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["UV_LOG"] = str(log)
    script = _build_readonly_fallback_script("pytest", str(project), ["tests"])

    def run(fail_phase=""):
        return subprocess.run(
            ["sh", "-c", script], env={**env, "FAIL_PHASE": fail_phase},
            capture_output=True, text=True, timeout=10, check=False,
        )

    initial = run()
    assert initial.returncode == 0, initial.stderr
    manifest.write_text(new, encoding="utf-8")
    interrupted = run("sync" if locked else "pip")
    assert interrupted.returncode == 7, interrupted.stderr
    manifest.write_text(old, encoding="utf-8")
    # The source bytes match the OLD successful snapshot again, but the
    # environment was partially modified by the failed update.
    recovered = run()
    assert recovered.returncode == 0, recovered.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["sync", "sync", "sync"]
    reused = run()
    assert reused.returncode == 0, reused.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["sync", "sync", "sync"]
    assert manifest.read_text(encoding="utf-8") == old
    assert not (project / ".venv").exists()
    assert (project / "uv.lock").exists() is locked


@pytest.mark.parametrize("root_metadata", [False, True])
def test_readonly_fallback_rejects_symlinked_scoped_requirements(
    tmp_path, trusted_verifier_root, root_metadata
):
    """Subproject manifest selection must not read requirements outside source."""
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script

    project = tmp_path / "scoped-project"
    service = project / "master_server"
    service.mkdir(parents=True)
    if root_metadata:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "scoped-project"\nversion = "0.0.0"\n', encoding="utf-8"
        )
    outside = tmp_path / "external-credentials"
    outside.write_text("not-a-dependency\n", encoding="utf-8")
    (service / "requirements.txt").symlink_to(outside)

    script = _build_readonly_fallback_script(
        "pytest", str(project), ["master_server/tests/test_config.py"]
    )
    result = subprocess.run(
        ["sh", "-c", script], text=True, capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 90
    assert "VERIFIER_ROOT_UNSAFE" in (result.stderr + result.stdout)
    assert outside.read_text(encoding="utf-8") == "not-a-dependency\n"
    assert not (project / "uv.lock").exists()


def test_readonly_fallback_without_dependency_manifest_fails_typed(
    tmp_path, trusted_verifier_root
):
    """A missing requirements/pyproject contract cannot be reported as a test failure."""
    import os
    import subprocess

    from mcp_client_tools import _build_readonly_fallback_script, _classify_env_failure

    project = tmp_path / "missing-dependencies"
    project.mkdir()
    (project / "tests").mkdir()
    script = _build_readonly_fallback_script("pytest", str(project), ["tests"])
    completed = subprocess.run(
        ["sh", "-c", script],
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 90
    assert "VERIFIER_BOOTSTRAP_FAILED" in completed.stderr
    assert _classify_env_failure(completed.stderr, completed.returncode) == (
        "VERIFIER_BOOTSTRAP_FAILED"
    )
    assert list(project.iterdir()) == [project / "tests"]


@pytest.mark.parametrize(("source", "expected"), [("answer = 42\n", 0), ("print(undefined_name)\n", 1)])
def test_standalone_ruff_uses_installed_tool_without_uvx(
    tmp_path, trusted_verifier_root, source, expected
):
    """Run the actual fallback shell and installed Ruff, not a mock linter."""
    import subprocess

    from mcp_client_tools import _build_standalone_fallback_script

    ruff = shutil.which("ruff")
    assert ruff is not None, "the native dev environment must contain Ruff"
    project = tmp_path / "source"
    project.mkdir()
    target = project / "sample.py"
    target.write_text(source, encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name in ("uv", "uvx"):
        trap = fake_bin / name
        trap.write_text("#!/bin/sh\nexit 77\n", encoding="utf-8")
        trap.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{Path(ruff).parent}{os.pathsep}{env['PATH']}"
    result = subprocess.run(
        ["sh", "-c", _build_standalone_fallback_script("ruff", str(project), ["sample.py"])],
        env=env, text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert "ruff " in result.stdout
    assert "VERIFIER_STANDALONE_TOOL: ruff" in result.stderr
    assert "project CI equivalence unverified" in result.stderr
    assert "VERIFIER_CHECK_PHASE: execute" in result.stderr
    if expected:
        assert "F821" in result.stdout
    assert target.read_text(encoding="utf-8") == source
    assert sorted(p.name for p in project.iterdir()) == ["sample.py"]


def test_standalone_ruff_unusable_binary_is_typed_without_check(
    tmp_path, trusted_verifier_root
):
    """An unusable installed tool must not trigger floating uvx resolution."""
    import subprocess

    from mcp_client_tools import _build_standalone_fallback_script, _fallback_result

    project = tmp_path / "source"
    project.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ruff = fake_bin / "ruff"
    ruff.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
    ruff.chmod(0o755)
    for name in ("uv", "uvx"):
        trap = fake_bin / name
        trap.write_text("#!/bin/sh\nexit 77\n", encoding="utf-8")
        trap.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    result = subprocess.run(
        ["sh", "-c", _build_standalone_fallback_script("ruff", str(project), ["."])],
        env=env, text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 90, result.stdout + result.stderr
    assert "VERIFIER_CHECK_PHASE: execute" not in result.stderr
    response = _fallback_result("ruff", "run_ruff", {
        "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
    })
    assert response["error"]["code"] == "VERIFIER_BOOTSTRAP_FAILED"
    assert response["result"]["outcome"] == "error"
    assert response["error"]["retryable"] is False


class _MockJobClient:
    """Mock gateway client that returns canned job responses.
    
    First execute_raw must be 'command -v uv' → exit 0 (uv present).
    Second execute_raw is the tool command → uses tool_exit_code.
    """

    def __init__(self, tool_exit_code: int, stdout: str = "", stderr: str = ""):
        self._calls: list[str] = []
        self._tool_exit = tool_exit_code
        self._stdout = stdout
        self._stderr = stderr

    def execute_raw(self, cmd: str, **kw) -> dict:
        self._calls.append(cmd)
        if cmd == "command -v uv":
            return {"job_id": "j0"}
        return {"job_id": "j1"}

    def wait_job(self, job_id: str, **kw) -> dict:
        if job_id == "j0":
            return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
        return {
            "exit_code": self._tool_exit,
            "stdout": self._stdout,
            "stderr": self._stderr,
            "execution_duration_ms": 123,
            "job_id": "j1",
        }

    @property
    def calls(self) -> list[str]:
        return self._calls


class TestRunUvToolContract:
    """Regression tests for the _run_uv_tool response contract.
    
    exit_code=0 → tool_success(ok=True, result={outcome, exit_code, ...})
    exit_code=1 → tool_error(ok=False, result={outcome, exit_code, ...})
    """

    def _make_mock(self, exit_code=0, stdout="", stderr="", with_fallback=False):
        """Create a mock client with controlled tool exit_code.
        
        First execute_raw('command -v uv') → uv found.
        Second execute_raw(tool) → controlled exit_code + output.
        When with_fallback=True, also has execute_project_script.
        """
        class _Mock:
            def __init__(self):
                self._phase = 0
            def execute_raw(self, cmd, **kw):
                self._phase += 1
                return {"job_id": f"j{self._phase}"}
            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": exit_code,
                    "stdout": stdout,
                    "stderr": stderr,
                    "execution_duration_ms": 123,
                    "job_id": job_id,
                }
            def execute_project_script(self, proj, script, timeout_s=300):
                return {
                    "exit_code": exit_code,
                    "stdout": stdout,
                    "stderr": stderr,
                    "execution_duration_ms": 456,
                    "job_id": "j-fallback",
                }
        return _Mock()

    def test_pytest_success(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(exit_code=0, stdout="OK", stderr="")
        result = _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["."])
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["exit_code"] == 0
        assert result["result"]["stdout"] == "OK"
        assert result["error"] is None

    def test_primary_readonly_source_skips_editable_package_build(self):
        from mcp_client_tools import _build_primary_script

        script = _build_primary_script("pytest", "/project", ["tests"])

        assert "PROJECT_DIR=/project" in script
        assert 'if [ ! -w "$PROJECT_DIR" ]; then' in script
        assert 'for metadata_dir in "$PROJECT_DIR"/*.egg-info "$PROJECT_DIR"/src/*.egg-info; do' in script
        assert 'if [ -d "$metadata_dir" ] && [ ! -w "$metadata_dir" ]; then' in script
        assert 'verifier_uv uv sync --frozen --all-extras --no-install-project' in script
        assert 'UV_RUN_SYNC_FLAG="--no-sync"' in script
        assert "uv run --frozen --all-extras --no-sync --directory /project" in script
        assert script.index("VERIFIER_CHECK_PHASE: sync") < script.index("VERIFIER_CHECK_PHASE: execute")
        assert "uv run --frozen --all-extras --no-install-project" not in script

    @pytest.mark.parametrize(
        ("pytest_prefix", "expected_code"),
        [
            ("", "VERIFIER_ENV_UNAVAILABLE"),
            ("============================= test session starts ==============================\ncollected 1 item\n", "CHECK_FAILED"),
        ],
    )
    def test_uv_editable_egginfo_build_failure_is_not_a_failed_test(
        self, monkeypatch, pytest_prefix, expected_code
    ):
        from mcp_client_tools import _run_uv_tool

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)

        class FakeClient:
            def __init__(self):
                self.commands = []

            def execute_raw(self, command, **kwargs):
                self.commands.append(command)
                return {"job_id": f"job{len(self.commands)}"}

            def wait_job(self, job_id, **kwargs):
                if job_id == "job1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 1,
                    "job_id": job_id,
                    "stderr": "VERIFIER_LOCK_ACQUIRED: scope=test waited_s=0\nVERIFIER_CHECK_PHASE: execute\n",
                    "stdout": pytest_prefix + (
                        "   Building nod-gateway-client @ file://.\n"
                        "  × Failed to build `nod-gateway-client @ file://.`\n"
                        "  ├─▶ The build backend returned an error\n"
                        "  ╰─▶ Call to `setuptools.build_meta.build_editable` failed (exit status: 1)\n"
                        "      error: Cannot update time stamp of directory 'nod_gateway_client.egg-info'\n"
                    ),
                }

            def execute_project_script(self, *args, **kwargs):
                raise AssertionError("A failed test may not be re-executed")

        client = FakeClient()
        response = _run_uv_tool(
            client, "gateway_client", "pytest", "run_pytest", target=["tests/unit"]
        )

        assert response["ok"] is False
        assert response["error"]["code"] == expected_code
        assert len(client.commands) == 2

    def test_pytest_failure(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(exit_code=1, stdout="FAILED_TEST", stderr="1 failed")
        result = _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["."])
        assert result["ok"] is False
        assert result["result"]["outcome"] == "failed"
        assert result["result"]["exit_code"] == 1
        assert result["result"]["stdout"] == "FAILED_TEST"
        assert result["result"]["stderr"] == "1 failed"
        assert result["error"]["code"] == "CHECK_FAILED"

    def test_mypy_success(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(exit_code=0, stdout="Success: no issues")
        result = _run_uv_tool(client, "proj", "mypy", "run_mypy", target=["."])
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["exit_code"] == 0

    def test_mypy_failure(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(exit_code=1, stdout="", stderr="found 3 errors")
        result = _run_uv_tool(client, "proj", "mypy", "run_mypy", target=["."])
        assert result["ok"] is False
        assert result["result"]["outcome"] == "failed"
        assert result["result"]["exit_code"] == 1
        assert result["result"]["stderr"] == "found 3 errors"
        assert result["error"]["code"] == "CHECK_FAILED"

    def test_mypy_exit_2_preserves_stdout_stderr_through_run_tool(self, monkeypatch):
        """Regression: run_mypy exit 2 (TOOL_EXECUTION_FAILED) must keep
        stdout/stderr in the result all the way through run_tool. The
        wrapper used to rebuild a bare tool_error without result, hiding
        the reason a diagnostic tool failed."""
        from mcp_client_tools import run_mypy

        from examples.mcp_server.server import run_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(
            exit_code=2,
            stdout="error: cannot find module 'app'\n",
            stderr="mypy: fatal error\n",
        )

        result = run_tool(
            tool="run_mypy",
            title="run mypy",
            fn=lambda: run_mypy(client, "proj", ["."]),
            success_text="Ran project mypy.",
        )

        assert result.get("ok") is False
        assert result.get("error", {}).get("code") == "TOOL_EXECUTION_FAILED"
        assert result.get("error", {}).get("message") == "mypy exit code 2"
        assert result["result"]["exit_code"] == 2
        assert result["result"]["stdout"] == "error: cannot find module 'app'\n"
        assert result["result"]["stderr"] == "mypy: fatal error\n"

    def test_validation_error_still_returns_ok_false(self, monkeypatch):
        """Validation errors (invalid target) must use tool_error, not break run_tool."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock()
        result = _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["../escape"])
        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"

    def test_fallback_success_structure(self, monkeypatch):
        """Read-only fallback returns tool_success with same shape as normal path."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script",
            lambda *a: "echo ok",
        )
        class _FB:
            def __init__(self):
                self._n = 0
            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}
            def wait_job(self, job_id, **kw):
                if job_id in ("j0", "j1"):
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 1, "stdout": "", "stderr": "read-only file system"}
            def execute_project_script(self, proj, script, timeout_s=300):
                return {"exit_code": 0, "stdout": "fallback OK", "stderr": "", "execution_duration_ms": 456, "job_id": "j-fb"}

        result = _run_uv_tool(_FB(), "proj", "pytest", "run_pytest", target=["."])
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["exit_code"] == 0
        assert result["result"]["stdout"] == "fallback OK"

    def test_fallback_failure_structure(self, monkeypatch):
        """Read-only fallback failure returns tool_error with exit_code and outcome."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script",
            lambda *a: "echo fail",
        )
        class _FB:
            def __init__(self):
                self._n = 0
            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}
            def wait_job(self, job_id, **kw):
                if job_id in ("j0", "j1"):
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 1, "stdout": "", "stderr": "read-only file system"}
            def execute_project_script(self, proj, script, timeout_s=300):
                return {"exit_code": 1, "stdout": "", "stderr": "2 failed", "execution_duration_ms": 456, "job_id": "j-fb"}

        result = _run_uv_tool(_FB(), "proj", "pytest", "run_pytest", target=["."])
        assert result["ok"] is False
        assert result["result"]["outcome"] == "failed"
        assert result["result"]["exit_code"] == 1
        assert result["result"]["stderr"] == "2 failed"
        assert result["error"]["code"] == "CHECK_FAILED"

    @pytest.mark.parametrize("diagnostic_stream", ["stderr", "stdout"])
    def test_pytest_missing_uv_lock_uses_external_fallback(
        self, monkeypatch, diagnostic_stream
    ):
        """Projects without uv.lock must not fail before pytest starts."""
        from mcp_client_tools import _run_uv_tool

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script",
            lambda *a: "external fallback script",
        )
        uv_error = "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n"

        class MissingLockClient:
            def __init__(self):
                self._n = 0
                self.fallback_script = None

            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}

            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 2,
                    "stdout": (
                        "Using CPython 3.12.15 interpreter\n" + uv_error
                        if diagnostic_stream == "stdout"
                        else ""
                    ),
                    "stderr": uv_error if diagnostic_stream == "stderr" else "",
                }

            def execute_project_script(self, proj, script, timeout_s=300):
                self.fallback_script = script
                return {
                    "exit_code": 0,
                    "stdout": "fallback OK",
                    "stderr": "",
                    "execution_duration_ms": 456,
                    "job_id": "j-fallback",
                }

        client = MissingLockClient()
        result = _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["tests"])

        assert client.fallback_script == "external fallback script"
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["stdout"] == "fallback OK"

    @pytest.mark.parametrize("diagnostic_stream", ["stderr", "stdout"])
    def test_ruff_missing_uv_lock_uses_installed_standalone_fallback(
        self, monkeypatch, diagnostic_stream
    ):
        """Ruff fallback uses the installed executor tool rather than floating uvx."""
        from mcp_client_tools import _run_uv_tool

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        # Locked on the pre-submission probe: the primary frozen run is
        # submitted and only then fails, exercising the post-failure
        # standalone fallback safety net (no-lock projects take the
        # read-only fallback before any primary submission).
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        uv_error = "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n"

        class MissingLockClient:
            def __init__(self):
                self._n = 0
                self.script_calls: list[str] = []

            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}

            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 2,
                    "stdout": uv_error if diagnostic_stream == "stdout" else "",
                    "stderr": uv_error if diagnostic_stream == "stderr" else "",
                }

            def execute_project_script(self, project, script, **kw):
                assert project == "proj"
                self.script_calls.append(script)
                return {
                    "exit_code": 0,
                    "stdout": "All checks passed!\n",
                    "stderr": "",
                    "execution_duration_ms": 12,
                    "job_id": "j-standalone",
                }

        client = MissingLockClient()
        result = _run_uv_tool(client, "proj", "ruff", "run_ruff", target=["app"])

        assert len(client.script_calls) == 1
        script = client.script_calls[0]
        assert "export RUFF_CACHE_DIR=/var/lib/mcp-agent/verifier/" in script
        assert "/cache/ruff" in script
        assert 'verifier_uv "$RUFF_BIN" check -- app' in script
        assert "verifier_uv uvx" not in script
        assert script.index("flock -n 9") < script.index('verifier_uv "$RUFF_BIN" --version')
        assert "flock -u 9" not in script
        assert result["ok"] is True
        assert result["result"]["stdout"] == "All checks passed!\n"

    @pytest.mark.parametrize(
        ("exit_code", "stdout", "expected"),
        [
            (0, "error: unable to find lockfile at `uv.lock` --frozen", False),
            (1, "error: unable to find lockfile at `uv.lock` --frozen", False),
            (2, "pytest failed: unable to find lockfile --frozen", False),
            (
                2,
                "Using CPython 3.12.15\n"
                "error: unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n",
                True,
            ),
        ],
    )
    def test_stdout_lockfile_detection_never_retries_an_actual_test_failure(
        self, exit_code, stdout, expected
    ):
        from mcp_client_tools import _uv_run_needs_external_fallback

        assert (
            _uv_run_needs_external_fallback(
                {"exit_code": exit_code, "stdout": stdout, "stderr": ""}
            )
            is expected
        )

    @pytest.mark.parametrize("tool_key", ["ruff", "pytest", "mypy"])
    def test_missing_pyproject_during_sync_uses_external_fallback(
        self, monkeypatch, tool_key
    ):
        from mcp_client_tools import _run_uv_tool

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        # Locked on the pre-submission probe: the primary frozen run is
        # submitted and only then fails during sync, exercising the
        # post-failure external fallback safety net.
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        client = self._make_mock(
            exit_code=2,
            stdout="error: No `pyproject.toml` found in current directory or any parent directory\n",
            stderr="VERIFIER_LOCK_ACQUIRED: scope=test waited_s=0\nVERIFIER_CHECK_PHASE: sync\n",
        )
        scripts = []

        def fallback(project, script, **kwargs):
            assert project == "proj"
            scripts.append(script)
            return {"exit_code": 0, "stdout": "verified", "job_id": "fallback"}

        monkeypatch.setattr(client, "execute_project_script", fallback)
        result = _run_uv_tool(client, "proj", tool_key, "run_" + tool_key, target=["."])

        assert result["ok"] is True
        assert result["result"]["stdout"] == "verified"
        assert result["result"]["job_id"] == "fallback"
        assert len(scripts) == 1
        assert "flock -n 9" in scripts[0]
        if tool_key == "ruff":
            assert 'verifier_uv "$RUFF_BIN" check -- .' in scripts[0]
            assert "verifier_uv uvx" not in scripts[0]
        else:
            assert "supported requirements file" in scripts[0]
            assert f'--no-sync {tool_key}' in scripts[0]

    @pytest.mark.parametrize(
        ("exit_code", "phase", "stdout", "expected"),
        [
            (2, "sync", "error: No `pyproject.toml` found in current directory or any parent directory", True),
            (2, "sync", "Using CPython 3.12.15 interpreter at: /usr/bin/python3.12\nerror: No `pyproject.toml` found in current directory or any parent directory\n", True),
            (1, "sync", "error: No `pyproject.toml` found in current directory or any parent directory", False),
            (2, "execute", "error: No `pyproject.toml` found in current directory or any parent directory", False),
            (2, "sync\nVERIFIER_CHECK_PHASE: execute", "error: No `pyproject.toml` found in current directory or any parent directory", False),
            (2, "", "error: No `pyproject.toml` found in current directory or any parent directory", False),
            (2, "sync", "test failure: No `pyproject.toml` found in current directory or any parent directory", False),
        ],
    )
    def test_missing_pyproject_fallback_requires_pre_execution_evidence(
        self, exit_code, phase, stdout, expected
    ):
        from mcp_client_tools import _uv_run_needs_external_fallback

        assert _uv_run_needs_external_fallback(
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": f"VERIFIER_CHECK_PHASE: {phase}\n" if phase else "",
            }
        ) is expected

    @pytest.mark.parametrize(
        ("exit_code", "phase", "stdout", "stderr", "status", "wait_timed_out", "expected"),
        [
            (
                2,
                "sync",
                "",
                "VERIFIER_CHECK_PHASE: sync\nerror: No `pyproject.toml` found in current directory or any parent directory\n",
                "failed",
                False,
                True,
            ),
            (
                2,
                "execute",
                "",
                "VERIFIER_CHECK_PHASE: execute\nerror: No `pyproject.toml` found in current directory or any parent directory\n",
                "failed",
                False,
                False,
            ),
            (
                2,
                "sync",
                "",
                "VERIFIER_CHECK_PHASE: sync\nerror: No `pyproject.toml` found in current directory or any parent directory\n",
                "ambiguous",
                False,
                False,
            ),
            (
                2,
                "sync",
                "",
                "VERIFIER_CHECK_PHASE: sync\nerror: No `pyproject.toml` found in current directory or any parent directory\n",
                "failed",
                True,
                False,
            ),
        ],
    )
    def test_missing_pyproject_fallback_stderr_and_ambiguity_guards(
        self, exit_code, phase, stdout, stderr, status, wait_timed_out, expected
    ):
        from mcp_client_tools import _uv_run_needs_external_fallback

        assert _uv_run_needs_external_fallback(
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "status": status,
                "wait_timed_out": wait_timed_out,
            }
        ) is expected

    def test_compileall_missing_uv_lock_uses_no_project_python(self, monkeypatch):
        """compileall must bypass a missing project lockfile with stdlib Python."""
        from mcp_client_tools import _run_uv_tool

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))

        class MissingLockClient:
            def __init__(self):
                self._n = 0
                self.script_calls: list[str] = []
                self.script_kwargs: list[dict] = []

            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}

            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 2,
                    "stdout": "",
                    "stderr": "error: Unable to find lockfile at `uv.lock`, but `--frozen` was provided.\n",
                }

            def execute_project_script(self, project, script, **kw):
                assert project == "proj"
                self.script_calls.append(script)
                self.script_kwargs.append(kw)
                return {
                    "exit_code": 0,
                    "stdout": "Compiling 'app/__init__.py'...\n",
                    "stderr": "",
                    "execution_duration_ms": 9,
                    "job_id": "j-compileall",
                }

        client = MissingLockClient()
        result = _run_uv_tool(client, "proj", "compileall", "run_compileall", target=["app"])

        assert len(client.script_calls) == 1
        script = client.script_calls[0]
        assert "verifier_uv uv run --no-project python3" in script
        assert script.index("flock -n 9") < script.index("verifier_uv uv run")
        assert "flock -u 9" not in script
        assert client.script_kwargs[0].get("timeout_s") == 300
        assert result["ok"] is True
        assert result["result"]["stdout"] == "Compiling 'app/__init__.py'...\n"

    def test_compileall_readonly_fallback_uses_uv_run_no_project_not_uvx(self, monkeypatch):
        """Regression: compileall isn't an installable PyPI tool, so its
        read-only fallback must not go through the uvx --from <tool> path
        (that always fails with "compileall was not found in the package
        registry", hiding the real syntax error) — it must run via
        `uv run --no-project python3 -m compileall` instead, since the SSH
        target has no system python3, only the interpreter uv manages.
        """
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))

        class _FB:
            def __init__(self):
                self._n = 0
                self.script_calls: list[str] = []
                self.script_kwargs: list[dict] = []

            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}

            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 1, "stdout": "", "stderr": "Read-only file system (os error 30)"}

            def execute_project_script(self, project, script, **kw):
                assert project == "proj"
                self.script_calls.append(script)
                self.script_kwargs.append(kw)
                return {
                    "exit_code": 1,
                    "stdout": "***   File \"broken.py\", line 1\nSyntaxError: '(' was never closed\n",
                    "stderr": "",
                    "execution_duration_ms": 12,
                    "job_id": "j-fb",
                }

        client = _FB()
        result = _run_uv_tool(client, "proj", "compileall", "run_compileall", target=["broken.py"])

        assert len(client.script_calls) == 1
        script = client.script_calls[0]
        assert "verifier_uv uv run --no-project python3" in script
        assert script.index("flock -n 9") < script.index("verifier_uv uv run")
        assert "flock -u 9" not in script
        # Regression: reported live as a 504 at ~30s — a cold uv interpreter
        # cache needs more than execute_argv's bare 30s default to download
        # and extract a full CPython build before compileall even starts.
        assert client.script_kwargs[0].get("timeout_s") == 300
        assert "verifier_uv uvx" not in script
        assert "--from" not in script  # uvx's package-resolution flag never appears

        assert result["ok"] is False
        assert result["result"]["outcome"] == "failed"
        assert "SyntaxError" in result["result"]["stdout"]
        assert result["error"]["code"] == "CHECK_FAILED"

    def test_compileall_readonly_fallback_success(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))

        class _FB:
            def __init__(self):
                self._n = 0

            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}

            def wait_job(self, job_id, **kw):
                if job_id == "j1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 1, "stdout": "", "stderr": "Read-only file system (os error 30)"}

            def execute_project_script(self, project, script, **kw):
                assert project == "proj"
                return {
                    "exit_code": 0,
                    "stdout": "Compiling 'clean.py'...\n",
                    "stderr": "",
                    "execution_duration_ms": 8,
                    "job_id": "j-fb",
                }

        result = _run_uv_tool(_FB(), "proj", "compileall", "run_compileall", target=["clean.py"])
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["exit_code"] == 0

    def test_run_tool_wraps_uv_failure_as_error_result(self, monkeypatch):
        """run_tool wrapper returns canonical error for _run_uv_tool failure."""
        from mcp_client_tools import _run_uv_tool

        from examples.mcp_server.server import run_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        client = self._make_mock(exit_code=1, stdout="", stderr="2 failed")

        def _call():
            return _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["."])

        result = run_tool(tool="run_pytest", title="Test", fn=_call, success_text="Done")
        assert result.get("ok") is False
        assert result.get("error", {}).get("code") == "CHECK_FAILED"
        assert result.get("error", {}).get("retryable") is False


class TestMapUvExitCodeContract:
    """Direct unit tests for _map_uv_exit_code edge cases."""

    def test_pytest_no_tests_exit_code_5(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("pytest", 5)
        assert outcome == "failed"
        assert error is None

    def test_pytest_unknown_exit_code_returns_error(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("pytest", 3)
        assert outcome is None
        assert error == "TOOL_EXECUTION_FAILED"

    def test_ruff_failure_exit_code_1(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("ruff", 1)
        assert outcome == "failed"
        assert error is None

    def test_ruff_unknown_exit_code_returns_error(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("ruff", 2)
        assert outcome is None
        assert error == "TOOL_EXECUTION_FAILED"

    def test_pytest_success_exit_code_0(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("pytest", 0)
        assert outcome == "passed"
        assert error is None

    def test_ruff_success_exit_code_0(self):
        from mcp_client_tools import _map_uv_exit_code
        outcome, error = _map_uv_exit_code("ruff", 0)
        assert outcome == "passed"
        assert error is None



    def test_run_uv_tool_handles_none_exit_code_as_nonpass_envelope(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool

        class FakeClient:
            def execute_raw(self, cmd, **kw):
                if cmd == "command -v uv":
                    return {"job_id": "check1"}
                # The submitted identity must equal the identity wait_job
                # reports; a differing report is a mismatch (see
                # TestWaitResultJobIdentityReconciliation), not this test's
                # subject.
                return {"job_id": "42d0c459-727d-400d-b26b-16c5f7327c5b"}

            def wait_job(self, job_id, **kw):
                if job_id == "check1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": None,
                    "job_id": "42d0c459-727d-400d-b26b-16c5f7327c5b",
                    "status": "running",
                    "progress": {"phase": "running"},
                    "stdout": "",
                    "stderr": "",
                }

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        monkeypatch.setattr("mcp_client_tools._validate_targets", lambda proj, targets: targets)
        result = _run_uv_tool(FakeClient(), "proj", "pytest", "run_pytest", target=["tests/"])

        assert result["ok"] is False
        assert result["result"]["job_id"] == "42d0c459-727d-400d-b26b-16c5f7327c5b"
        assert result["result"]["exit_code"] is None
        if result["result"].get("outcome"):
            assert result["result"]["outcome"] != "passed"


class TestWaitResultJobIdentityReconciliation:
    """_run_uv_tool must reconcile the submitted job identity with wait_job.

    Regression (OpenCode a4 follow-up): the incomplete-result branch read
    only ``raw.get("job_id")``, so a wait payload carrying no job_id of its
    own dropped the *submitted* ``result["job_id"]`` -- the only identity
    the caller can poll -- from both ``error.details`` and ``result``. A
    payload that claims a *different* job id must fail safe rather than be
    trusted or surfaced for polling.
    """

    SUBMITTED = "submitted-j2"

    def _client(self, wait_payload, polled):
        submitted = self.SUBMITTED

        class FakeClient:
            async_job_timeout = 60

            def execute_raw(self, cmd, **kw):
                if cmd == "command -v uv":
                    return {"job_id": "check1"}
                return {"job_id": submitted}

            def wait_job(self, job_id, **kw):
                polled.append(job_id)
                if job_id == "check1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return dict(wait_payload)

        return FakeClient()

    def _run(self, monkeypatch, wait_payload, polled=None):
        from mcp_client_tools import _run_uv_tool

        polled = [] if polled is None else polled
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        monkeypatch.setattr("mcp_client_tools._validate_targets", lambda proj, targets: targets)
        client = self._client(wait_payload, polled)
        return _run_uv_tool(client, "proj", "pytest", "run_pytest", target=["tests/"]), polled

    @staticmethod
    def _assert_poll_not_resubmit(error):
        hint = (error.get("hint") or "").lower()
        assert "job_status" in hint, "hint must point at job_status polling"
        assert "job_result" in hint, "hint must point at job_result polling"
        assert "do not submit the command again" in hint, "hint must forbid resubmission"
        assert "retry" not in hint, "hint must not imply retrying is safe"

    @pytest.mark.parametrize("exit_code", [-1, None])
    def test_ambiguous_wait_keeps_remote_uncertainty(self, monkeypatch, exit_code):
        from mcp_client_tools import _fallback_result

        raw = {
            "status": "ambiguous",
            "exit_code": exit_code,
            "stdout": "partial output",
            "stderr": "VERIFIER_CHECK_PHASE: execute\n",
            "error_message": "Local SSH channel interrupted after cancellation; remote command outcome is unproven",
        }
        primary, polled = self._run(monkeypatch, raw)
        assert polled == ["check1", self.SUBMITTED]
        fallback = _fallback_result(
            "pytest", "run_pytest", {**raw, "job_id": self.SUBMITTED}, "/project",
        )
        for response in (primary, fallback):
            assert response["ok"] is False
            assert response["error"]["code"] == "TOOL_EXECUTION_FAILED"
            assert response["error"]["retryable"] is False
            assert response["error"]["details"] == {
                "job_id": self.SUBMITTED, "status": "ambiguous",
            }
            assert "unproven" in response["error"]["message"]
            self._assert_poll_not_resubmit(response["error"])
            assert response["result"]["outcome"] == "error"
            assert response["result"]["exit_code"] == exit_code
            assert response["result"]["job_id"] == self.SUBMITTED
            assert response["result"]["stdout"] == "partial output"

    def test_running_wait_result_without_job_id_keeps_submitted_identity(self, monkeypatch):
        """RED regression: wait_job omitted job_id -> submitted-j2 must survive
        in error.details.job_id and result.job_id."""
        result, polled = self._run(
            monkeypatch,
            {"exit_code": None, "status": "running", "stdout": "", "stderr": ""},
        )

        assert polled == ["check1", self.SUBMITTED], "wait_job must be polled with the submitted id"
        assert result["ok"] is False
        assert result["error"]["code"] == "WAIT_TIMEOUT"
        details = result["error"].get("details") or {}
        assert details.get("job_id") == self.SUBMITTED
        assert details.get("status") == "running"
        assert result["result"]["job_id"] == self.SUBMITTED
        assert result["result"]["exit_code"] is None
        assert result["result"].get("outcome") != "passed"
        self._assert_poll_not_resubmit(result["error"])

    @pytest.mark.parametrize(
        "payload, expected_code, retryable",
        [
            pytest.param(
                {"exit_code": None, "status": "pending"},
                "WAIT_TIMEOUT",
                True,
                id="pending-without-exit",
            ),
            pytest.param(
                {"exit_code": None, "status": "running"},
                "WAIT_TIMEOUT",
                True,
                id="running-without-exit",
            ),
            pytest.param(
                {"exit_code": None, "status": "cancelling"},
                "WAIT_TIMEOUT",
                True,
                id="cancelling-without-exit",
            ),
            pytest.param(
                {"exit_code": None, "wait_timed_out": True},
                "WAIT_TIMEOUT",
                True,
                id="wait-timed-out-flag-no-status",
            ),
            pytest.param(
                {"exit_code": None, "status": "finished"},
                "TOOL_EXECUTION_FAILED",
                False,
                id="finished-without-exit",
            ),
            pytest.param(
                {"exit_code": None, "status": "failed"},
                "TOOL_EXECUTION_FAILED",
                False,
                id="failed-without-exit",
            ),
            pytest.param(
                {"exit_code": None, "status": "unknown"},
                "TOOL_EXECUTION_FAILED",
                False,
                id="unknown-status-is-not-running",
            ),
            pytest.param(
                {"exit_code": None},
                "TOOL_EXECUTION_FAILED",
                False,
                id="missing-status-is-not-running",
            ),
        ],
    )
    def test_incomplete_wait_result_is_typed_nonpassing_keeps_job_id(
        self, monkeypatch, payload, expected_code, retryable
    ):
        result, polled = self._run(monkeypatch, payload)

        assert polled == ["check1", self.SUBMITTED]
        assert result["ok"] is False
        assert result["error"]["code"] == expected_code
        assert result["error"]["retryable"] is retryable
        details = result["error"].get("details") or {}
        assert details.get("job_id") == self.SUBMITTED
        if "status" in payload:
            assert details.get("status") == payload["status"]
        assert result["result"]["job_id"] == self.SUBMITTED
        assert result["result"]["exit_code"] is None
        assert result["result"].get("outcome") != "passed"
        self._assert_poll_not_resubmit(result["error"])

    @pytest.mark.parametrize(
        "payload, ok, expected_code, expected_outcome",
        [
            pytest.param(
                {"exit_code": 0, "job_id": "submitted-j2", "stdout": "ok", "stderr": ""},
                True,
                None,
                "passed",
                id="exit-zero-unchanged",
            ),
            pytest.param(
                {"exit_code": 1, "job_id": "submitted-j2", "stdout": "", "stderr": "2 failed"},
                False,
                "CHECK_FAILED",
                "failed",
                id="exit-nonzero-unchanged",
            ),
        ],
    )
    def test_completed_wait_result_envelopes_unchanged(
        self, monkeypatch, payload, ok, expected_code, expected_outcome
    ):
        result, polled = self._run(monkeypatch, payload)

        assert polled == ["check1", self.SUBMITTED]
        assert result["ok"] is ok
        assert result["result"]["exit_code"] == payload["exit_code"]
        assert result["result"]["outcome"] == expected_outcome
        if ok:
            assert result.get("error") is None
        else:
            assert result["error"]["code"] == expected_code
            assert result["error"]["code"] != "WAIT_TIMEOUT"

    def test_wait_result_reporting_a_different_job_fails_safe(self, monkeypatch):
        result, polled = self._run(
            monkeypatch,
            {
                "exit_code": None,
                "status": "running",
                "job_id": "reported-j9",
                "stdout": "",
                "stderr": "",
            },
        )

        assert polled == ["check1", self.SUBMITTED]
        assert "reported-j9" not in polled, "an untrusted id must never be polled"
        assert result["ok"] is False
        assert result["error"]["code"] == "JOB_ID_MISMATCH"
        assert result["error"]["retryable"] is False
        details = result["error"].get("details") or {}
        assert details.get("submitted_job_id") == self.SUBMITTED
        assert details.get("reported_job_id") == "reported-j9"
        assert result["result"]["job_id"] == self.SUBMITTED
        assert result["result"]["exit_code"] is None
        assert result["result"].get("outcome") != "passed"
        hint = (result["error"].get("hint") or "").lower()
        assert "reported_j9" not in hint and "reported-j9" not in hint
        self._assert_poll_not_resubmit(result["error"])

    def test_completed_result_from_another_job_is_not_a_false_success(self, monkeypatch):
        """A payload that claims another job's identity must not be reported
        as this job's exit 0, even when it carries a valid exit code."""
        result, polled = self._run(
            monkeypatch,
            {"exit_code": 0, "job_id": "reported-j9", "stdout": "", "stderr": ""},
        )

        assert polled == ["check1", self.SUBMITTED]
        assert "reported-j9" not in polled
        assert result["ok"] is False
        assert result["error"]["code"] == "JOB_ID_MISMATCH"
        assert result["result"]["job_id"] == self.SUBMITTED
        assert result["result"]["exit_code"] is None
        assert result["result"].get("outcome") != "passed"

    @pytest.mark.parametrize("exit_code", [None, 0, 1])
    def test_mismatched_job_must_not_reveal_foreign_result_data(
        self, monkeypatch, exit_code
    ):
        """Mismatched job output and timing are not attributable to our task."""
        result, polled = self._run(
            monkeypatch,
            {
                "job_id": "foreign-j9",
                "exit_code": exit_code,
                "status": "running",
                "stdout": "FOREIGN_PRIVATE_SENTINEL",
                "stderr": "FOREIGN_SECRET_SENTINEL",
                "execution_duration_ms": 987654,
            },
        )
        assert polled == ["check1", self.SUBMITTED]
        assert result["ok"] is False
        assert result["error"]["code"] == "JOB_ID_MISMATCH"
        assert result["error"]["retryable"] is False
        assert result["error"]["details"]["submitted_job_id"] == self.SUBMITTED
        assert result["result"]["job_id"] == self.SUBMITTED
        assert result["result"]["outcome"] == "error"
        assert result["result"]["exit_code"] is None
        assert result["result"]["stdout"] == ""
        assert result["result"]["stderr"] == ""
        assert result["result"]["execution_duration_ms"] is None
        assert "FOREIGN_PRIVATE_SENTINEL" not in str(result)
        assert "FOREIGN_SECRET_SENTINEL" not in str(result)
        assert "987654" not in str(result)

    @pytest.mark.parametrize(
        "submitted, raw_job_id, expected_id, expected_mismatch",
        [
            pytest.param("j-1", None, "j-1", None, id="raw-omits-id"),
            pytest.param(None, "j-2", "j-2", None, id="submitted-missing"),
            pytest.param("j-1", "j-1", "j-1", None, id="identical"),
            pytest.param("", "j-2", "j-2", None, id="submitted-empty"),
            pytest.param("j-1", "", "j-1", None, id="raw-empty"),
            pytest.param("j-1", "   ", "j-1", None, id="raw-blank"),
            pytest.param(None, None, None, None, id="both-absent"),
            pytest.param(
                "j-1",
                "j-2",
                "j-1",
                {"submitted_job_id": "j-1", "reported_job_id": "j-2"},
                id="different-jobs-fail-safe",
            ),
        ],
    )
    def test_reconcile_waited_job_id_boundaries(
        self, submitted, raw_job_id, expected_id, expected_mismatch
    ):
        from mcp_client_tools import _reconcile_waited_job_id

        raw = {"job_id": raw_job_id} if raw_job_id is not None else {}
        job_id, mismatch = _reconcile_waited_job_id(submitted, raw)

        assert job_id == expected_id
        assert mismatch == expected_mismatch


class TestReadOnlyFallbackRejectsAbsoluteTargetsInRealFlow:
    """_run_uv_tool must pass sanitized (validated) targets to the readonly fallback.
    Absolute target like /etc/passwd must reach fallback as project_dir/etc/passwd."""

    def _make_fallback_mock(self):
        """Mock: first execute_raw fails with read-only, execute_project_script captures script."""
        class _FBMock:
            def __init__(self):
                self._n = 0
                self.fallback_script = None
            def execute_raw(self, cmd, **kw):
                self._n += 1
                return {"job_id": f"j{self._n}"}
            def wait_job(self, job_id, **kw):
                if job_id in ("j0", "j1"):
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 1, "stdout": "", "stderr": "read-only file system"}
            def execute_project_script(self, proj, script, timeout_s=300):
                self.fallback_script = script
                return {"exit_code": 0, "stdout": "", "stderr": "", "execution_duration_ms": 456, "job_id": "j-fb"}
        return _FBMock()

    def test_fallback_receives_sanitized_target_not_absolute(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        mock = self._make_fallback_mock()
        _run_uv_tool(mock, "proj", "pytest", "run_pytest", target=["/etc/passwd"])
        assert mock.fallback_script is not None, "fallback must be triggered"
        last_line = [
            ln for ln in mock.fallback_script.splitlines() if "pytest" in ln and "uv run" in ln
        ][-1]
        assert "/etc/passwd" not in last_line.split() or last_line.endswith("/project/etc/passwd 2>&1"), (
            f"fallback must not use raw absolute /etc/passwd, last line: {last_line}"
        )

    def test_fallback_receives_sanitized_target_relative_safe(self, monkeypatch):
        """Relative target must pass through unchanged."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        mock = self._make_fallback_mock()
        _run_uv_tool(mock, "proj", "pytest", "run_pytest", target=["tests/"])
        assert mock.fallback_script is not None
        last_line = [
            ln for ln in mock.fallback_script.splitlines() if "pytest" in ln and "uv run" in ln
        ][-1]
        assert "/project/tests" in last_line

    def test_fallback_receives_sanitized_target_with_traversal_blocked(self, monkeypatch):
        """../escape must be blocked before reaching fallback."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        mock = self._make_fallback_mock()
        result = _run_uv_tool(mock, "proj", "pytest", "run_pytest", target=["../outside"])
        assert result["ok"] is False
        assert result["error"]["code"] == "POLICY_DENIED"
        assert mock.fallback_script is None, "fallback must NOT be called after POLICY_DENIED"

    def test_fallback_receives_sanitized_target_mypy(self, monkeypatch):
        """Same guarantee for mypy tool."""
        from mcp_client_tools import _run_uv_tool
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: Path("/project"))
        mock = self._make_fallback_mock()
        _run_uv_tool(mock, "proj", "mypy", "run_mypy", target=["/etc/shadow"])
        assert mock.fallback_script is not None
        last_line = [
            ln for ln in mock.fallback_script.splitlines() if "mypy" in ln and "uv run" in ln
        ][-1]
        assert not any(w == "/etc/shadow" for w in last_line.split()), (
            f"fallback must not use raw absolute /etc/shadow, last line: {last_line}"
        )
        assert last_line.endswith("/project/etc/shadow 2>&1")


class TestReadOnlyFallbackTraversal:
    """_build_readonly_fallback_script relies on callers (_validate_targets) for path traversal
    protection. This documents that the function itself does NOT block '..' — the guarantee lives
    at the _run_uv_tool → _validate_targets layer."""

    def test_readonly_fallback_does_not_self_validate_traversal(self):
        from mcp_client_tools import _build_readonly_fallback_script
        script = _build_readonly_fallback_script("pytest", "/project", ["../outside"])
        assert "../outside" in script or "/project/../outside" in script


class TestProjectNotFound:
    """PROJECT_NOT_FOUND must be classified correctly, not as INTERNAL_ERROR."""

    def test_resolve_unknown_project_raises_project_not_found(self):
        from gateway_client import GatewayClientError
        from mcp_client_tools import _resolve_project

        with pytest.raises(GatewayClientError) as exc_info:
            _resolve_project("nonexistent_project")
        assert exc_info.value.status_code == 404
        assert exc_info.value.body is not None
        assert exc_info.value.body["detail"]["code"] == "PROJECT_NOT_FOUND"
        assert exc_info.value.body["detail"]["retryable"] is False

    def _classify(self, exc):
        from examples.mcp_server.server import _classify_gateway_error

        return _classify_gateway_error(exc)

    def test_classify_gateway_error_project_not_found(self):
        from gateway_client import GatewayClientError

        exc = GatewayClientError(
            "PROJECT_NOT_FOUND: unknown project 'foo'",
            status_code=404,
            body={"detail": {"code": "PROJECT_NOT_FOUND", "retryable": False}},
        )
        code, retryable = self._classify(exc)
        assert code == "PROJECT_NOT_FOUND"
        assert retryable is False

    def test_classify_gateway_error_real_internal_error(self):
        """A genuine 500 without structured body must remain INTERNAL_ERROR."""
        from gateway_client import GatewayClientError

        exc = GatewayClientError(
            "Internal server error",
            status_code=500,
            body={"detail": "oops"},
        )
        code, retryable = self._classify(exc)
        assert code == "INTERNAL_ERROR"
        assert retryable is True

        exc_no_body = GatewayClientError(
            "connection refused",
            status_code=502,
        )
        code, retryable = self._classify(exc_no_body)
        assert code == "INTERNAL_ERROR"
        assert retryable is True


class TestRunPytestMcpSchemaTargetArray:
    """Regression: the MCP schema for run_pytest/run_ruff/run_mypy must
    accept an array of targets, matching the implementation's
    ``target: list[str] | str | None``. Before the fix the schema only
    allowed a single string, so an agent passing several files got
    ``pytest exit code 4`` (multiple paths packed into one argument).
    """

    def _schema(self, tool_name: str) -> dict:
        import importlib
        import os
        from unittest.mock import patch

        import examples.mcp_server.server as srv

        env = dict(os.environ)
        env["MCP_GATEWAY_TOOL_MODE"] = "mcp_client"
        env.pop("MCP_CLIENT_SAFE_MODE", None)
        with patch.dict(os.environ, env):
            importlib.reload(srv)
        params = srv.mcp._tool_manager._tools[tool_name].parameters
        return params.get("properties", {}).get("target", {})

    def test_run_pytest_target_accepts_array(self):
        target = self._schema("run_pytest")
        assert "array" in str(target.get("anyOf", [])) or target.get("type") == "array"

    def test_run_ruff_target_accepts_array(self):
        target = self._schema("run_ruff")
        assert "array" in str(target.get("anyOf", [])) or target.get("type") == "array"

    def test_run_mypy_target_accepts_array(self):
        target = self._schema("run_mypy")
        assert "array" in str(target.get("anyOf", [])) or target.get("type") == "array"


class TestExecutionDurationMsConversion:
    """Regression (audit item 2): run_pytest/run_ruff/run_mypy reported
    execution_duration_ms=null because the gateway's /wait endpoint returns
    job.to_dict() with ``duration`` in seconds and no
    ``execution_duration_ms`` key — only the client's polling fallback
    converted units. All build_command_result call sites must convert.
    """

    def test_helper_prefers_explicit_ms(self):
        from mcp_client_tools import _execution_duration_ms

        assert _execution_duration_ms({"execution_duration_ms": 123, "duration": 9.9}) == 123

    def test_helper_converts_seconds_to_ms(self):
        from mcp_client_tools import _execution_duration_ms

        assert _execution_duration_ms({"duration": 12.345}) == 12345

    def test_helper_returns_none_without_duration(self):
        from mcp_client_tools import _execution_duration_ms

        assert _execution_duration_ms({"stdout": ""}) is None

    def test_run_uv_tool_success_carries_execution_duration_ms(self, monkeypatch):
        """wait_job returns only seconds-valued duration — the envelope's
        build_command_result must still expose execution_duration_ms."""
        from mcp_client_tools import _run_uv_tool

        class FakeClient:
            def execute_raw(self, cmd, **kw):
                return {"job_id": "j1"}

            def wait_job(self, job_id, **kw):
                return {"exit_code": 0, "stdout": "", "stderr": "", "duration": 2.5}

        monkeypatch.setattr(
            "mcp_client_tools._resolve_project",
            lambda _: Path("/project"),
        )
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        monkeypatch.setattr(
            "mcp_client_tools._validate_targets",
            lambda proj, targets: targets,
        )
        result = _run_uv_tool(FakeClient(), "proj", "pytest", "run_pytest", target=["tests/"])

        assert result["ok"] is True
        assert result["result"]["execution_duration_ms"] == 2500

    def test_run_uv_tool_failure_carries_execution_duration_ms(self, monkeypatch):
        from mcp_client_tools import _run_uv_tool

        class FakeClient:
            def execute_raw(self, cmd, **kw):
                if "command -v uv" in cmd:
                    return {"job_id": "check1"}
                return {"job_id": "j1"}

            def wait_job(self, job_id, **kw):
                if job_id == "check1":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {"exit_code": 4, "stdout": "", "stderr": "2 failed", "duration": 1.25}

        monkeypatch.setattr(
            "mcp_client_tools._resolve_project",
            lambda _: Path("/project"),
        )
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        monkeypatch.setattr(
            "mcp_client_tools._validate_targets",
            lambda proj, targets: targets,
        )
        result = _run_uv_tool(FakeClient(), "proj", "pytest", "run_pytest", target=["tests/"])

        assert result["ok"] is False
        assert result["result"]["execution_duration_ms"] == 1250


@pytest.mark.parametrize("source_venv", ["absent", "dangling", "healthy"])
@pytest.mark.parametrize("readonly", [False, True])
def test_async_locked_suite_uses_primary_external_environment(
    tmp_path, monkeypatch, trusted_verifier_root, source_venv, readonly,
):
    """Exercise the submitted shell, not a source-local venv heuristic."""
    import subprocess

    from mcp_client_tools import _run_uv_tool

    project = tmp_path / "locked-project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\n', encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    if source_venv == "dangling":
        (project / ".venv").symlink_to(tmp_path / "missing-venv")
    elif source_venv == "healthy":
        interpreter = project / ".venv/bin/python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        interpreter.chmod(0o755)
    monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    log = tmp_path / "uv.log"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf '%s|%s\\n' \"$UV_PROJECT_ENVIRONMENT\" \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = sync ]; then\n"
        "  mkdir -p \"$UV_PROJECT_ENVIRONMENT/bin\"\n"
        "  touch \"$UV_PROJECT_ENVIRONMENT/pyvenv.cfg\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    captured = {}
    calls = []

    class Client:
        async_job_timeout = 3600

        def execute_raw(self, cmd, **kw):
            calls.append(cmd)
            if cmd == "command -v uv":
                return {"job_id": "j-check"}
            if cmd.startswith("test -x "):
                return {"job_id": "j-probe"}
            captured.update(kw)
            return {"job_id": "j-run"}

        def wait_job(self, job_id, **kw):
            if job_id == "j-check":
                return {"exit_code": 0}
            if job_id == "j-probe":
                return {"exit_code": 1}
            raise AssertionError("full suite must not be waited on")

        def execute_project_script_async(self, project, script):
            return {"job_id": "j-fallback"}

    if readonly:
        project.chmod(0o555)
    try:
        if readonly and os.access(project, os.W_OK):
            pytest.skip("read-only fixture requires nonroot")
        result = _run_uv_tool(
            Client(), "proj", "pytest", "run_tests", ["."], async_submit=True,
        )
        assert result["result"]["job_id"] == "j-run"
        assert calls == ["command -v uv", "sh"]
        assert captured["timeout_s"] == Client.async_job_timeout
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
        env["UV_LOG"] = str(log)
        completed = subprocess.run(
            ["sh"], input=captured["stdin"], env=env, text=True,
            capture_output=True, timeout=20, check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        sync, run = log.read_text(encoding="utf-8").splitlines()
        assert sync.startswith(str(trusted_verifier_root) + "/")
        assert "fallback-u" not in sync
        assert "|sync --frozen --all-extras" in sync
        assert ("--no-install-project" in sync) == readonly
        assert "|run --frozen --all-extras --no-sync" in run
        assert "pytest" in run
        assert (project / ".venv").is_symlink() == (source_venv == "dangling")
        assert (project / ".venv").exists() == (source_venv == "healthy")
        if source_venv == "healthy":
            assert interpreter.read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"
            assert {entry.name for entry in interpreter.parent.iterdir()} == {"python3"}
        assert {entry.name for entry in project.iterdir()} == (
            {"pyproject.toml", "uv.lock", ".venv"} if source_venv != "absent"
            else {"pyproject.toml", "uv.lock"}
        )
    finally:
        project.chmod(0o755)


class TestAsyncRunTestsReadonlyFallback:
    """No-lock fallback and async receipt/redaction contracts."""

    def test_missing_uv_lock_submits_fallback_script_async(self, monkeypatch, tmp_path):
        from mcp_client_tools import _run_uv_tool

        project_dir = tmp_path / "legacy-project"
        project_dir.mkdir()
        (project_dir / "pyproject.toml").write_text(
            '[project]\nname = "legacy"\nversion = "0.0.0"\n',
            encoding="utf-8",
        )
        captured: dict[str, str] = {}
        calls: list[tuple[str, str]] = []

        class CapturingClient:
            async_job_timeout = 3600

            def execute_raw(self, cmd, **kw):
                calls.append(("execute_raw", cmd))
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                if cmd.startswith("test -x "):
                    raise AssertionError("no-lock path must not probe a source-local venv")
                return {"job_id": "j-run"}

            def wait_job(self, job_id, **kw):
                assert job_id == "j-check"
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

            def execute_project_script_async(self, project, script):
                captured["script"] = script
                calls.append(("execute_project_script_async", project))
                return {"job_id": "j-fallback"}

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        result = _run_uv_tool(
            CapturingClient(),
            "proj",
            "pytest",
            "run_tests",
            target=["."],
            async_submit=True,
        )

        assert result["ok"] is True
        assert result["result"]["job_id"] == "j-fallback"
        assert "Project has no uv.lock" in result["meta"]["warnings"][0]
        assert '--project "$SYNC_PROJECT" --no-sync' in captured["script"]
        assert any(kind == "execute_project_script_async" for kind, _ in calls)
        assert not any(cmd.startswith("test -x ") for kind, cmd in calls if kind == "execute_raw")

    def test_async_submit_passes_redact_path_prefix(self, monkeypatch):
        """Regression (M8): an async_submit=True job only ever returns a
        job_id -- the caller polls job_result() separately, with no
        client-side _redact_project_root() ever running on that later
        response. execute_raw() must be told the project root so the
        gateway can redact it server-side when the job is polled.
        """
        from mcp_client_tools import _run_uv_tool

        project_dir = Path("/project")
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)

        captured_kwargs: dict[str, dict] = {}

        class CapturingClient:
            async_job_timeout = 1234

            def execute_raw(self, cmd, **kw):
                if cmd == "command -v uv" or cmd.startswith("test -x "):
                    return {"job_id": "j-precheck"}
                captured_kwargs[cmd] = kw
                return {"job_id": "j-run"}

            def wait_job(self, job_id, **kw):
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

        result = _run_uv_tool(
            CapturingClient(),
            "proj",
            "pytest",
            "run_tests",
            target=["."],
            async_submit=True,
        )

        assert result["result"]["job_id"] == "j-run"
        assert len(captured_kwargs) == 1
        ((_cmd, kw),) = captured_kwargs.items()
        assert kw.get("redact_path_prefix") == str(project_dir)
        assert kw.get("timeout_s") == CapturingClient.async_job_timeout


class TestSyncRunPytestReadonlyFallback:
    """No-lock sync pytest must choose the read-only fallback before submitting
    the primary frozen script, while locked projects keep the primary path."""

    @staticmethod
    def _project_without_lock(tmp_path):
        project_dir = tmp_path / "legacy-project"
        project_dir.mkdir()
        (project_dir / "requirements.txt").write_text("pytest>=8\n", encoding="utf-8")
        (project_dir / "requirements-test.txt").write_text("pytest>=8\n", encoding="utf-8")
        return project_dir

    def test_missing_uv_lock_takes_fallback_before_primary_submission(
        self, monkeypatch, tmp_path
    ):
        from mcp_client_tools import _run_uv_tool

        project_dir = self._project_without_lock(tmp_path)
        assert not (project_dir / "pyproject.toml").exists()
        assert not (project_dir / "uv.lock").exists()
        captured: dict[str, str] = {}
        calls: list[tuple[str, str]] = []

        class CapturingClient:
            async_job_timeout = 3600

            def execute_raw(self, cmd, **kw):
                calls.append(("execute_raw", cmd))
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                return {"job_id": "j-primary"}

            def wait_job(self, job_id, **kw):
                if job_id == "j-check":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 2,
                    "stdout": "error: Failed to spawn: `pytest`\n",
                    "stderr": "VERIFIER_CHECK_PHASE: sync\n",
                    "job_id": "j-primary",
                }

            def execute_project_script(self, project, script, **kw):
                calls.append(("execute_project_script", project))
                captured["script"] = script
                return {
                    "exit_code": 0,
                    "stdout": "1 passed\n",
                    "stderr": "",
                    "job_id": "j-fallback",
                }

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        result = _run_uv_tool(
            CapturingClient(), "proj", "pytest", "run_pytest", target=["."],
        )

        assert result["ok"] is True
        assert result["result"]["job_id"] == "j-fallback"
        assert [call for call in calls if call[0] == "execute_raw"] == [
            ("execute_raw", "command -v uv"),
        ]
        assert ("execute_project_script", "proj") in calls
        assert '--project "$SYNC_PROJECT" --no-sync' in captured["script"]
        assert "VERIFIER_CHECK_PHASE: sync" in captured["script"]

    def test_missing_uv_lock_fallback_selects_root_requirements_test(
        self, monkeypatch, tmp_path
    ):
        from mcp_client_tools import _run_uv_tool

        project_dir = self._project_without_lock(tmp_path)
        captured: dict[str, str] = {}

        class CapturingClient:
            async_job_timeout = 3600

            def execute_raw(self, cmd, **kw):
                return {"job_id": "j-check"}

            def wait_job(self, job_id, **kw):
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

            def execute_project_script(self, project, script, **kw):
                captured["script"] = script
                return {
                    "exit_code": 0,
                    "stdout": "1 passed\n",
                    "stderr": "",
                    "job_id": "j-fallback",
                }

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        result = _run_uv_tool(
            CapturingClient(), "proj", "pytest", "run_pytest", target=["."],
        )

        assert result["ok"] is True
        script = captured["script"]
        assert "requirements-test.txt" in script
        assert (
            "for req in requirements.txt requirements-dev.txt requirements-test.txt "
            "docker/requirements.txt docker/requirements-dev.txt docker/requirements-test.txt; do"
            in script
        )
        assert 'req_src="$PROJECT_DIR/$req"' in script
        assert 'verifier_uv uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python3" -r "$req_src" --link-mode copy 2>&1' in script

    def test_locked_project_keeps_primary_sync_path(self, monkeypatch, tmp_path):
        from mcp_client_tools import _run_uv_tool

        project_dir = tmp_path / "locked-project"
        project_dir.mkdir()
        (project_dir / "pyproject.toml").write_text(
            '[project]\nname = "locked"\nversion = "0.0.0"\n',
            encoding="utf-8",
        )
        (project_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        captured: dict[str, str] = {}

        class CapturingClient:
            async_job_timeout = 3600

            def execute_raw(self, cmd, **kw):
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                captured["stdin"] = kw["stdin"]
                return {"job_id": "j-primary"}

            def wait_job(self, job_id, **kw):
                if job_id == "j-check":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 0,
                    "stdout": "1 passed\n",
                    "stderr": "",
                    "job_id": "j-primary",
                }

            def execute_project_script(self, *args, **kwargs):
                raise AssertionError("locked project must not use the no-lock fallback")

        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        result = _run_uv_tool(
            CapturingClient(), "proj", "pytest", "run_pytest", target=["."],
        )

        assert result["ok"] is True
        assert result["result"]["job_id"] == "j-primary"
        assert "VERIFIER_CHECK_PHASE: sync" in captured["stdin"]
        assert "uv sync --frozen" in captured["stdin"]
        assert "TMP_ROOT=" not in captured["stdin"]
        assert '"$TMP_ROOT"' not in captured["stdin"]


class TestNoLockPreSubmissionRouting882:
    """Issue #882: pytest/ruff/mypy without uv.lock must take the read-only
    fallback before any primary frozen submission, sync and async alike.
    compileall needs no lock and stays on the primary path."""

    def _nolock_project(self, monkeypatch, tmp_path):
        project_dir = tmp_path / "nolock-project"
        project_dir.mkdir()
        (project_dir / "pyproject.toml").write_text(
            '[project]\nname = "nolock"\nversion = "0.0.0"\n', encoding="utf-8",
        )
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: False)
        return project_dir

    @pytest.mark.parametrize("tool", ["pytest", "ruff", "mypy"])
    def test_no_lock_sync_uses_readonly_fallback_before_primary(
        self, monkeypatch, tmp_path, tool
    ):
        from mcp_client_tools import _run_uv_tool

        project_dir = self._nolock_project(monkeypatch, tmp_path)
        built: list[tuple[str, str]] = []

        def fake_readonly_builder(tool_key, project, targets, **kwargs):
            built.append((tool_key, project))
            return f"readonly-fallback:{tool_key}"

        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script", fake_readonly_builder,
        )
        calls: list[tuple[str, str]] = []
        submitted: dict[str, object] = {}

        class RecordingClient:
            def execute_raw(self, cmd, **kw):
                calls.append(("execute_raw", cmd))
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                raise AssertionError(f"primary submission must not happen: {cmd!r}")

            def wait_job(self, job_id, **kw):
                assert job_id == "j-check"
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

            def execute_project_script(self, project, script, timeout_s=300):
                calls.append(("execute_project_script", project))
                submitted.update(project=project, script=script, timeout_s=timeout_s)
                return {
                    "exit_code": 0,
                    "stdout": f"{tool} OK",
                    "stderr": "",
                    "job_id": "j-fallback",
                }

            def execute_project_script_async(self, project, script):
                raise AssertionError("sync path must not submit async")

        result = _run_uv_tool(
            RecordingClient(), "proj", tool, f"run_{tool}", target=["."],
        )

        assert built == [(tool, str(project_dir))]
        assert calls == [
            ("execute_raw", "command -v uv"),
            ("execute_project_script", "proj"),
        ]
        assert submitted["script"] == f"readonly-fallback:{tool}"
        assert submitted["timeout_s"] == 300
        assert result["ok"] is True
        assert result["result"]["outcome"] == "passed"
        assert result["result"]["job_id"] == "j-fallback"
        assert result["result"]["stdout"] == f"{tool} OK"

    @pytest.mark.parametrize("tool", ["ruff", "mypy"])
    def test_no_lock_sync_fallback_failure_uses_fallback_result(
        self, monkeypatch, tmp_path, tool
    ):
        from mcp_client_tools import _run_uv_tool

        self._nolock_project(monkeypatch, tmp_path)
        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script",
            lambda *a, **kw: "readonly-fallback",
        )

        class FailingClient:
            def execute_raw(self, cmd, **kw):
                assert cmd == "command -v uv"
                return {"job_id": "j-check"}

            def wait_job(self, job_id, **kw):
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

            def execute_project_script(self, project, script, timeout_s=300):
                return {
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "2 failed",
                    "job_id": "j-fallback",
                }

        result = _run_uv_tool(
            FailingClient(), "proj", tool, f"run_{tool}", target=["."],
        )

        assert result["ok"] is False
        assert result["error"]["code"] == "CHECK_FAILED"
        assert result["result"]["outcome"] == "failed"
        assert result["result"]["exit_code"] == 1
        assert result["result"]["stderr"] == "2 failed"

    @pytest.mark.parametrize("tool", ["ruff", "mypy"])
    def test_locked_project_keeps_primary_path(self, monkeypatch, tmp_path, tool):
        from mcp_client_tools import _run_uv_tool

        project_dir = tmp_path / "locked-project"
        project_dir.mkdir()
        (project_dir / "pyproject.toml").write_text(
            '[project]\nname = "locked"\nversion = "0.0.0"\n', encoding="utf-8",
        )
        (project_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        monkeypatch.setattr("mcp_client_tools._resolve_project", lambda _: project_dir)
        monkeypatch.setattr("mcp_client_tools._project_has_uv_lock", lambda _: True)
        captured: dict[str, str] = {}

        class CapturingClient:
            def execute_raw(self, cmd, **kw):
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                assert cmd == "sh"
                captured["stdin"] = kw["stdin"]
                return {"job_id": "j-primary"}

            def wait_job(self, job_id, **kw):
                if job_id == "j-check":
                    return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}
                return {
                    "exit_code": 0,
                    "stdout": f"{tool} OK",
                    "stderr": "",
                    "job_id": "j-primary",
                }

            def execute_project_script(self, *args, **kwargs):
                raise AssertionError("locked project must not use the no-lock fallback")

        result = _run_uv_tool(
            CapturingClient(), "proj", tool, f"run_{tool}", target=["."],
        )

        assert result["ok"] is True
        assert result["result"]["job_id"] == "j-primary"
        assert "uv sync --frozen" in captured["stdin"]
        assert "TMP_ROOT=" not in captured["stdin"]

    @pytest.mark.parametrize("tool", ["ruff", "mypy"])
    def test_no_lock_async_uses_readonly_fallback_async(self, monkeypatch, tmp_path, tool):
        from mcp_client_tools import _run_uv_tool

        self._nolock_project(monkeypatch, tmp_path)
        built: list[tuple[str, int]] = []

        def fake_readonly_builder(tool_key, project, targets, **kwargs):
            built.append((tool_key, kwargs["timeout_seconds"]))
            return f"readonly-fallback:{tool_key}"

        monkeypatch.setattr(
            "mcp_client_tools._build_readonly_fallback_script", fake_readonly_builder,
        )
        calls: list[tuple[str, str]] = []

        class AsyncClient:
            async_job_timeout = 3600

            def execute_raw(self, cmd, **kw):
                calls.append(("execute_raw", cmd))
                if cmd == "command -v uv":
                    return {"job_id": "j-check"}
                raise AssertionError(f"primary submission must not happen: {cmd!r}")

            def wait_job(self, job_id, **kw):
                assert job_id == "j-check"
                return {"exit_code": 0, "stdout": "/usr/bin/uv", "stderr": ""}

            def execute_project_script(self, *args, **kwargs):
                raise AssertionError("async path must not submit synchronously")

            def execute_project_script_async(self, project, script):
                calls.append(("execute_project_script_async", project))
                assert script == f"readonly-fallback:{tool}"
                return {"job_id": "j-fallback-async"}

        result = _run_uv_tool(
            AsyncClient(), "proj", tool, f"run_{tool}", target=["."], async_submit=True,
        )

        assert built == [(tool, 3570)]
        assert calls == [
            ("execute_raw", "command -v uv"),
            ("execute_project_script_async", "proj"),
        ]
        assert result["ok"] is True
        assert result["result"]["job_id"] == "j-fallback-async"
        assert result["result"]["status"] == "running"
        assert result["result"]["outcome"] == "started"
        assert "Project has no uv.lock" in result["meta"]["warnings"][0]


def test_redact_project_root_replaces_abs_paths():
    """Runner output must not leak the host project root (audit T31 #3)."""
    from mcp_client_tools import _redact_project_root

    root = "/media/1TB/Python/web-ssh-gateway"
    out = _redact_project_root(
        f"{root}/app/foo.py:1: error: x\n{root}/app\n{root}/app2\n", root
    )
    assert "/media/1TB" not in out
    assert "./app/foo.py:1: error: x" in out
    assert "./app2" in out
    assert _redact_project_root("no abs path here", root) == "no abs path here"
    assert _redact_project_root(None, root) == ""


@pytest.mark.parametrize("exit_code", [0, 1, 5, 124, 143])
def test_coverage_cleanup_preserves_check_status_and_uncertain_data(tmp_path, exit_code):
    import shlex
    import subprocess

    from mcp_client_tools import _verifier_check_execution

    log = tmp_path / "path"
    lines = [
        "set -eu",
        f"PPROJ={shlex.quote(str(tmp_path))}",
        "verifier_uv() {",
        f'  printf "%s\\n" "$COVERAGE_FILE" > {shlex.quote(str(log))}',
        '  printf "test coverage" > "$COVERAGE_FILE"',
        '  printf "parallel coverage" > "$COVERAGE_FILE.worker"',
        '  return "$CHECK_RC"',
        "}",
        *_verifier_check_execution("pytest", "pytest"),
    ]
    completed = subprocess.run(
        ["sh", "-c", "\n".join(lines)], capture_output=True, timeout=10,
        env={**os.environ, "CHECK_RC": str(exit_code),
             "_MCP_COVERAGE_CHECK_STATUS": "99"},
        check=False,
    )
    assert completed.returncode == exit_code
    path = Path(log.read_text().strip())
    assert path.is_relative_to(tmp_path)
    if exit_code in {124, 143}:
        assert path.read_text() == "test coverage"
        assert path.with_name(".coverage.worker").read_text() == "parallel coverage"
    else:
        assert not path.parent.exists()


@pytest.mark.parametrize("plane", ["primary", "fallback"])
def test_pytest_coverage_data_is_external_to_readonly_source(
    tmp_path, trusted_verifier_root, plane,
):
    """Run real pytest-cov through both generated shells, with stub uv sync."""
    import shlex
    import subprocess

    from mcp_client_tools import _build_primary_script, _build_readonly_fallback_script

    pytest.importorskip("pytest_cov")
    project = tmp_path / "readonly project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\n', encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (project / "demo.py").write_text("value = 1\n", encoding="utf-8")
    (project / "test_demo.py").write_text(
        "from demo import value\n\ndef test_value():\n    assert value == 1\n", encoding="utf-8",
    )
    coverage = project / ".coverage"
    coverage.write_bytes(b"existing private coverage data")
    coverage.chmod(0o444)
    before = {f.name: f.read_bytes() for f in project.iterdir()}
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = sync ]; then\n'
        '  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        '  touch "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        '  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python3"\n'
        '  exit 0\n'
        'fi\n'
        f'cd {shlex.quote(str(project))}\n'
        'printf "%s\\n" "${COVERAGE_FILE:-}" >> "$COVERAGE_LOG"\n'
        f'exec {shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider '
        '--cov=demo test_demo.py\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    builder = _build_primary_script if plane == "primary" else _build_readonly_fallback_script
    script = builder("pytest", str(project), ["test_demo.py"])
    log = tmp_path / "coverage-paths"
    env = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
           "COVERAGE_LOG": str(log), "COVERAGE_FILE": str(coverage)}
    project.chmod(0o555)
    try:
        if os.access(project, os.W_OK):
            pytest.skip("requires a nonroot read-only source fixture")
        for _ in range(2):
            completed = subprocess.run(
                ["sh", "-c", script], env=env, text=True, capture_output=True,
                timeout=30, check=False,
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr
            assert "1 passed" in completed.stdout
        paths = [Path(line) for line in log.read_text().splitlines()]
        assert len(paths) == 2 and paths[0] != paths[1]
        assert all(path.is_relative_to(trusted_verifier_root) for path in paths)
        assert all(not path.parent.exists() for path in paths)
        assert {f.name: f.read_bytes() for f in project.iterdir()} == before
    finally:
        project.chmod(0o755)
        coverage.chmod(0o644)


def test_readonly_fallback_reads_tool_config_from_real_project_root():
    """Tool config must come directly from the authoritative checkout rather
    than copied snapshots that can become stale or omit layout-specific files."""
    from mcp_client_tools import _build_readonly_fallback_script

    script = _build_readonly_fallback_script("pytest", "/project", ["tests"])
    assert 'cd "$PROJECT_DIR"' in script
    for cfg in ("setup.cfg", "pytest.ini", "mypy.ini", "ruff.toml", ".ruff.toml", "tox.ini", ".coveragerc"):
        assert f"cp /project/{cfg}" not in script