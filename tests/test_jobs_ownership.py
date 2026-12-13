"""Regression tests for the jobs.py IDOR fix.

Before this fix, GET /api/jobs, GET/POST /api/jobs/{id}/{status,result,
cancel,stream,events}, POST /api/jobs/run and POST /api/bulk/execute had
no per-owner authorization at all (only jobs_wait did) — any caller with
jobs:read/jobs:run scope could read, cancel, or live-stream any other
tenant's job output, and jobs_run/bulk_execute could execute commands
against a session_id belonging to a different owner entirely.

These tests call the router coroutines directly (bypassing FastAPI's DI
layer) with hand-built AuthIdentity objects and a mocked job_manager/
manager, so they exercise exactly the new ownership-check code added to
app/routers/jobs.py without the overhead of a full HTTP+JWT round trip.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import state as _state
from app.auth_middleware import AuthIdentity, token_fingerprint
from app.job_manager import JobRecord
from app.routers import jobs as jobs_router
from app.services.command_gate import CommandGateDecision

OWNER_TOKEN = "agent-token-owner"
OTHER_TOKEN = "agent-token-other"


def _identity(token: str, role: str | None = None, token_type: str = "agent") -> AuthIdentity:
    return AuthIdentity(token_type=token_type, token=token, name="agent", role=role)


def _fake_request(path: str = "/api/jobs/run") -> Request:
    """Minimal real Request — slowapi's rate_limit decorator requires an
    actual starlette.requests.Request instance, not a MagicMock."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "query_string": b"",
    }
    return Request(scope)


def _owned_job(job_id: str = "j-1") -> JobRecord:
    job = JobRecord(job_id=job_id, session_id="s-1", command="echo hi")
    job.owner_id = token_fingerprint(OWNER_TOKEN)
    job.status = "completed"
    job.exit_code = 0
    return job


@pytest.fixture(autouse=True)
def _mock_job_manager(monkeypatch):
    manager = AsyncMock()
    manager.cancel_job.return_value = "cancelled"
    manager.resolve_submission_claim_in_memory.return_value = None
    monkeypatch.setattr(_state, "job_manager", manager)
    return manager


