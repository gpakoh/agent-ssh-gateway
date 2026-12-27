"""Independent lifecycle tests for PR #1301 (issue #891).

Written by an independent tester against the public adapter API only:
``prepare_candidate_clone`` / ``candidate_preparation_status`` /
``candidate_preparation_cancel`` in
``examples/mcp_server/mcp_infra/adapters/supervisor.py``.

Note on task item 8: ``candidate_clone.py`` emits exactly the phases
``resolving, fetching, cloning, checking-out, registering``
(``_PREPARATION_PHASES``, candidate_clone.py:89). There is NO ``cleanup``
phase emitted via ``on_phase``; cleanup of partial staging happens
internally on error and ``candidate_cleanup`` is a separate tool. The
cleanup-phase test below therefore asserts the absence of a cleanup phase
and that cancellation during the last pre-registration phase (``cloning``)
still leaves no candidate behind.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.workspace.registry import reset_registry
from examples.mcp_server.mcp_infra.adapters import supervisor

TERMINAL = {"completed", "cancelled", "cancelled_after_registration", "failed"}
KNOWN_PHASES = {"resolving", "fetching", "cloning", "checking-out", "registering"}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def adapter_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(tmp_path / "unused-verifier"))
    monkeypatch.delenv("MCP_AGENT_STATE_ROOT", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source"
    base = _init_repo(source)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "projects.yaml").write_text(
        "version: 1\n"
        f"registry_root: {workspace}\n\n"
        "projects:\n"
        "  source-project:\n"
        "    root: source\n"
        "    type: repository\n"
        "    description: source project\n"
        "    tags: [source]\n",
        encoding="utf-8",
    )
    journal_root = tmp_path / "journals"
    reset_registry()
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        supervisor, "_journal_root_for_project", lambda _project, _root: journal_root
    )
    supervisor._reset_candidate_preparation_jobs()
    try:
        yield workspace, config_dir, journal_root, base
    finally:
        supervisor._reset_candidate_preparation_jobs()
        reset_registry()


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _poll_status(job_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        response = supervisor.candidate_preparation_status(job_id)
        assert response["ok"] is True, response
        last = response["result"]
        if last.get("status") in TERMINAL:
            return last
        time.sleep(0.05)
    return last


def _registry_text(config_dir: Path) -> str:
    return (config_dir / "projects.yaml").read_text(encoding="utf-8")


def _candidate_dirs(workspace: Path) -> list[Path]:
    root = workspace / ".mcp-candidate-clones"
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir()) if p.name != ".locks"]


def _no_job_thread(job_id: str, timeout: float = 20.0) -> bool:
    return _wait_for(
        lambda: (
            not any(
                t.name == f"candidate-prep-{job_id}" and t.is_alive() for t in threading.enumerate()
            )
        ),
        timeout=timeout,
    )


class _FakeReceipt:
    def __init__(self, project_id: str):
        self._project_id = project_id

    def as_dict(self) -> dict:
        return {
            "project_id": self._project_id,
            "source_project": "source-project",
            "branch": "candidate/1301",
            "base_ref": "test",
            "base_sha": "test",
            "head": "test",
            "root": "/tmp/fake",
            "recovered": False,
            "registered": True,
            "clean": True,
            "git_identity": {},
            "recovery_policy": "test",
        }


# 1. Cancel before registration.
def test_1301_cancel_before_registration_no_candidate(adapter_fixture, monkeypatch):
    _workspace, config_dir, _journal_root, base = adapter_fixture
    entered, release = threading.Event(), threading.Event()

    def _blocking(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=10)
        raise supervisor.CandidateCloneError("CANCELLED", "cancelled before registration")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-cancel-early", base, async_submit=True
    )
    assert submitted["ok"] is True
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)

    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True
    assert cancelled["result"]["project_id"] is None

    release.set()
    final = _poll_status(job_id)
    assert final["status"] == "cancelled"
    assert final["cancelled_before_registration"] is True
    assert final["project_id"] is None
    assert "candidate/1301-cancel-early" not in _registry_text(config_dir)
    assert _candidate_dirs(_workspace) == []


# 2. Cancel after registration, blocked in registering phase via public cancel.
def test_1301_cancel_after_registration_blocked_in_registering(adapter_fixture, monkeypatch):
    workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    entered, release = threading.Event(), threading.Event()

    def _wrap(*args, **kwargs):
        original_on_phase = kwargs.get("on_phase")

        def _on_phase(phase: str) -> None:
            if original_on_phase is not None:
                original_on_phase(phase)
            if phase == "registering":
                entered.set()
                release.wait(timeout=10)

        kwargs["on_phase"] = _on_phase
        return real(*args, **kwargs)

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _wrap)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-cancel-registering", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)

    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled_after_registration"
    assert cancelled["result"]["cancelled_before_registration"] is False

    release.set()
    assert _wait_for(
        lambda: supervisor.candidate_preparation_status(job_id)["result"].get("result") is not None
    )
    final = _poll_status(job_id)
    assert final["status"] == "cancelled_after_registration"
    assert final["cancelled_before_registration"] is False
    assert final["result"]["registered"] is True
    assert final["result"]["project_id"] in _registry_text(config_dir)
    assert (workspace / ".mcp-candidate-clones" / final["result"]["project_id"]).is_dir()


# 3. Successful completion: all phases, receipt in registry, resubmit same job_id.
def test_1301_successful_completion_all_phases_and_resubmit_same_job(adapter_fixture):
    _workspace, config_dir, _journal_root, base = adapter_fixture
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-success", base, async_submit=True
    )
    assert submitted["ok"] is True
    job_id = submitted["result"]["job_id"]
    final = _poll_status(job_id)
    assert final["status"] == "completed"
    assert final["phases"] == ["resolving", "fetching", "cloning", "checking-out", "registering"]
    assert final["result"]["registered"] is True
    assert final["result"]["base_sha"] == base
    assert final["result"]["project_id"] in _registry_text(config_dir)

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-success", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] == job_id
    assert resubmitted["result"]["status"] == "completed"
    assert resubmitted["result"]["result"]["project_id"] == final["result"]["project_id"]


# 4. Clone error: terminal failed, resubmit creates new job_id.
def test_1301_clone_error_terminal_failed_and_resubmit_new_job(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    calls = {"count": 0}

    def _raise(*_args, **_kwargs):
        calls["count"] += 1
        raise supervisor.CandidateCloneError(
            "CLONE_FAILED", "clone failed", retryable=True, details={"base_ref": base}
        )

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _raise)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-clone-error", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    final = _poll_status(job_id)
    assert final["status"] == "failed"
    assert final["error"]["code"] == "CLONE_FAILED"

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-clone-error", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    assert _poll_status(resubmitted["result"]["job_id"])["status"] == "failed"
    assert calls["count"] == 2


# 5. Resubmit after cancel: new job_id, status running, old job still cancelled.
def test_1301_resubmit_after_cancel_new_job_old_still_cancelled(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered, release = threading.Event(), threading.Event()
    entered2, release2 = threading.Event(), threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(timeout=10)
            raise supervisor.CandidateCloneError("CANCELLED", "cancelled before registration")
        entered2.set()
        release2.wait(timeout=10)
        return _FakeReceipt("fake-candidate-1301-resubmit")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-resubmit-cancel", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-resubmit-cancel", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    assert resubmitted["result"]["status"] == "running"
    assert entered2.wait(timeout=10)

    release.set()
    release2.set()
    old_final = _poll_status(job_id)
    assert old_final["status"] == "cancelled"
    assert old_final["cancelled_before_registration"] is True
    new_final = _poll_status(resubmitted["result"]["job_id"])
    assert new_final["status"] == "completed"
    assert new_final["result"]["project_id"] == "fake-candidate-1301-resubmit"


# 6. Two concurrent submits (threads) with identical params: one job_id, no duplicate.
def test_1301_concurrent_identical_submits_single_job(adapter_fixture):
    workspace, config_dir, _journal_root, base = adapter_fixture
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def _submit() -> None:
        try:
            barrier.wait(timeout=10)
            results.append(
                supervisor.prepare_candidate_clone(
                    "source-project", "candidate/1301-concurrent", base, async_submit=True
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert len(results) == 2
    assert all(r["ok"] is True for r in results)
    assert results[0]["result"]["job_id"] == results[1]["result"]["job_id"]
    job_id = results[0]["result"]["job_id"]
    final = _poll_status(job_id)
    assert final["status"] == "completed"
    assert len(_candidate_dirs(workspace)) == 1
    import yaml

    projects = yaml.safe_load(_registry_text(config_dir))["projects"]
    assert list(projects).count(final["result"]["project_id"]) == 1


# 7. Repeat cancel: idempotent, same terminal state.
def test_1301_repeat_cancel_idempotent(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered, release = threading.Event(), threading.Event()

    def _blocking(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=10)
        raise supervisor.CandidateCloneError("CANCELLED", "cancelled before registration")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-repeat-cancel", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)

    first = supervisor.candidate_preparation_cancel(job_id)["result"]
    second = supervisor.candidate_preparation_cancel(job_id)["result"]
    for snapshot in (first, second):
        assert snapshot["status"] == "cancelled"
        assert snapshot["cancelled_before_registration"] is True
        assert snapshot["project_id"] is None

    release.set()
    assert _poll_status(job_id)["status"] == "cancelled"
    third = supervisor.candidate_preparation_cancel(job_id)["result"]
    assert third["status"] == "cancelled"
    assert third["cancelled_before_registration"] is True
    assert third["project_id"] is None


# 8. No cleanup phase exists; cancel during cloning (last pre-registration phase).
def test_1301_no_cleanup_phase_cancel_during_cloning(adapter_fixture, monkeypatch):
    workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    entered, release = threading.Event(), threading.Event()
    phases_seen: list[str] = []

    def _wrap(*args, **kwargs):
        original_on_phase = kwargs.get("on_phase")

        def _on_phase(phase: str) -> None:
            phases_seen.append(phase)
            if original_on_phase is not None:
                original_on_phase(phase)
            if phase == "cloning":
                entered.set()
                release.wait(timeout=10)

        kwargs["on_phase"] = _on_phase
        return real(*args, **kwargs)

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _wrap)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-cancel-cloning", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)

    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True

    release.set()
    final = _poll_status(job_id)
    assert final["status"] == "cancelled"
    assert "candidate/1301-cancel-cloning" not in _registry_text(config_dir)
    assert _candidate_dirs(workspace) == []
    # Explicitly: the core never emits a "cleanup" phase.
    assert "cleanup" not in phases_seen
    assert set(phases_seen) <= KNOWN_PHASES


# 9. Resubmit with different base_ref after cancel: new job, no conflict.
def test_1301_resubmit_different_base_ref_after_cancel_no_conflict(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered, release = threading.Event(), threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(timeout=10)
            raise supervisor.CandidateCloneError("CANCELLED", "cancelled before registration")
        return _FakeReceipt("fake-candidate-1301-other-ref")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-other-ref", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    assert supervisor.candidate_preparation_cancel(job_id)["result"]["status"] == "cancelled"
    release.set()
    assert _poll_status(job_id)["status"] == "cancelled"

    other = "0" * 40
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-other-ref", other, async_submit=True
    )
    assert resubmitted["ok"] is True, resubmitted
    assert resubmitted["result"]["job_id"] != job_id
    assert _poll_status(resubmitted["result"]["job_id"])["status"] == "completed"
    assert _poll_status(job_id)["status"] == "cancelled"


# 10. Orphan check: after cancel and after error, no leftover candidates or job threads.
def test_1301_no_orphans_after_cancel_and_error(adapter_fixture, monkeypatch):
    workspace, config_dir, _journal_root, base = adapter_fixture
    entered, release = threading.Event(), threading.Event()

    def _blocking(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=10)
        raise supervisor.CandidateCloneError("CANCELLED", "cancelled before registration")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-orphan-cancel", base, async_submit=True
    )
    cancel_job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    supervisor.candidate_preparation_cancel(cancel_job_id)
    release.set()
    assert _poll_status(cancel_job_id)["status"] == "cancelled"
    assert _no_job_thread(cancel_job_id)

    def _raise(*_args, **_kwargs):
        raise supervisor.CandidateCloneError("CLONE_FAILED", "clone failed")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _raise)
    errored = supervisor.prepare_candidate_clone(
        "source-project", "candidate/1301-orphan-error", base, async_submit=True
    )
    error_job_id = errored["result"]["job_id"]
    assert _poll_status(error_job_id)["status"] == "failed"
    assert _no_job_thread(error_job_id)

    assert _candidate_dirs(workspace) == []
    registry = _registry_text(config_dir)
    assert "candidate/1301-orphan-cancel" not in registry
    assert "candidate/1301-orphan-error" not in registry
