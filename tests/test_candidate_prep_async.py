from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.workspace.registry import reset_registry
from examples.mcp_server.candidate_clone import prepare_candidate_clone
from examples.mcp_server.mcp_infra.adapters import supervisor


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
def registry_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    try:
        yield workspace, source, config_dir, journal_root, base
    finally:
        reset_registry()


@pytest.fixture
def adapter_fixture(registry_fixture, monkeypatch: pytest.MonkeyPatch):
    workspace, _source, config_dir, journal_root, base = registry_fixture
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        supervisor,
        "_journal_root_for_project",
        lambda _project, _root: journal_root,
    )
    supervisor._reset_candidate_preparation_jobs()
    try:
        yield workspace, config_dir, journal_root, base
    finally:
        supervisor._reset_candidate_preparation_jobs()


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _registry_text(config_dir: Path) -> str:
    return (config_dir / "projects.yaml").read_text(encoding="utf-8")


def _candidate_dirs(workspace: Path) -> list[Path]:
    root = workspace / ".mcp-candidate-clones"
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir()) if p.name != ".locks"]


def _poll_status(job_id: str, *, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        response = supervisor.candidate_preparation_status(job_id)
        assert response["ok"] is True, response
        last = response["result"]
        if last.get("status") in {
            "completed",
            "cancelled",
            "cancelled_after_registration",
            "failed",
        }:
            return last
        time.sleep(0.05)
    return last


def test_async_submit_returns_job_id_without_blocking(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture

    def _slow(*_args, **_kwargs):
        time.sleep(2)
        raise AssertionError("async submit must not run preparation inline")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _slow)
    started = time.monotonic()
    result = supervisor.prepare_candidate_clone(
        "source-project", "candidate/async", base, async_submit=True
    )
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert result["ok"] is True
    payload = result["result"]
    assert payload["status"] == "running"
    assert payload["outcome"] == "started"
    assert isinstance(payload["job_id"], str) and payload["job_id"]
    assert payload["phases"] == ["resolving"]
    assert payload["phase"] == "resolving"
    assert payload["project"] == "source-project"
    assert payload["branch"] == "candidate/async"
    assert payload["base_ref"] == base
    supervisor._reset_candidate_preparation_jobs()


def test_async_submit_records_phases_in_order(registry_fixture):
    _workspace, _source, config_dir, journal_root, base = registry_fixture
    phases: list[str] = []
    lock = threading.Lock()

    def _record(phase: str) -> None:
        with lock:
            phases.append(phase)

    receipt = prepare_candidate_clone(
        "source-project",
        "candidate/phases",
        base,
        config_dir=config_dir,
        journal_root=journal_root,
        on_phase=_record,
    )
    assert receipt.registered is True
    assert phases == ["resolving", "fetching", "cloning", "checking-out", "registering"]


def test_async_submit_cancellation_before_registration_leaves_no_registry_entry(
    adapter_fixture, monkeypatch
):
    workspace, config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()

    def _blocking(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=10)
        raise AssertionError("cancelled job must not complete preparation")

    # Patch the core to block before registration; the adapter's cancel
    # must settle the job as cancelled and never register.
    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/cancel-early", base, async_submit=True
    )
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
    assert "candidate/cancel-early" not in _registry_text(config_dir)
    assert _candidate_dirs(workspace) == []
    supervisor._reset_candidate_preparation_jobs()


def test_async_submit_cancellation_after_registration_keeps_candidate(adapter_fixture, monkeypatch):
    # Real preparation, cancelled from a phase hook just after the
    # registration phase starts: the candidate must stay registered.
    _workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    phases_seen: list[str] = []

    def _wrap(*args, **kwargs):
        def _on_phase(phase: str) -> None:
            phases_seen.append(phase)
            if phase == "registering":
                cancel = kwargs.get("cancel_event")
                if cancel is not None:
                    cancel.set()

        kwargs["on_phase"] = _on_phase
        return real(*args, **kwargs)

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _wrap)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/cancel-late", base, async_submit=True
    )
    assert submitted["ok"] is True
    final = _poll_status(submitted["result"]["job_id"])
    assert final["status"] == "cancelled_after_registration"
    assert final["result"]["registered"] is True
    assert final["result"]["project_id"] in _registry_text(config_dir)
    assert phases_seen[-1] == "registering"
    supervisor._reset_candidate_preparation_jobs()


