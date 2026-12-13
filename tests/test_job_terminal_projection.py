import pytest

from app.job_serializer import serialize_job
from app.models import JobResultResponse
from app.routers import jobs


def _durable(**changes):
    return {
        "version": 1, "submission_key": "fixture-only", "job_id": "j-fixture",
        "session_id": "s-fixture", "command": "echo fixture",
        "status": "failed", "exit_code": 71, "created_at": 100.0,
        "finished_at": 102.0, "stdin_b64": "Zml4dHVyZQ==",
        "worker_token": "fixture-only", "payload_hash": "fixture-only",
        "future_private": "fixture-only", **changes,
    }


@pytest.mark.parametrize("changes", [
    {"version": 2}, {"version": True}, {"version": None},
    {"submission_key": ""}, {"submission_key": " "}, {"submission_key": None},
    {"finished_at": None}, {"finished_at": 99.0},
    {"finished_at": "102"}, {"finished_at": float("inf")},
    {"completed_at": 103.0}, {"created_at": True}, {"created_at": "100"},
    {"created_at": 103.0}, {"progress": []},
])
def test_unqualified_durable_row_is_not_archive_evidence(changes):
    public = JobResultResponse(**serialize_job(_durable(**changes), redact=True))
    assert public.progress["remote_exit_evidence_unproven"] is True


@pytest.mark.parametrize("changes", [
    {"locally_interrupted": True}, {"locally_interrupted": 0},
    {"remote_outcome": "ambiguous"}, {"remote_outcome": "not_started"},
    {"remote_outcome": "unknown"},
])
def test_interruption_flags_survive_response_model(changes):
    public = JobResultResponse(**serialize_job(_durable(**changes), redact=True))
    assert public.progress["locally_interrupted"] is True


def test_exact_durable_result_and_public_field_projection():
    row = _durable()
    public = jobs._serialize_public_job(row, redact=True)
    assert public["created_at"] == 100.0 and public["completed_at"] == 102.0
    assert public["exit_code"] == 71 and public["progress"] == {}
    assert not ({"stdin_b64", "worker_token", "submission_key", "payload_hash",
                 "future_private", "version", "finished_at"} & public.keys())
    assert "completed_at" not in row


def test_known_monotonic_metadata_and_sparse_wait_compatible():
    timeout = {"job_id": "j", "status": "running", "wait_timed_out": True}
    assert jobs._serialize_public_job(timeout, redact=True) == timeout
    timing = dict(timeout, queued_at_mono=1.0, completed_at_mono=2.0)
    assert jobs._serialize_public_job(timing, redact=True) == timing