class TestJobsStatusResultOwnership:
    @pytest.mark.asyncio
    async def test_owner_can_read_status(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        _mock_job_manager.get_job_status.return_value = {
            "job_id": job.job_id, "status": "completed", "progress": {}, "duration": 1.0,
        }
        result = await jobs_router.jobs_status(job.job_id, _identity(OWNER_TOKEN))
        assert result.status == "completed"

    @pytest.mark.asyncio
    async def test_non_owner_gets_403_on_status(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_status(job.job_id, _identity(OTHER_TOKEN))
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_non_owner_gets_403_on_result(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_result(job.job_id, None, _identity(OTHER_TOKEN))
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_role_can_read_foreign_job_result(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        _mock_job_manager.get_job_result.return_value = job.to_dict()
        result = await jobs_router.jobs_result(job.job_id, None, _identity(OTHER_TOKEN, role="admin"))
        assert result.job_id == job.job_id

    @pytest.mark.asyncio
    async def test_missing_job_is_404_not_403(self, _mock_job_manager, monkeypatch):
        _mock_job_manager.get_job.return_value = None
        queue = MagicMock()
        queue.get_job = AsyncMock(return_value=None)
        monkeypatch.setattr(_state, "redis_queue", queue)
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_status("nope", _identity(OWNER_TOKEN))
        assert exc.value.status_code == 404


class TestJobsCancelOwnership:
    @pytest.mark.asyncio
    async def test_non_owner_cannot_cancel(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel(job.job_id, _identity(OTHER_TOKEN))
        assert exc.value.status_code == 403
        _mock_job_manager.cancel_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_owner_can_cancel(self, _mock_job_manager):
        job = _owned_job()
        _mock_job_manager.get_job.return_value = job
        result = await jobs_router.jobs_cancel(job.job_id, _identity(OWNER_TOKEN))
        assert result["status"] == "cancelled"
        _mock_job_manager.cancel_job.assert_called_once_with(job.job_id)

    @pytest.mark.asyncio
    async def test_evicted_ambiguous_job_preserves_identity_and_blocks_replacement(
        self, _mock_job_manager, monkeypatch
    ):
        _mock_job_manager.get_job.return_value = None
        queue = AsyncMock()
        queue.get_job.return_value = {
            "job_id": "job-retained",
            "status": "ambiguous",
            "owner_id": token_fingerprint(OWNER_TOKEN),
        }
        monkeypatch.setattr(_state, "redis_queue", queue)
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel("job-retained", _identity(OWNER_TOKEN))
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "JOB_WORKER_TERMINATION_UNPROVEN"
        assert exc.value.detail["job_id"] == "job-retained"
        assert exc.value.detail["worker_termination_proven"] is False
        assert exc.value.detail["replacement_allowed_now"] is False
        assert exc.value.detail["retryable"] is False
        _mock_job_manager.cancel_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_evicted_ambiguous_job_is_not_visible_to_foreign_owner(
        self, _mock_job_manager, monkeypatch
    ):
        _mock_job_manager.get_job.return_value = None
        queue = AsyncMock()
        queue.get_job.return_value = {
            "job_id": "job-retained",
            "status": "ambiguous",
            "owner_id": token_fingerprint(OTHER_TOKEN),
        }
        monkeypatch.setattr(_state, "redis_queue", queue)
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel("job-retained", _identity(OWNER_TOKEN))
        assert exc.value.status_code == 403
        _mock_job_manager.cancel_job.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    async def test_evicted_factual_terminal_job_is_not_recancelled(
        self, _mock_job_manager, monkeypatch, status
    ):
        _mock_job_manager.get_job.return_value = None
        queue = AsyncMock()
        queue.get_job.return_value = {
            "job_id": "job-retained",
            "status": status,
            "owner_id": token_fingerprint(OWNER_TOKEN),
        }
        monkeypatch.setattr(_state, "redis_queue", queue)
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel("job-retained", _identity(OWNER_TOKEN))
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "JOB_NOT_CANCELLABLE"
        _mock_job_manager.cancel_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_raced_in_memory_ambiguous_job_never_claims_termination(
        self, _mock_job_manager
    ):
        from app.ssh_manager import ExecutionError

        job = _owned_job("job-race")
        job.status = "ambiguous"
        _mock_job_manager.get_job.return_value = job
        _mock_job_manager.cancel_job.side_effect = ExecutionError(
            "Cannot cancel job with status: ambiguous"
        )
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel(job.job_id, _identity(OWNER_TOKEN))
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "JOB_WORKER_TERMINATION_UNPROVEN"
        assert exc.value.detail["replacement_allowed_now"] is False

    @pytest.mark.asyncio
    async def test_processing_snapshot_does_not_impersonate_running_job(
        self, _mock_job_manager, monkeypatch
    ):
        _mock_job_manager.get_job.return_value = None
        queue = AsyncMock()
        queue.get_job.return_value = {
            "job_id": "job-retained",
            "status": "processing",
            "owner_id": token_fingerprint(OWNER_TOKEN),
        }
        monkeypatch.setattr(_state, "redis_queue", queue)
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_cancel("job-retained", _identity(OWNER_TOKEN))
        assert exc.value.status_code == 404
        _mock_job_manager.cancel_job.assert_not_called()


class TestJobsListFiltering:
    @pytest.mark.asyncio
    async def test_non_admin_only_sees_own_jobs(self, _mock_job_manager):
        mine = _owned_job("j-mine")
        foreign = JobRecord(job_id="j-foreign", session_id="s-2", command="whoami")
        foreign.owner_id = token_fingerprint(OTHER_TOKEN)
        _mock_job_manager.list_jobs.return_value = [mine, foreign]

        result = await jobs_router.jobs_list(None, None, _identity(OWNER_TOKEN))
        assert result.count == 1
        assert result.jobs[0].job_id == "j-mine"

    @pytest.mark.asyncio
    async def test_admin_sees_all_jobs(self, _mock_job_manager):
        mine = _owned_job("j-mine")
        foreign = JobRecord(job_id="j-foreign", session_id="s-2", command="whoami")
        foreign.owner_id = token_fingerprint(OTHER_TOKEN)
        _mock_job_manager.list_jobs.return_value = [mine, foreign]

        result = await jobs_router.jobs_list(None, None, _identity(OWNER_TOKEN, role="admin"))
        assert result.count == 2


class TestJobsRunAndBulkExecuteSessionOwnership:
    @pytest.fixture(autouse=True)
    def _mock_manager(self, monkeypatch):
        manager = AsyncMock()
        monkeypatch.setattr(_state, "manager", manager)
        return manager

    def _foreign_session(self):
        sess = MagicMock()
        sess.owner_type = "agent"
        sess.owner_token_fingerprint = token_fingerprint(OTHER_TOKEN)
        sess.tenant_labels = ()
        return sess

    def _owned_session(self):
        sess = MagicMock()
        sess.owner_type = "agent"
        sess.owner_token_fingerprint = token_fingerprint(OWNER_TOKEN)
        sess.tenant_labels = ()
        return sess

    @pytest.mark.asyncio
    async def test_jobs_run_rejects_foreign_session(self, _mock_manager):
        from app.models import JobRunRequest

        _mock_manager.get_session.return_value = self._foreign_session()
        req = JobRunRequest(session_id="s-foreign", command="echo hi")
        request = _fake_request()
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_run(req, request, _identity(OWNER_TOKEN))
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_jobs_run_forwards_timeout_to_create_job(self, _mock_manager, _mock_job_manager):
        from app.models import JobRunRequest

        _mock_manager.get_session.return_value = self._owned_session()
        _mock_job_manager.create_job.return_value = "job-123"
        req = JobRunRequest(session_id="s-1", command="echo hi", timeout=300)
        request = _fake_request()
        with patch("app.routers.jobs.evaluate_with_access_gate") as mock_gate:
            mock_gate.return_value = CommandGateDecision(
                allowed=True,
                reason="allowed",
                command_root="echo",
                effective_profile="default",
                policy_mode="enforce",
            )
            result = await jobs_router.jobs_run(req, request, _identity(OWNER_TOKEN))
        assert result.job_id == "job-123"
        _mock_job_manager.create_job.assert_awaited_once_with(
            session_id="s-1",
            command="echo hi",
            owner_id=token_fingerprint(OWNER_TOKEN),
            timeout=300,
        )

    @pytest.mark.asyncio
    async def test_jobs_run_defaults_timeout_to_3600(self, _mock_manager, _mock_job_manager):
        from app.models import JobRunRequest

        _mock_manager.get_session.return_value = self._owned_session()
        _mock_job_manager.create_job.return_value = "job-123"
        req = JobRunRequest(session_id="s-1", command="echo hi")
        request = _fake_request()
        with patch("app.routers.jobs.evaluate_with_access_gate") as mock_gate:
            mock_gate.return_value = CommandGateDecision(
                allowed=True,
                reason="allowed",
                command_root="echo",
                effective_profile="default",
                policy_mode="enforce",
            )
            result = await jobs_router.jobs_run(req, request, _identity(OWNER_TOKEN))
        assert result.job_id == "job-123"
        _mock_job_manager.create_job.assert_awaited_once_with(
            session_id="s-1",
            command="echo hi",
            owner_id=token_fingerprint(OWNER_TOKEN),
            timeout=3600,
        )

    @pytest.mark.asyncio
    async def test_bulk_execute_rejects_foreign_session(self, _mock_manager):
        from app.models import BulkExecuteRequest

        _mock_manager.get_session.return_value = self._foreign_session()
        req = BulkExecuteRequest(session_id="s-foreign", commands=["echo hi"])
        request = _fake_request()
        with pytest.raises(HTTPException) as exc:
            await jobs_router.bulk_execute(req, request, _identity(OWNER_TOKEN))
        assert exc.value.status_code == 403


class TestJobsSubmissionResolutionOwnership:
    @pytest.fixture(autouse=True)
    def _mock_redis_queue(self, monkeypatch):
        queue = MagicMock()
        queue._redis = MagicMock()
        queue.resolve_submission_claim = AsyncMock()
        queue.resolve_submission_family_claim = AsyncMock()
        queue.get_job = AsyncMock(return_value=None)
        monkeypatch.setattr(_state, "redis_queue", queue)
        return queue

    @pytest.mark.asyncio
    async def test_owner_can_resolve_exact_submission(
        self, _mock_redis_queue, _mock_job_manager
    ):
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-historical",
            "owner_id": token_fingerprint(OWNER_TOKEN),
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = _owned_job("job-historical")

        result = await jobs_router.jobs_resolve_submission(
            "task:project-key:task-1", _identity(OWNER_TOKEN)
        )

        assert result == {"job_id": "job-historical"}
        _mock_redis_queue.resolve_submission_claim.assert_awaited_once_with(
            "task:project-key:task-1"
        )
        _mock_redis_queue.resolve_submission_family_claim.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_master_can_resolve_unique_attempt_family(
        self, _mock_redis_queue, _mock_job_manager
    ):
        prefix = "task:project-key:task-1:attempt:"
        _mock_redis_queue.resolve_submission_family_claim.return_value = {
            "job_id": "job-family",
            "owner_id": token_fingerprint(OWNER_TOKEN),
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = _owned_job("job-family")

        result = await jobs_router.jobs_resolve_submission(
            prefix,
            _identity(OWNER_TOKEN, token_type="master"),
            True,
        )

        assert result == {"job_id": "job-family"}
        _mock_redis_queue.resolve_submission_family_claim.assert_awaited_once_with(
            prefix
        )
        _mock_redis_queue.resolve_submission_claim.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_agent_jobs_read_identity_cannot_use_attempt_family(
        self, _mock_redis_queue
    ):
        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-1:attempt:",
                _identity(OWNER_TOKEN),
                True,
            )

        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "MASTER_KEY_REQUIRED"
        _mock_redis_queue.resolve_submission_family_claim.assert_not_awaited()
        _mock_redis_queue.resolve_submission_claim.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_terminal_snapshot_can_prove_resolved_submission(
        self, _mock_redis_queue, _mock_job_manager
    ):
        owner_id = token_fingerprint(OWNER_TOKEN)
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-terminal",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = None
        _mock_redis_queue.get_job.return_value = {
            "job_id": "job-terminal",
            "owner_id": owner_id,
            "status": "completed",
        }

        result = await jobs_router.jobs_resolve_submission(
            "task:project-key:task-terminal", _identity(OWNER_TOKEN)
        )

        assert result == {"job_id": "job-terminal"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ids", [{}, {"job_id": "foreign"}, {"job_id": "job-terminal", "id": "foreign"}])
    async def test_unverified_snapshot_identity_does_not_bind_submission(
        self, _mock_redis_queue, _mock_job_manager, ids
    ):
        owner_id = token_fingerprint(OWNER_TOKEN)
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-terminal",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = None
        _mock_redis_queue.get_job.return_value = {
            "owner_id": owner_id,
            "status": "completed",
            **ids,
        }

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-terminal", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "SUBMISSION_JOB_UNVERIFIED"

    @pytest.mark.asyncio
    async def test_unloaded_active_snapshot_does_not_prove_resolved_submission(
        self, _mock_redis_queue, _mock_job_manager
    ):
        owner_id = token_fingerprint(OWNER_TOKEN)
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-processing",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = None
        _mock_redis_queue.get_job.return_value = {
            "job_id": "job-processing",
            "owner_id": owner_id,
            "status": "processing",
        }

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-processing", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "SUBMISSION_JOB_UNVERIFIED"

    @pytest.mark.asyncio
    async def test_claim_without_queryable_job_does_not_bind_fleet(
        self, _mock_redis_queue, _mock_job_manager
    ):
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-claim-only",
            "owner_id": token_fingerprint(OWNER_TOKEN),
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.get_job.return_value = None
        _mock_redis_queue.get_job.return_value = None

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-claim-only", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "SUBMISSION_JOB_UNVERIFIED"

    @pytest.mark.asyncio
    async def test_non_owner_cannot_resolve_submission(self, _mock_redis_queue):
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-foreign",
            "owner_id": token_fingerprint(OTHER_TOKEN),
            "payload_hash": "b" * 64,
        }

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-1", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_in_memory_active_job_recovers_evicted_exact_submission(
        self, _mock_redis_queue, _mock_job_manager
    ):
        owner_id = token_fingerprint(OWNER_TOKEN)
        claim = {
            "job_id": "job-memory-only",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }
        _mock_redis_queue.resolve_submission_claim.return_value = None
        _mock_job_manager.resolve_submission_claim_in_memory.return_value = claim
        job = _owned_job("job-memory-only")
        job.owner_id = owner_id
        job.status = "running"
        _mock_job_manager.get_job.return_value = job

        result = await jobs_router.jobs_resolve_submission(
            "task:project-key:task-memory", _identity(OWNER_TOKEN)
        )

        assert result == {"job_id": "job-memory-only"}
        _mock_job_manager.resolve_submission_claim_in_memory.assert_awaited_once_with(
            "task:project-key:task-memory",
            family=False,
        )

    @pytest.mark.asyncio
    async def test_redis_and_memory_submission_disagreement_fails_closed(
        self, _mock_redis_queue, _mock_job_manager
    ):
        owner_id = token_fingerprint(OWNER_TOKEN)
        _mock_redis_queue.resolve_submission_claim.return_value = {
            "job_id": "job-redis",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }
        _mock_job_manager.resolve_submission_claim_in_memory.return_value = {
            "job_id": "job-memory",
            "owner_id": owner_id,
            "payload_hash": "a" * 64,
        }

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:task-conflict", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "SUBMISSION_BACKEND_UNAVAILABLE"
        _mock_job_manager.get_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_submission_is_404(self, _mock_redis_queue):
        _mock_redis_queue.resolve_submission_claim.return_value = None

        with pytest.raises(HTTPException) as exc:
            await jobs_router.jobs_resolve_submission(
                "task:project-key:missing", _identity(OWNER_TOKEN)
            )

        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "SUBMISSION_NOT_FOUND"


class TestJobsDeadLetterOwnership:
    """T81.4: GET /api/jobs/queue/dead must filter Redis dead-letter
    entries by owner, same as the in-memory JobManager (T80.2)."""

    @pytest.fixture(autouse=True)
    def _mock_redis_queue(self, monkeypatch):
        queue = MagicMock()
        queue._redis = MagicMock()  # truthy — "Redis available" gate
        queue.get_dead_letter_jobs = AsyncMock()
        monkeypatch.setattr(_state, "redis_queue", queue)
        return queue

    @pytest.mark.asyncio
    async def test_non_admin_only_sees_own_dead_letter_jobs(self, _mock_redis_queue):
        mine = {"id": "j-mine", "owner_id": token_fingerprint(OWNER_TOKEN)}
        foreign = {"id": "j-foreign", "owner_id": token_fingerprint(OTHER_TOKEN)}
        _mock_redis_queue.get_dead_letter_jobs.return_value = [mine, foreign]

        result = await jobs_router.jobs_dead_letter(100, _identity(OWNER_TOKEN))
        assert result["count"] == 1
        # serialize_job normalizes Redis "id" to "job_id" (JobRecord shape)
        assert result["jobs"] == [
            {"job_id": "j-mine", "owner_id": token_fingerprint(OWNER_TOKEN)}
        ]

    @pytest.mark.asyncio
    async def test_admin_sees_all_dead_letter_jobs(self, _mock_redis_queue):
        mine = {"id": "j-mine", "owner_id": token_fingerprint(OWNER_TOKEN)}
        foreign = {"id": "j-foreign", "owner_id": token_fingerprint(OTHER_TOKEN)}
        _mock_redis_queue.get_dead_letter_jobs.return_value = [mine, foreign]

        result = await jobs_router.jobs_dead_letter(100, _identity(OWNER_TOKEN, role="admin"))
        assert result["count"] == 2
