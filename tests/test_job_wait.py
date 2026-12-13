"""Tests for GET /api/jobs/{job_id}/wait long-poll endpoint."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from app.config import settings
from app.main import app

MOCK_JOB = {
    "job_id": "job-1",
    "session_id": "s-1",
    "command": "echo hi",
    "status": "completed",
    "stdout": "hi\n",
    "stderr": "",
    "exit_code": 0,
    "created_at": 1000.0,
    "started_at": 1000.1,
    "completed_at": 1000.5,
    "duration": 0.4,
    "error_message": None,
    "progress": {},
    "owner_id": "user:admin",
    "queued_at_mono": None,
    "completed_at_mono": None,
}


class TestJobWaitEndpoint:
    def _setup_mocks(self):
        from app import state as _app_state

        _app_state.job_manager = AsyncMock()
        _app_state.job_manager.wait_for_completion = AsyncMock(return_value=dict(MOCK_JOB))
        _app_state.job_manager.get_job = AsyncMock(return_value=MagicMock(status="completed"))
        _app_state.job_manager.get_job_status = AsyncMock(return_value={})
        _app_state.job_manager.list_jobs = AsyncMock(return_value=[])
        _app_state.job_manager._jobs = {}
        _app_state.job_manager.stop_cleanup_task = AsyncMock()
        _app_state.job_manager.wait_for_all_jobs = AsyncMock()
        _app_state.audit_logger = MagicMock()
        _app_state.manager = AsyncMock()
        _app_state.manager.stop_cleanup_task = AsyncMock()
        _app_state.manager.start_cleanup_task = AsyncMock()
        _app_state.manager.list_sessions = AsyncMock(return_value=[])
        _app_state.event_hook_store = None
        _app_state.delivery_service = None

    def _client(self, monkeypatch):
        self._setup_mocks()
        monkeypatch.setattr(settings, "api_auth_enabled", True)
        monkeypatch.setattr(settings, "api_key", "secret-42")
        monkeypatch.setattr(settings, "allowed_client_cidrs", "0.0.0.0/0,::1/128")
        monkeypatch.setattr(settings, "trusted_proxy_cidrs", "127.0.0.1/32")
        monkeypatch.setattr("app.auth_middleware.get_client_ip", lambda req, trusted: "127.0.0.1")
        return TestClient(app, raise_server_exceptions=False)

    def test_wait_returns_job_result(self, monkeypatch):
        client = self._client(monkeypatch)
        resp = client.get(
            "/api/jobs/job-1/wait?timeout=30",
            headers={"X-API-Key": "secret-42"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["job_id"] == "job-1"
        assert data["status"] == "completed"

    def test_wait_timeout_param_validated(self, monkeypatch):
        client = self._client(monkeypatch)
        resp = client.get(
            "/api/jobs/job-1/wait?timeout=0.01",
            headers={"X-API-Key": "secret-42"},
        )
        assert resp.status_code == 422

    def test_wait_timeout_too_large(self, monkeypatch):
        client = self._client(monkeypatch)
        resp = client.get(
            "/api/jobs/job-1/wait?timeout=999",
            headers={"X-API-Key": "secret-42"},
        )
        assert resp.status_code == 422

    def test_wait_no_auth_returns_401(self, monkeypatch):
        client = self._client(monkeypatch)
        resp = client.get("/api/jobs/job-1/wait?timeout=30")
        assert resp.status_code == 401

    def test_wait_returns_terminal_snapshot_when_job_evicted_from_memory(self, monkeypatch):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        redis = MagicMock()
        redis._redis = MagicMock()
        redis.get_job = AsyncMock(return_value=dict(MOCK_JOB))
        _app_state.redis_queue = redis

        resp = client.get(
            "/api/jobs/job-1/wait?timeout=30",
            headers={"X-API-Key": "secret-42"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["job_id"] == "job-1"
        assert data["status"] == "completed"
        assert data["stdout"] == "hi\n"

    def test_wait_fails_closed_to_404_when_redis_job_not_terminal(self, monkeypatch):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        redis = MagicMock()
        redis._redis = MagicMock()
        running = dict(MOCK_JOB)
        running["status"] = "running"
        redis.get_job = AsyncMock(return_value=running)
        _app_state.redis_queue = redis

        resp = client.get(
            "/api/jobs/job-1/wait?timeout=30",
            headers={"X-API-Key": "secret-42"},
        )
        assert resp.status_code == 404

    @pytest.mark.parametrize("changes, unproven, interrupted", [
        ({}, False, False),
        ({"remote_outcome": "ambiguous", "locally_interrupted": True}, False, True),
        ({"version": 2}, True, False),
    ])
    def test_terminal_redis_projection_across_public_routes(
        self, monkeypatch, changes, unproven, interrupted,
    ):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        private = {
            "submission_key": "fixture-only",
            "stdin_b64": "Zml4dHVyZQ==",
            "worker_token": "fixture-only",
            "payload_hash": "fixture-only",
            "future_private": "fixture-only",
        }
        row = dict(
            MOCK_JOB, **private, version=1, status="failed", exit_code=71,
            finished_at=1000.5,
        )
        row.pop("completed_at")
        row.update(changes)
        redis = MagicMock()
        redis.get_job = AsyncMock(return_value=row)
        redis.get_dead_letter_jobs = AsyncMock(return_value=[row])
        monkeypatch.setattr(_app_state, "redis_queue", redis)
        headers = {"X-API-Key": "secret-42"}
        responses = {}
        for route in ("result", "status", "wait"):
            resp = client.get(f"/api/jobs/job-1/{route}", headers=headers)
            assert resp.status_code == 200
            responses[route] = resp.json()
        resp = client.get("/api/jobs/queue/dead", headers=headers)
        assert resp.status_code == 200 and resp.json()["count"] == 1
        responses["dead"] = resp.json()["jobs"][0]
        for route, data in responses.items():
            assert not private.keys() & data.keys()
            assert "finished_at" not in data and "version" not in data
            assert bool(data["progress"].get("remote_exit_evidence_unproven")) is unproven
            assert bool(data["progress"].get("locally_interrupted")) is interrupted
            if route != "status":
                assert data["completed_at"] == (None if unproven else 1000.5)
                assert data["exit_code"] == 71
        assert "completed_at" not in row


    @pytest.mark.parametrize(
        "ids",
        [
            {},
            {"job_id": "other-job"},
            {"id": "other-job"},
            {"job_id": "job-1", "id": "other-job"},
            {"job_id": "other-job", "id": "job-1"},
            {"job_id": None, "id": "job-1"},
            {"job_id": True},
            {"job_id": 1},
            {"job_id": ""},
            {"job_id": " job-1"},
        ],
    )
    def test_retained_snapshot_requires_exact_job_identity(self, monkeypatch, ids):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        row = {key: value for key, value in MOCK_JOB.items() if key != "job_id"}
        row.update(ids)
        redis = MagicMock()
        redis.get_job = AsyncMock(return_value=row)
        monkeypatch.setattr(_app_state, "redis_queue", redis)
        headers = {"X-API-Key": "secret-42"}
        for route in ("status", "result", "wait", "cancel"):
            request = client.post if route == "cancel" else client.get
            resp = request(f"/api/jobs/job-1/{route}", headers=headers)
            assert resp.status_code == 409
            assert resp.json()["detail"]["code"] == "JOB_SNAPSHOT_UNPROVEN"
            assert "other-job" not in resp.text
        _app_state.job_manager.cancel_job.assert_not_awaited()

    @pytest.mark.parametrize(
        "ids", [{"id": "job-1"}, {"job_id": "job-1"}, {"id": "job-1", "job_id": "job-1"}]
    )
    def test_retained_snapshot_accepts_consistent_legacy_and_current_ids(self, monkeypatch, ids):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        row = {key: value for key, value in MOCK_JOB.items() if key != "job_id"}
        row.update(ids)
        redis = MagicMock()
        redis.get_job = AsyncMock(return_value=row)
        monkeypatch.setattr(_app_state, "redis_queue", redis)
        for route in ("status", "result", "wait"):
            resp = client.get(
                f"/api/jobs/job-1/{route}", headers={"X-API-Key": "secret-42"}
            )
            assert resp.status_code == 200
            assert resp.json()["job_id"] == "job-1"
        assert row == {**{k: v for k, v in MOCK_JOB.items() if k != "job_id"}, **ids}

    @pytest.mark.parametrize("snapshot", [[], "malformed", 42, False])
    def test_invalid_redis_snapshot_is_not_absence(self, monkeypatch, snapshot):
        from app import state as _app_state

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        redis = MagicMock()
        redis.get_job = AsyncMock(return_value=snapshot)
        monkeypatch.setattr(_app_state, "redis_queue", redis)
        resp = client.get("/api/jobs/job-1/status", headers={"X-API-Key": "secret-42"})
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "JOB_SNAPSHOT_UNPROVEN"


    @pytest.mark.parametrize(
        "raw, expected_http, expected_code",
        [
            ("{", 409, "JOB_SNAPSHOT_UNPROVEN"),
            ("null", 409, "JOB_SNAPSHOT_UNPROVEN"),
            ("", 409, "JOB_SNAPSHOT_UNPROVEN"),
            ("[]", 409, "JOB_SNAPSHOT_UNPROVEN"),
            (None, 404, "JOB_NOT_FOUND"),
        ],
    )
    def test_retained_snapshot_raw_redis_read(self, monkeypatch, raw, expected_http, expected_code):
        from app import state as _app_state
        from app.redis_queue import RedisJobQueue

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        queue = RedisJobQueue("redis://unused")
        queue._redis = MagicMock()
        queue._redis.get = AsyncMock(return_value=raw)
        monkeypatch.setattr(_app_state, "redis_queue", queue)
        headers = {"X-API-Key": "secret-42"}
        for route in ("status", "result", "wait", "cancel"):
            request = client.post if route == "cancel" else client.get
            resp = request(f"/api/jobs/job-1/{route}", headers=headers)
            assert resp.status_code == expected_http
            assert resp.json()["detail"]["code"] == expected_code

    @pytest.mark.parametrize("connected", [True, False])
    def test_retained_snapshot_backend_failure_is_not_absence(self, monkeypatch, connected):
        from redis.exceptions import ConnectionError

        from app import state as _app_state
        from app.redis_queue import RedisJobQueue

        client = self._client(monkeypatch)
        _app_state.job_manager.get_job = AsyncMock(return_value=None)
        queue = RedisJobQueue("redis://unused")
        if connected:
            queue._redis = MagicMock()
            queue._redis.get = AsyncMock(side_effect=ConnectionError("fixture disconnected"))
        monkeypatch.setattr(_app_state, "redis_queue", queue)
        headers = {"X-API-Key": "secret-42"}
        for route in ("status", "result", "wait", "cancel"):
            request = client.post if route == "cancel" else client.get
            resp = request(f"/api/jobs/job-1/{route}", headers=headers)
            assert resp.status_code == 503
            assert resp.json()["detail"]["code"] == "JOB_SNAPSHOT_UNAVAILABLE"
            assert "fixture disconnected" not in resp.text
