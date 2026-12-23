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