def test_async_submit_cancellation_after_registration_keeps_real_candidate(
    adapter_fixture,
):
    workspace, config_dir, _journal_root, base = adapter_fixture
    # Real preparation completes; cancelling afterwards must be a no-op
    # that reports the completed receipt instead of deleting anything.
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/cancel-after-done", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    final = _poll_status(job_id)
    assert final["status"] == "completed"
    assert final["result"]["registered"] is True
    project_id = final["result"]["project_id"]
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "completed"
    assert project_id in _registry_text(config_dir)
    assert (workspace / ".mcp-candidate-clones" / project_id).is_dir()


def test_duplicate_async_submit_returns_same_job_id(adapter_fixture):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    first = supervisor.prepare_candidate_clone(
        "source-project", "candidate/dup", base, async_submit=True
    )
    second = supervisor.prepare_candidate_clone(
        "source-project", "candidate/dup", base, async_submit=True
    )
    assert first["result"]["job_id"] == second["result"]["job_id"]
    final = _poll_status(first["result"]["job_id"])
    assert final["status"] == "completed"
    # Re-submit after completion returns the same job, not a new clone.
    third = supervisor.prepare_candidate_clone(
        "source-project", "candidate/dup", base, async_submit=True
    )
    assert third["result"]["job_id"] == first["result"]["job_id"]
    assert third["result"]["status"] == "completed"
    assert third["result"]["result"]["project_id"] == final["result"]["project_id"]


def test_duplicate_async_submit_same_key_different_ref_is_rejected(adapter_fixture):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    first = supervisor.prepare_candidate_clone(
        "source-project", "candidate/dup-ref", base, async_submit=True
    )
    assert first["ok"] is True
    other = "0" * 40
    second = supervisor.prepare_candidate_clone(
        "source-project", "candidate/dup-ref", other, async_submit=True
    )
    assert second["ok"] is False
    assert second["error"]["code"] == "CANDIDATE_PREPARATION_CONFLICT"


def test_async_submit_cancel_unknown_job_is_typed_error(adapter_fixture):
    result = supervisor.candidate_preparation_cancel("job-does-not-exist")
    assert result["ok"] is False
    assert result["error"]["code"] == "JOB_NOT_FOUND"


def test_async_submit_status_unknown_job_is_typed_error(adapter_fixture):
    result = supervisor.candidate_preparation_status("job-does-not-exist")
    assert result["ok"] is False
    assert result["error"]["code"] == "JOB_NOT_FOUND"


def test_sync_path_unchanged_returns_receipt_dict(adapter_fixture):
    _workspace, config_dir, _journal_root, base = adapter_fixture
    result = supervisor.prepare_candidate_clone("source-project", "candidate/sync", base)
    assert result["ok"] is True
    payload = result["result"]
    assert payload["registered"] is True
    assert payload["recovered"] is False
    assert payload["base_sha"] == base
    assert "job_id" not in payload
    assert payload["project_id"] in _registry_text(config_dir)


def test_core_phase_callback_defaults_to_noop(registry_fixture):
    _workspace, _source, config_dir, journal_root, base = registry_fixture
    receipt = prepare_candidate_clone(
        "source-project",
        "candidate/noop-phase",
        base,
        config_dir=config_dir,
        journal_root=journal_root,
    )
    assert receipt.registered is True
    assert receipt.base_sha == base


def test_core_cancel_before_registration_cleans_partial_clone(registry_fixture):
    workspace, _source, config_dir, journal_root, base = registry_fixture
    cancel = threading.Event()
    phases: list[str] = []

    def _on_phase(phase: str) -> None:
        phases.append(phase)
        if phase == "cloning":
            cancel.set()

    with pytest.raises(Exception) as excinfo:
        prepare_candidate_clone(
            "source-project",
            "candidate/core-cancel",
            base,
            config_dir=config_dir,
            journal_root=journal_root,
            on_phase=_on_phase,
            cancel_event=cancel,
        )
    assert getattr(excinfo.value, "code", None) == "CANCELLED"
    assert "candidate/core-cancel" not in _registry_text(config_dir)
    assert _candidate_dirs(workspace) == []
    assert phases[:2] == ["resolving", "fetching"]


def test_core_cancel_after_registration_keeps_candidate(registry_fixture):
    workspace, _source, config_dir, journal_root, base = registry_fixture
    cancel = threading.Event()

    def _on_phase(phase: str) -> None:
        if phase == "registering":
            cancel.set()

    receipt = prepare_candidate_clone(
        "source-project",
        "candidate/core-cancel-late",
        base,
        config_dir=config_dir,
        journal_root=journal_root,
        on_phase=_on_phase,
        cancel_event=cancel,
    )
    assert receipt.registered is True
    assert receipt.project_id in _registry_text(config_dir)
    assert (workspace / ".mcp-candidate-clones" / receipt.project_id).is_dir()


