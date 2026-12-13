"""Managed archive keeps authoritative remote-exit evidence before moving state."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from examples.mcp_server import task_candidate as candidates
from examples.mcp_server.agent_paths import (
    managed_source_bundle_path,
    task_archive_path,
    task_dir,
)
from examples.mcp_server.agent_source_lifecycle import (
    SourceLifecycleError,
    source_directory_admission,
)
from examples.mcp_server.agent_tasks import archive_agent_task

PROJECT = "archive-terminal-fixture"
TASK = "archive-terminal-task-001"
JOB = "job-terminal-001"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setenv("MCP_TASK_CANDIDATE_ROOT", str(tmp_path / "trusted"))
    src = Path(task_dir(PROJECT, TASK))
    dst = Path(task_archive_path(PROJECT, TASK))
    src.mkdir(parents=True)
    (src / "agent-status.md").write_text("Status: completed\n")
    source = managed_source_bundle_path(PROJECT, "0" * 40)
    assert source
    Path(source).parent.mkdir(parents=True)
    return src, dst


def _bind():
    attempt, _ = candidates.resolve_task_attempt_identity(
        project=PROJECT, task_id=TASK, fingerprint="exact-fingerprint"
    )
    candidates.bind_task_attempt_job(
        project=PROJECT, task_id=TASK, attempt_id=attempt,
        fingerprint="exact-fingerprint", job_id=JOB,
    )
    return attempt


def _job(**changes):
    return {
        "job_id": JOB, "status": "completed", "exit_code": 0,
        "created_at": 100.0, "completed_at": 101.0,
        "stdout": "private output must not enter receipt",
        "command": "private command must not enter receipt",
        **changes,
    }


def _receipt():
    return candidates._candidate_task_dir(PROJECT, TASK) / candidates.TERMINAL_OBSERVATION_FILENAME


def _runner(project, script):
    assert project == PROJECT
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
    return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def _archive(job_result, run_script=_runner):
    return archive_agent_task(
        run_script, project=PROJECT, task_id=TASK,
        require_remote_exit=lambda: candidates.record_task_archive_exit_observation(
            project=PROJECT, task_id=TASK, job_result=job_result,
        ),
    )


@pytest.mark.parametrize("exit_code", [0, 7])
def test_receipt_is_durable_before_move_and_repeat_is_readonly(state, exit_code):
    src, dst = state
    attempt = _bind()
    calls = []

    def result(job_id):
        assert job_id == JOB
        # The same inode admission excludes cooperating reservations.
        with pytest.raises(SourceLifecycleError, match="contended"):
            with source_directory_admission(PROJECT):
                pytest.fail("shared admission obtained during archive")
        return _job(exit_code=exit_code, status="completed" if exit_code == 0 else "failed")

    def runner(project, script):
        calls.append(script)
        if 'mv -T -- "$src" "$dst"' in script:
            data = json.loads(_receipt().read_text())
            assert data["attempt_id"] == attempt
            assert data["job_id"] == JOB
            assert data["exit_code"] == exit_code
            assert data["worker_termination_proven"] is False
            assert data["deletion_authorized"] is False
            assert "private" not in _receipt().read_text()
            assert src.exists() and not dst.exists()
        return _runner(project, script)

    archived = _archive(result, runner)
    assert archived["exit_code"] == 0
    assert archived["terminal_observation"]["persisted"] is True
    assert not src.exists() and dst.is_dir()
    assert len(calls) == 2
    before = _receipt().read_bytes()
    stat = _receipt().stat()

    def expired(_):
        pytest.fail("already archived retry must not query the job")

    assert _archive(expired, runner)["stdout"].startswith("already archived")
    assert len(calls) == 3
    assert _receipt().read_bytes() == before
    assert _receipt().stat().st_ino == stat.st_ino
    assert _receipt().stat().st_mtime_ns == stat.st_mtime_ns


@pytest.mark.parametrize("changes", [
    {"status": "running"},
    {"status": "ambiguous", "exit_code": -1},
    {"status": "cancelled"},
    {"status": "failed", "exit_code": -1},
    {"status": "completed", "exit_code": 7},
    {"status": "failed", "exit_code": 0},
    {"exit_code": True},
    {"exit_code": None},
    {"job_id": "wrong-job"},
    {"job_id": None},
    {"completed_at": None},
    {"completed_at": 99.0},
    {"completed_at": float("inf")},
    {"completed_at": float("nan")},
    {"progress": {"locally_interrupted": True}},
    {"progress": {"cancellation_outcome": "ambiguous"}},
])
def test_ambiguous_job_refuses_archive_without_mutation(state, changes):
    src, dst = state
    _bind()
    with pytest.raises(candidates.CandidateError):
        _archive(lambda _: _job(**changes))
    assert src.exists() and not dst.exists()
    assert not _receipt().exists()


@pytest.mark.parametrize("kind", ["missing", "unbound", "expired", "invalid-binding", "write-failure"])
def test_missing_authority_or_receipt_failure_refuses_move(state, monkeypatch, kind):
    src, dst = state
    if kind == "unbound":
        candidates.resolve_task_attempt_identity(
            project=PROJECT, task_id=TASK, fingerprint="exact-fingerprint",
        )
    elif kind != "missing":
        _bind()
    if kind == "invalid-binding":
        path = candidates._candidate_task_dir(PROJECT, TASK) / candidates.ATTEMPT_BINDING_FILENAME
        record = json.loads(path.read_text())
        record["task_id"] = "different-task-001"
        path.write_text(json.dumps(record))
    if kind == "write-failure":
        def fail(*_args):
            raise OSError("injected fsync failure")
        monkeypatch.setattr(candidates, "_atomic_write_json", fail)

    def result(_):
        if kind == "expired":
            raise RuntimeError("job expired")
        if kind in {"missing", "unbound", "invalid-binding"}:
            pytest.fail("untrusted binding must not trigger job lookup")
        return _job()

    with pytest.raises((candidates.CandidateError, OSError)):
        _archive(result)
    assert src.exists() and not dst.exists()
    assert not _receipt().exists()


def test_retry_after_failed_rename_does_not_replace_receipt(state):
    src, dst = state
    _bind()

    def fail_move(project, script):
        if 'mv -T -- "$src" "$dst"' in script:
            return {"exit_code": 47}
        return _runner(project, script)

    assert _archive(lambda _: _job(), fail_move)["exit_code"] == 1
    assert src.exists() and not dst.exists()
    before = _receipt().read_bytes()
    inode = _receipt().stat().st_ino
    with pytest.raises(candidates.CandidateError, match="differs"):
        _archive(lambda _: _job(completed_at=102.0))
    assert src.exists() and not dst.exists()
    assert _receipt().read_bytes() == before
    assert _archive(lambda _: _job())["exit_code"] == 0
    assert _receipt().stat().st_ino == inode
    assert dst.is_dir()


@pytest.mark.parametrize("kind", ["fifo", "symlink", "corrupt"])
def test_unsafe_existing_receipt_never_authorizes_archive(state, kind):
    src, dst = state
    _bind()
    receipt = _receipt()
    if kind == "fifo":
        os.mkfifo(receipt)
    elif kind == "symlink":
        receipt.symlink_to(src / "agent-status.md")
    else:
        receipt.write_text("{}")
    with pytest.raises(candidates.CandidateError):
        _archive(lambda _: _job())
    assert src.exists() and not dst.exists()
    assert receipt.exists()


def test_unsafe_archive_destination_and_missing_source_never_query_job(state):
    src, dst = state
    dst.parent.mkdir()
    dst.symlink_to(src, target_is_directory=True)

    def unexpected(_):
        pytest.fail("invalid archive preflight must not query job")

    assert _archive(unexpected)["exit_code"] == 1
    assert src.exists() and dst.is_symlink()
    dst.unlink()
    src.rename(src.with_name("retained-fixture"))
    assert _archive(unexpected)["exit_code"] == 1
    assert not _receipt().exists()


def test_source_admission_contended_never_queries_or_moves(state):
    src, dst = state
    _bind()
    with source_directory_admission(PROJECT):
        result = _archive(lambda _: pytest.fail("must not query while shared lock held"))
    assert result["code"] == "WORKSPACE_CONTENDED"
    assert src.exists() and not dst.exists()
    assert not _receipt().exists()


def test_public_managed_archive_refuses_missing_trusted_attempt(state, monkeypatch):
    from examples.mcp_server import server
    from examples.mcp_server.mcp_infra.adapters.agent import gateway_archive_agent_task

    src, dst = state
    client = MagicMock()
    client.execute_project_script.side_effect = _runner
    monkeypatch.setattr(server, "client", client)
    result = gateway_archive_agent_task(project=PROJECT, task_id=TASK)
    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert src.exists() and not dst.exists()
    assert client.execute_project_script.call_count == 1
    client.job_result.assert_not_called()


def test_public_managed_archive_records_receipt(state, monkeypatch):
    from examples.mcp_server import server
    from examples.mcp_server.mcp_infra.adapters.agent import gateway_archive_agent_task

    src, dst = state
    _bind()
    client = MagicMock()
    client.execute_project_script.side_effect = _runner
    client.job_result.return_value = _job()
    monkeypatch.setattr(server, "client", client)
    result = gateway_archive_agent_task(project=PROJECT, task_id=TASK)
    assert result["ok"] is True
    assert result["result"]["terminal_observation"]["persisted"] is True
    client.job_result.assert_called_once_with(JOB)
    assert not src.exists() and dst.is_dir()


def test_legacy_mirror_is_not_factual_exit(state):
    from app.job_serializer import serialize_job
    from app.models import JobResultResponse
    src, dst = state
    _bind()
    legacy = {"id": JOB, "status": "failed", "exit_code": 71,
              "completed_at": 101.0}
    public = JobResultResponse(**serialize_job(legacy, redact=True)).model_dump()
    # Display compatibility is distinct from authority.
    assert public["created_at"] == public["completed_at"] == 101.0
    with pytest.raises(candidates.CandidateError):
        _archive(lambda _: public)
    assert src.exists() and not dst.exists() and not _receipt().exists()


@pytest.mark.parametrize("progress", [None, [], "unknown",
    {"locally_interrupted": 0}, {"locally_interrupted": ""},
    {"remote_exit_evidence_unproven": True},
    {"remote_exit_evidence_unproven": "unknown"}])
def test_unqualified_progress_never_authorizes_archive(state, progress):
    src, dst = state
    _bind()
    with pytest.raises(candidates.CandidateError):
        _archive(lambda _: _job(progress=progress))
    assert src.exists() and not dst.exists() and not _receipt().exists()


@pytest.mark.parametrize("exit_code", [True, "71", 71.0, -1, 256, None])
def test_legacy_invalid_exit_not_coerced_to_factual_result(state, exit_code):
    from app.job_serializer import serialize_job
    from app.models import JobResultResponse
    src, dst = state
    _bind()
    row = _job(status="failed", exit_code=exit_code)
    public = JobResultResponse(**serialize_job(row, redact=True)).model_dump()
    assert public["exit_code"] is None
    with pytest.raises(candidates.CandidateError):
        _archive(lambda _: public)
    assert src.exists() and not dst.exists() and not _receipt().exists()
