from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from examples.mcp_server import registered_source_clone
from examples.mcp_server.registered_source_clone import (
    RegisteredSourceCloneError,
    clone_registered_commit_via_bundle,
)


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "source"
    root.mkdir()
    _git("init", "-q", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    _git("config", "user.email", "test@example.invalid", cwd=root)
    (root / "file.txt").write_text("one\n", encoding="utf-8")
    _git("add", "file.txt", cwd=root)
    _git("commit", "-qm", "initial", cwd=root)
    return root, _git("rev-parse", "HEAD", cwd=root)


def test_clone_registered_commit_never_directly_clones_registered_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, head = _repo(tmp_path)
    source_config_before = (source / ".git" / "config").read_bytes()
    destination = tmp_path / "destination"
    real_popen = subprocess.Popen
    calls: list[list[str]] = []

    def recording_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        command = [str(item) for item in argv]
        calls.append(command)
        if "clone" in command and str(source.resolve()) in command:
            raise AssertionError("registered production root must never be a git clone source")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(registered_source_clone.subprocess, "Popen", recording_popen)

    clone_registered_commit_via_bundle(
        source_root=source,
        expected_sha=head,
        destination=destination,
    )

    actual = subprocess.run(
        ["git", "-C", str(destination), "rev-parse", "--verify", f"{head}^{{commit}}"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    assert actual == head
    assert (source / ".git" / "config").read_bytes() == source_config_before
    clone_calls = [command for command in calls if "clone" in command]
    assert len(clone_calls) == 1
    assert any(part.endswith("source.bundle") for part in clone_calls[0])
    assert str(source.resolve()) not in clone_calls[0]
    assert all("safe.directory=*" not in " ".join(command) for command in calls)
    assert all("--global" not in command for command in calls)


def test_clone_registered_commit_accepts_precreated_empty_destination(tmp_path: Path) -> None:
    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"
    destination.mkdir()

    clone_registered_commit_via_bundle(
        source_root=source,
        expected_sha=head,
        destination=destination,
    )

    assert _git("rev-parse", "--verify", f"{head}^{{commit}}", cwd=destination) == head


def test_clone_registered_commit_rejects_wrong_or_missing_commit_without_direct_clone(
    tmp_path: Path,
) -> None:
    source, _head = _repo(tmp_path)
    destination = tmp_path / "destination"

    with pytest.raises(RegisteredSourceCloneError) as excinfo:
        clone_registered_commit_via_bundle(
            source_root=source,
            expected_sha="0" * 40,
            destination=destination,
        )

    assert excinfo.value.phase == "resolve_expected_commit"
    assert not destination.exists()


def test_clone_registered_commit_rejects_malformed_inherited_git_config_before_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"

    def must_not_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("Git must not run after inherited config rejection")

    monkeypatch.setattr(registered_source_clone.subprocess, "run", must_not_run)
    with pytest.raises(RegisteredSourceCloneError) as excinfo:
        clone_registered_commit_via_bundle(
            source_root=source,
            expected_sha=head,
            destination=destination,
            base_env={"GIT_CONFIG_COUNT": "not-an-int"},
        )

    assert excinfo.value.phase == "source_trust"
    assert excinfo.value.retryable is False
    assert not destination.exists()


@pytest.mark.parametrize("precreated", [False, True])
def test_failed_partial_bundle_clone_does_not_poison_destination_or_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, precreated: bool
) -> None:
    """Interrupted clone must not leave a partial .git in caller-owned target."""
    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"
    if precreated:
        destination.mkdir()
        original_inode = destination.stat().st_ino
    original_run = registered_source_clone._run

    def fail_after_partial_git(argv: list[str], **kwargs: Any) -> str:
        if kwargs.get("phase") == "clone_bundle":
            clone_target = Path(argv[-1])
            clone_target.mkdir(exist_ok=True)
            (clone_target / ".git").mkdir(exist_ok=True)
            (clone_target / ".git" / "partial-object").write_text("incomplete", encoding="utf-8")
            raise RegisteredSourceCloneError(
                "synthetic clone failure",
                phase="clone_bundle",
                exit_code=128,
                failure_class="git_failure",
            )
        return original_run(argv, **kwargs)

    with monkeypatch.context() as clone_failure:
        clone_failure.setattr(registered_source_clone, "_run", fail_after_partial_git)
        with pytest.raises(RegisteredSourceCloneError) as excinfo:
            clone_registered_commit_via_bundle(
                source_root=source, expected_sha=head, destination=destination,
            )
        assert excinfo.value.phase == "clone_bundle"
        assert excinfo.value.failure_class == "git_failure"

    if precreated:
        assert destination.is_dir()
        assert destination.stat().st_ino == original_inode
        assert list(destination.iterdir()) == []
    else:
        assert not destination.exists()
    assert not list(tmp_path.glob(".registered-source-*"))
    # A new attempt using the same exact destination is safe without manual
    # wiping of partial Git state.
    clone_registered_commit_via_bundle(
        source_root=source, expected_sha=head, destination=destination,
    )
    assert _git("rev-parse", "--verify", f"{head}^{{commit}}", cwd=destination) == head


@pytest.mark.parametrize("precreated", [False, True])
def test_bundle_clone_verified_sha_mismatch_never_publishes_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, precreated: bool
) -> None:
    """A successful clone still must pass exact SHA verification before publish."""
    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"
    if precreated:
        destination.mkdir()
        original_inode = destination.stat().st_ino
    real_run = registered_source_clone._run

    def reject_staged_commit(argv: list[str], **kwargs: Any) -> str:
        result = real_run(argv, **kwargs)
        if kwargs.get("phase") == "verify_destination_commit":
            return "f" * 40
        return result

    with monkeypatch.context() as failed_verification:
        failed_verification.setattr(registered_source_clone, "_run", reject_staged_commit)
        with pytest.raises(RegisteredSourceCloneError) as excinfo:
            clone_registered_commit_via_bundle(
                source_root=source, expected_sha=head, destination=destination,
            )
        assert excinfo.value.phase == "verify_destination_commit"
    if precreated:
        assert destination.stat().st_ino == original_inode
        assert list(destination.iterdir()) == []
    else:
        assert not destination.exists()
    assert not list(tmp_path.glob(".registered-source-*"))


def test_bundle_clone_preserves_pinned_precreated_directory_inode(tmp_path: Path) -> None:
    import os

    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"
    destination.mkdir(mode=0o755)
    parent_inode = destination.stat().st_ino
    fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
    try:
        clone_registered_commit_via_bundle(
            source_root=source, expected_sha=head, destination=destination,
        )
        assert os.fstat(fd).st_ino == parent_inode == destination.stat().st_ino
        assert _git("rev-parse", "--verify", f"{head}^{{commit}}", cwd=destination) == head
    finally:
        os.close(fd)


def test_bundle_clone_refuses_destination_modified_during_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, head = _repo(tmp_path)
    destination = tmp_path / "destination"
    destination.mkdir()
    real_run = registered_source_clone._run

    def interleaved_writer(argv: list[str], **kwargs: Any) -> str:
        result = real_run(argv, **kwargs)
        if kwargs.get("phase") == "verify_destination_commit":
            destination.rmdir()
            destination.mkdir()
            (destination / "foreign-work.txt").write_text("keep", encoding="utf-8")
        return result

    with monkeypatch.context() as concurrent:
        concurrent.setattr(registered_source_clone, "_run", interleaved_writer)
        with pytest.raises(RegisteredSourceCloneError) as excinfo:
            clone_registered_commit_via_bundle(
                source_root=source, expected_sha=head, destination=destination,
            )
    assert excinfo.value.phase == "validate_destination"
    assert (destination / "foreign-work.txt").read_text(encoding="utf-8") == "keep"
    assert not (destination / ".git").exists()
    assert not list(tmp_path.glob(".registered-source-*"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX Git process-group regression")
@pytest.mark.parametrize("interrupt", [None, KeyboardInterrupt, SystemExit])
def test_git_timeout_reaps_descendant_holding_capture_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException] | None,
) -> None:
    """A timed-out or interrupted Git parent must not strand child processes."""
    pid_marker = tmp_path / "git-worker.pid"
    # Publish only a complete PID. An interrupt between opening the marker
    # and writing the PID used to leave an empty file under runner contention.
    parent = 'sleep 12 & printf "%s\n" "$!" > "$1.tmp" && mv "$1.tmp" "$1"; wait'
    worker_pid: int | None = None
    worker_group: int | None = None
    original_communicate = subprocess.Popen.communicate
    started: float | None = None

    def communicate_after_ready(process, *args, **kwargs):
        nonlocal worker_pid, worker_group, started
        if started is None:
            deadline = time.monotonic() + 5
            while not pid_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            # If setup failed, kill only this Popen-created session before
            # raising so that context-manager teardown cannot hang.
            try:
                worker_pid = int(pid_marker.read_text(encoding="utf-8").strip())
                assert worker_pid > 1 and os.getpgid(worker_pid) == process.pid
                worker_group = process.pid
            except (OSError, ValueError, AssertionError):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                original_communicate(process, timeout=3)
                pytest.fail("Git-like worker did not publish a complete PID in its private group")
            started = time.monotonic()
            if interrupt is not None:
                raise interrupt()
        return original_communicate(process, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate_after_ready)
    reaped = False
    try:
        with pytest.raises(interrupt or RegisteredSourceCloneError) as excinfo:
            registered_source_clone._run(
                ["/bin/sh", "-c", parent, "git-like-worker", str(pid_marker)],
                cwd=tmp_path,
                env=dict(os.environ),
                phase="clone_bundle",
                timeout=2,
            )
        assert started is not None and worker_pid is not None
        elapsed = time.monotonic() - started
        if interrupt is None:
            assert isinstance(excinfo.value, RegisteredSourceCloneError)
            assert excinfo.value.phase == "clone_bundle"
            assert excinfo.value.failure_class == "git_timeout"
            assert excinfo.value.retryable is True
        else:
            assert type(excinfo.value) is interrupt
        # The worker must actually exit; merely observing an exception is
        # insufficient. Keep the original bounded teardown assertion.
        assert elapsed < 7, f"Git descendants survived interruption for {elapsed:.1f}s"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = Path(f"/proc/{worker_pid}/stat")
            try:
                state = status.read_text(encoding="utf-8").split()[2]
            except (FileNotFoundError, ProcessLookupError):
                reaped = True
                break
            if state == "Z":
                reaped = True
                break
            time.sleep(0.05)
        else:
            pytest.fail("Git worker survived timed-out parent")
    finally:
        if not reaped and worker_pid is not None and worker_group is not None:
            try:
                if os.getpgid(worker_pid) == worker_group:
                    os.kill(worker_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(
    ("git_stderr", "expected_class", "expected_retryable"),
    [
        ("fatal: unable to create thread: Resource temporarily unavailable", "resource_pressure", True),
        ("fatal: Permission denied (contains secret-token)", "permission_denied", False),
        ("fatal: unrecognized bundle secret-token", "invalid_bundle", False),
        ("fatal: unknown Git failure secret-token", "git_failure", False),
    ],
)
def test_clone_bundle_failure_reports_only_sanitized_classification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    git_stderr: str,
    expected_class: str,
    expected_retryable: bool,
) -> None:
    class FailedGit:
        returncode = 128

        def __enter__(self) -> FailedGit:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def communicate(self, *, timeout: int) -> tuple[str, str]:
            assert timeout == 1
            return "", git_stderr

    monkeypatch.setattr(registered_source_clone.subprocess, "Popen", lambda *_a, **_kw: FailedGit())
    with pytest.raises(RegisteredSourceCloneError) as excinfo:
        registered_source_clone._run(
            ["git", "clone", "source.bundle", "destination"],
            cwd=tmp_path,
            env={"PATH": "/usr/bin"},
            phase="clone_bundle",
            timeout=1,
        )
    error = excinfo.value
    assert error.phase == "clone_bundle"
    assert error.exit_code == 128
    assert error.failure_class == expected_class
    assert error.retryable is expected_retryable
    assert "secret-token" not in str(error)