def test_async_submit_real_preparation_completes_with_receipt(adapter_fixture):
    _workspace, config_dir, _journal_root, base = adapter_fixture
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/real-async", base, async_submit=True
    )
    assert submitted["ok"] is True
    assert submitted["result"]["status"] == "running"
    final = _poll_status(submitted["result"]["job_id"])
    assert final["status"] == "completed"
    assert final["result"]["registered"] is True
    assert final["result"]["base_sha"] == base
    assert final["phases"] == [
        "resolving",
        "fetching",
        "cloning",
        "checking-out",
        "registering",
    ]
    assert final["result"]["project_id"] in _registry_text(config_dir)


def test_async_submit_failure_is_terminal_and_retryable(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture

    def _raise(*_args, **_kwargs):
        raise supervisor.CandidateCloneError(
            "SOURCE_REPO_STALE",
            "source repository cannot resolve the requested base commit",
            retryable=True,
            details={"base_ref": base},
        )

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _raise)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/fails", base, async_submit=True
    )
    final = _poll_status(submitted["result"]["job_id"])
    assert final["status"] == "failed"
    assert final["error"]["code"] == "SOURCE_REPO_STALE"
    assert final["error"]["retryable"] is True
    supervisor._reset_candidate_preparation_jobs()


class _FakeReceipt:
    """Minimal stand-in for CandidateCloneReceipt for blocking mocks."""

    def __init__(self, project_id: str):
        self._project_id = project_id

    def as_dict(self) -> dict:
        return {
            "project_id": self._project_id,
            "source_project": "source-project",
            "branch": "candidate/test",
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


def test_resubmit_after_cancel_before_registration_creates_new_job(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    entered2 = threading.Event()
    release2 = threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(timeout=10)
            raise AssertionError("cancelled job must not complete preparation")
        entered2.set()
        release2.wait(timeout=10)
        return _FakeReceipt("fake-candidate-resubmit")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-cancel", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-cancel", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    assert resubmitted["result"]["status"] == "running"
    assert entered2.wait(timeout=10)

    release.set()
    release2.set()
    final = _poll_status(job_id)
    assert final["status"] == "cancelled"
    assert final["cancelled_before_registration"] is True
    new_final = _poll_status(resubmitted["result"]["job_id"])
    assert new_final["status"] == "completed"
    assert new_final["result"]["project_id"] == "fake-candidate-resubmit"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_after_failed_creates_new_job(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture

    def _raise(*_args, **_kwargs):
        raise supervisor.CandidateCloneError(
            "SOURCE_REPO_STALE",
            "source repository cannot resolve the requested base commit",
            retryable=True,
            details={"base_ref": base},
        )

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _raise)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-failed", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    final = _poll_status(job_id)
    assert final["status"] == "failed"

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-failed", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    new_final = _poll_status(resubmitted["result"]["job_id"])
    assert new_final["status"] == "failed"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_after_cancelled_after_registration_creates_new_job(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            on_phase = _kwargs.get("on_phase")
            if on_phase is not None:
                on_phase("registering")
            entered.set()
            release.wait(timeout=10)
            return _FakeReceipt("fake-candidate-late")
        return _FakeReceipt("fake-candidate-resubmit-late")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-late", base, async_submit=True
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
    assert final["result"]["project_id"] == "fake-candidate-late"
    assert final["project_id"] == "fake-candidate-late"

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-late", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    new_final = _poll_status(resubmitted["result"]["job_id"])
    assert new_final["status"] == "completed"
    assert new_final["result"]["project_id"] == "fake-candidate-resubmit-late"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_during_running_prep_returns_same_job_with_real_phase(
    adapter_fixture, monkeypatch
):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()

    def _blocking(*_args, **_kwargs):
        on_phase = _kwargs.get("on_phase")
        if on_phase is not None:
            on_phase("fetching")
        entered.set()
        release.wait(timeout=10)
        return _FakeReceipt("fake-candidate-running")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-running", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-running", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] == job_id
    assert resubmitted["result"]["status"] == "running"
    assert resubmitted["result"]["phase"] == "fetching"
    assert "fetching" in resubmitted["result"]["phases"]

    release.set()
    final = _poll_status(job_id)
    assert final["status"] == "completed"
    supervisor._reset_candidate_preparation_jobs()


def test_cancel_after_registration_via_public_cancel_while_blocked_in_registering(
    adapter_fixture, monkeypatch
):
    workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    entered = threading.Event()
    release = threading.Event()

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
        "source-project", "candidate/cancel-registering", base, async_submit=True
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
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_with_different_base_ref_after_cancel_creates_new_job(
    adapter_fixture, monkeypatch
):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(timeout=10)
            raise AssertionError("cancelled job must not complete preparation")
        return _FakeReceipt("fake-candidate-other-ref")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-other-ref", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["result"]["status"] == "cancelled"
    release.set()
    assert _poll_status(job_id)["status"] == "cancelled"

    other = "0" * 40
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-other-ref", other, async_submit=True
    )
    assert resubmitted["ok"] is True, resubmitted
    assert resubmitted["result"]["job_id"] != job_id
    assert _poll_status(resubmitted["result"]["job_id"])["status"] == "completed"
    assert _poll_status(job_id)["status"] == "cancelled"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_with_different_base_ref_after_completion_conflicts_immediately(
    adapter_fixture, monkeypatch
):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    monkeypatch.setattr(
        supervisor,
        "_prepare_candidate_clone",
        lambda *_args, **_kwargs: _FakeReceipt("fake-candidate-done"),
    )
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-done-other-ref", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert _poll_status(job_id)["status"] == "completed"

    # A completed job holds a durable candidate, so a different base_ref
    # must fail immediately with CANDIDATE_PREPARATION_CONFLICT instead
    # of starting a worker that dies asynchronously with
    # CANDIDATE_LINEAGE_EXISTS.
    other = "0" * 40
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-done-other-ref", other, async_submit=True
    )
    assert resubmitted["ok"] is False, resubmitted
    assert resubmitted["error"]["code"] == "CANDIDATE_PREPARATION_CONFLICT"
    assert resubmitted["error"]["details"]["job_id"] == job_id
    assert _poll_status(job_id)["status"] == "completed"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_with_different_base_ref_after_cancelled_after_registration_conflicts(
    adapter_fixture, monkeypatch
):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            on_phase = _kwargs.get("on_phase")
            if on_phase is not None:
                on_phase("registering")
            entered.set()
            release.wait(timeout=10)
            return _FakeReceipt("fake-candidate-late-ref")
        return _FakeReceipt("fake-candidate-late-ref-new")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-late-other-ref", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["result"]["status"] == "cancelled_after_registration"
    release.set()
    assert _poll_status(job_id)["status"] == "cancelled_after_registration"

    # cancelled_after_registration keeps the registered candidate, so a
    # different base_ref still conflicts immediately.
    other = "0" * 40
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-late-other-ref", other, async_submit=True
    )
    assert resubmitted["ok"] is False, resubmitted
    assert resubmitted["error"]["code"] == "CANDIDATE_PREPARATION_CONFLICT"
    assert resubmitted["error"]["details"]["job_id"] == job_id
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_with_different_base_ref_after_failed_real_core_creates_new_job(
    adapter_fixture, monkeypatch
):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    calls = {"count": 0}

    def _fail_first(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise supervisor.CandidateCloneError(
                "SOURCE_REPO_STALE",
                "source repository cannot resolve the requested base commit",
                retryable=True,
                details={"base_ref": base},
            )
        return _FakeReceipt("fake-candidate-failed-other-ref")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _fail_first)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-failed-other-ref", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert _poll_status(job_id)["status"] == "failed"

    # failed leaves no durable candidate, so a different base_ref is a
    # legitimate resubmit and starts a fresh job.
    other = "0" * 40
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-failed-other-ref", other, async_submit=True
    )
    assert resubmitted["ok"] is True, resubmitted
    assert resubmitted["result"]["job_id"] != job_id
    assert _poll_status(resubmitted["result"]["job_id"])["status"] == "completed"
    supervisor._reset_candidate_preparation_jobs()


