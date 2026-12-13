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
