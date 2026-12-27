"""Live cancellation verification for PR #1305 (fix/1295-cancel-test-env).

Spawns genuinely running fake ``opencode`` shell processes through the
generated runner script (``_build_opencode_script``) and proves actual
termination — not just script text:

- cancel during startup (before useful progress) -> exit 82, no orphan;
- cancel during execution -> worker *and* its ``sleep 3600`` descendant
  gone (pgid drain via /proc);
- repeated cancel is idempotent;
- cancel racing natural completion -> exactly one terminal status;
- restart after cancel starts cleanly;
- TERM-ignoring worker escalates to KILL and the process group drains;
- stale (foreign attempt_id) marker never kills the current worker.

Production code is not touched by this file. ``sleep 3600`` markers are
unique to these tests; a session-scoped guard fails the run if any leak
survives the suite.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from examples.mcp_server.agent_tools import _build_opencode_script
from tests.test_agent_tools_proxy_worktree import (
    RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS,
    _communicate_bounded_shell_tree,
    _group_has_live_members,
    _init_git_repo,
    _run_bounded_shell_tree,
)

TASK_ID = "a12345678901"
ATTEMPT_ID = "a" * 32
FOREIGN_ATTEMPT_ID = "b" * 32


def _sleep_3600_pids() -> list[int]:
    """PIDs of processes whose argv is exactly ``sleep 3600`` (live only)."""
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes().replace(b"\0", b" ").strip()
        except OSError:
            continue
        if raw == b"sleep 3600":
            try:
                stat = (entry / "stat").read_bytes()
                if stat[stat.rfind(b")") + 2 :].split()[0] == b"Z":
                    continue
            except (OSError, IndexError):
                continue
            pids.append(int(entry.name))
    return pids


@pytest.fixture(scope="session", autouse=True)
def _no_sleep_3600_leaks():
    before = _sleep_3600_pids()
    assert not before, f"pre-existing sleep 3600 orphans: {before}"
    yield
    after = _sleep_3600_pids()
    assert not after, f"sleep 3600 processes leaked by this suite: {after}"


def _make_workspace(tmp_path: Path, name: str, fake_body: str) -> tuple[Path, Path]:
    source = tmp_path / name
    source.mkdir()
    _init_git_repo(source)
    artifacts = tmp_path / f"{name}-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    fake_bin = tmp_path / f"{name}-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text(fake_body, encoding="utf-8")
    fake.chmod(0o755)
    return source, artifacts


def _env(monkeypatch, fake_bin: Path, *, run_timeout: str = "60", idle_timeout: str = "60",
         grace: str = "2", startup_timeout: str = "60") -> None:
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", run_timeout)
    monkeypatch.setenv("OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS", idle_timeout)
    monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", grace)
    monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", startup_timeout)


def _write_cancel(artifacts: Path, attempt_id: str) -> None:
    (artifacts / "opencode-cancel.json").write_text(
        json.dumps({"version": 1, "attempt_id": attempt_id, "job_id": "job-1"},
                   sort_keys=True),
        encoding="utf-8",
    )


def _start(script: str, cwd: Path) -> subprocess.Popen:
    return subprocess.Popen(
        ["sh", "-c", script], cwd=cwd, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )


def _wait_for_runtime(artifacts: Path, process: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (artifacts / "agent-runtime.json").exists():
            return
        if process.poll() is not None:
            break
        time.sleep(0.1)
    assert (artifacts / "agent-runtime.json").exists(), "opencode never reached runtime phase"


def _pgid_of_descendant_sleep() -> int | None:
    for pid in _sleep_3600_pids():
        try:
            return os.getpgid(pid)
        except ProcessLookupError:
            continue
    return None


def test_cancel_during_startup_terminates_worker_exit_82(tmp_path, monkeypatch):
    """No useful progress yet: cancel in the startup loop -> 82, no orphan."""
    # Fake emits only a build banner (not useful progress) and hangs.
    source, artifacts = _make_workspace(
        tmp_path, "startup-cancel", '#!/bin/sh\nprintf "> build : starting\\n"\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "startup-cancel-bin", startup_timeout="60")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        # Give the worker time to spawn (setsid + first poll) but stay in
        # startup phase: no useful line is ever emitted.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not _sleep_3600_pids():
            if process.poll() is not None:
                break
            time.sleep(0.1)
        assert _sleep_3600_pids(), "fake opencode never spawned"
        assert not (artifacts / "agent-runtime.json").exists(), "unexpected runtime phase"
        _write_cancel(artifacts, ATTEMPT_ID)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
    assert "Failure reason: opencode-cancelled" in (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert not _sleep_3600_pids(), f"orphan sleep 3600 after startup cancel: {_sleep_3600_pids()}"
    assert not (artifacts / "opencode-cancel.json").exists()


def test_cancel_during_execution_kills_descendants(tmp_path, monkeypatch):
    """Worker forks ``sleep 3600``; cancel must drain the whole pgid."""
    source, artifacts = _make_workspace(
        tmp_path, "exec-cancel",
        '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 3600 &\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "exec-cancel-bin")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        _wait_for_runtime(artifacts, process)
        # Both sleeps (leader + background child) must be observable first.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(_sleep_3600_pids()) < 2:
            time.sleep(0.1)
        assert len(_sleep_3600_pids()) >= 2, f"expected worker + descendant, got {_sleep_3600_pids()}"
        pgid = _pgid_of_descendant_sleep()
        assert pgid is not None and _group_has_live_members(pgid)
        _write_cancel(artifacts, ATTEMPT_ID)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
    assert not _sleep_3600_pids(), f"descendant sleep 3600 survived cancel: {_sleep_3600_pids()}"
    assert not _group_has_live_members(pgid), f"pgid {pgid} still has live members after cancel"


def test_repeat_cancel_is_idempotent(tmp_path, monkeypatch):
    """Writing the cancel marker repeatedly still yields one exit 82."""
    source, artifacts = _make_workspace(
        tmp_path, "repeat-cancel", '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "repeat-cancel-bin")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        _wait_for_runtime(artifacts, process)
        for _ in range(3):
            _write_cancel(artifacts, ATTEMPT_ID)
            time.sleep(0.3)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
    assert not _sleep_3600_pids()


def test_cancel_racing_completion_is_single_terminal_status(tmp_path, monkeypatch):
    """Cancel issued as the worker exits: exactly one of completed/cancelled."""
    # Worker emits progress, then exits 0 quickly; cancel is written in a
    # tight loop from the start so it races the natural exit.
    source, artifacts = _make_workspace(
        tmp_path, "race-cancel", '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 1\nexit 0\n')
    _env(monkeypatch, tmp_path / "race-cancel-bin", run_timeout="30", idle_timeout="30")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        deadline = time.monotonic() + 20
        while process.poll() is None and time.monotonic() < deadline:
            _write_cancel(artifacts, ATTEMPT_ID)
            time.sleep(0.05)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode in (0, 82), stderr or stdout
    status = (artifacts / "agent-status.md").read_text(encoding="utf-8").strip()
    assert status in ("Status: needs-review", "Status: cancelled"), status
    assert (status == "Status: cancelled") == (process.returncode == 82), (
        f"status/rc mismatch: {status!r} vs rc={process.returncode}")
    assert not _sleep_3600_pids()


def test_restart_after_cancel_starts_cleanly(tmp_path, monkeypatch):
    """A second attempt in the same artifacts dir runs to completion."""
    source, artifacts = _make_workspace(
        tmp_path, "restart-cancel", '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "restart-cancel-bin")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        _wait_for_runtime(artifacts, process)
        _write_cancel(artifacts, ATTEMPT_ID)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert not _sleep_3600_pids()

    # Restart: same artifacts dir, clean fake that exits 0 after progress.
    fake = tmp_path / "restart-cancel-bin" / "opencode"
    fake.write_text('#!/bin/sh\nprintf "> big-pickle\\n"\nexit 0\n', encoding="utf-8")
    fake.chmod(0o755)
    result = _run_bounded_shell_tree(
        script, cwd=source, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    assert result.returncode == 0, result.stderr or result.stdout
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: needs-review"
    assert not (artifacts / "opencode-cancel.json").exists()
    assert not _sleep_3600_pids()


def test_term_ignoring_worker_escalates_to_kill_and_drains_group(tmp_path, monkeypatch):
    """TERM trap ignores TERM; cancel must KILL the group and prove drain."""
    source, artifacts = _make_workspace(
        tmp_path, "kill-escalate",
        '#!/bin/sh\ntrap "sleep 30; exit 0" TERM\nprintf "> big-pickle\\n"\nsleep 3600 &\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "kill-escalate-bin", grace="2")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        _wait_for_runtime(artifacts, process)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(_sleep_3600_pids()) < 2:
            time.sleep(0.1)
        assert len(_sleep_3600_pids()) >= 2
        pgid = _pgid_of_descendant_sleep()
        assert pgid is not None
        started = time.monotonic()
        _write_cancel(artifacts, ATTEMPT_ID)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
        elapsed = time.monotonic() - started
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert elapsed < 30, f"cancel took {elapsed:.1f}s — TERM trap was not escalated promptly"
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
    assert not _sleep_3600_pids(), f"sleep 3600 survived KILL escalation: {_sleep_3600_pids()}"
    assert not _group_has_live_members(pgid), f"pgid {pgid} still live after KILL escalation"


def test_stale_cancel_marker_does_not_kill_current_worker(tmp_path, monkeypatch):
    """Foreign attempt_id marker: worker survives; own marker then cancels."""
    source, artifacts = _make_workspace(
        tmp_path, "stale-marker", '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 3600\n')
    _env(monkeypatch, tmp_path / "stale-marker-bin")
    script = _build_opencode_script(
        str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=ATTEMPT_ID)
    process = _start(script, source)
    try:
        _wait_for_runtime(artifacts, process)
        _write_cancel(artifacts, FOREIGN_ATTEMPT_ID)
        time.sleep(3)
        assert process.poll() is None, "stale marker terminated the current attempt"
        assert _sleep_3600_pids(), "worker died from stale marker"
        _write_cancel(artifacts, ATTEMPT_ID)
        stdout, stderr = _communicate_bounded_shell_tree(
            process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            _communicate_bounded_shell_tree(process, timeout=10)
    assert process.returncode == 82, stderr or stdout
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
    assert not _sleep_3600_pids()