def test_resubmit_after_cancel_while_old_worker_still_alive_succeeds_real_core(
    adapter_fixture, monkeypatch
):
    # Real core: cancel during the cloning phase, then resubmit the same
    # (project, branch, base_ref) before the old worker thread finishes
    # unwinding. The new job must complete, not fail with
    # CANDIDATE_LOCK_TIMEOUT from contending for the lineage lock the
    # old worker still holds.
    _workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}
    calls_lock = threading.Lock()

    def _wrap(*args, **kwargs):
        with calls_lock:
            calls["count"] += 1
            first = calls["count"] == 1
        if first:
            original_on_phase = kwargs.get("on_phase")

            def _on_phase(phase: str) -> None:
                if original_on_phase is not None:
                    original_on_phase(phase)
                if phase == "cloning":
                    entered.set()
                    release.wait(timeout=10)

            kwargs["on_phase"] = _on_phase
        return real(*args, **kwargs)

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _wrap)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-while-alive", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True

    # Resubmit while the old worker is still blocked in cloning.
    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/resubmit-while-alive", base, async_submit=True
    )
    assert resubmitted["ok"] is True, resubmitted
    assert resubmitted["result"]["job_id"] != job_id
    assert resubmitted["result"]["status"] == "running"

    release.set()
    old_final = _poll_status(job_id)
    assert old_final["status"] == "cancelled"
    assert old_final["cancelled_before_registration"] is True
    new_final = _poll_status(resubmitted["result"]["job_id"])
    assert new_final["status"] == "completed", new_final
    assert new_final["result"]["registered"] is True
    assert new_final["result"]["project_id"] in _registry_text(config_dir)
    supervisor._reset_candidate_preparation_jobs()


def test_concurrent_identical_submits_create_single_job(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}
    calls_lock = threading.Lock()

    def _blocking(*_args, **_kwargs):
        with calls_lock:
            calls["count"] += 1
        entered.set()
        release.wait(timeout=10)
        return _FakeReceipt("fake-candidate-concurrent")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    results: list[dict] = []
    errors: list[Exception] = []

    def _submit() -> None:
        try:
            results.append(
                supervisor.prepare_candidate_clone(
                    "source-project", "candidate/concurrent", base, async_submit=True
                )
            )
        except Exception as exc:  # noqa: BLE001 - surface thread failures
            errors.append(exc)

    threads = [threading.Thread(target=_submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert len(results) == 8
    assert {result["result"]["job_id"] for result in results} == {results[0]["result"]["job_id"]}
    assert calls["count"] == 1
    release.set()
    final = _poll_status(results[0]["result"]["job_id"])
    assert final["status"] == "completed"
    supervisor._reset_candidate_preparation_jobs()


def test_cancel_during_cleanup_keeps_cancelled_and_is_idempotent(adapter_fixture, monkeypatch):
    _workspace, _config_dir, _journal_root, base = adapter_fixture
    entered = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def _blocking(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            release.wait(timeout=10)
            raise AssertionError("cancelled job must not complete preparation")
        return _FakeReceipt("fake-candidate-cleanup-resubmit")

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _blocking)
    submitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/cancel-cleanup", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled"
    assert cancelled["result"]["cancelled_before_registration"] is True
    # Repeat cancel while the worker is still blocked (cleanup not settled).
    again = supervisor.candidate_preparation_cancel(job_id)
    assert again["ok"] is True
    assert again["result"]["status"] == "cancelled"
    assert again["result"]["cancelled_before_registration"] is True

    release.set()
    final = _poll_status(job_id)
    assert final["status"] == "cancelled"
    assert final["cancelled_before_registration"] is True

    resubmitted = supervisor.prepare_candidate_clone(
        "source-project", "candidate/cancel-cleanup", base, async_submit=True
    )
    assert resubmitted["ok"] is True
    assert resubmitted["result"]["job_id"] != job_id
    assert _poll_status(resubmitted["result"]["job_id"])["status"] == "completed"
    supervisor._reset_candidate_preparation_jobs()


def test_cancel_during_cleanup_after_registration_keeps_candidate(adapter_fixture, monkeypatch):
    workspace, config_dir, _journal_root, base = adapter_fixture
    real = supervisor._prepare_candidate_clone
    entered = threading.Event()
    release = threading.Event()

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
        "source-project", "candidate/cancel-cleanup-late", base, async_submit=True
    )
    job_id = submitted["result"]["job_id"]
    assert entered.wait(timeout=10)
    cancelled = supervisor.candidate_preparation_cancel(job_id)
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelled_after_registration"
    assert cancelled["result"]["cancelled_before_registration"] is False
    # Repeat cancel while registration is still in flight.
    again = supervisor.candidate_preparation_cancel(job_id)
    assert again["ok"] is True
    assert again["result"]["status"] == "cancelled_after_registration"
    assert again["result"]["cancelled_before_registration"] is False

    release.set()
    assert _wait_for(
        lambda: supervisor.candidate_preparation_status(job_id)["result"].get("result") is not None
    )
    final = _poll_status(job_id)
    assert final["status"] == "cancelled_after_registration"
    assert final["result"]["registered"] is True
    assert final["result"]["project_id"] in _registry_text(config_dir)
    assert (workspace / ".mcp-candidate-clones" / final["result"]["project_id"]).is_dir()
    supervisor._reset_candidate_preparation_jobs()
