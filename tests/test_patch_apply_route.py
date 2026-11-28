"""Tests for POST /api/projects/{project}/apply-patch endpoint."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from app.config import settings


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def _patch_base(monkeypatch):
    monkeypatch.setattr(settings, "api_auth_enabled", True)
    monkeypatch.setattr(settings, "api_key", "secret-42")
    monkeypatch.setattr(settings, "allowed_client_cidrs", "0.0.0.0/0,::1/128")
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "127.0.0.1/32")
    monkeypatch.setattr("app.auth_middleware.get_client_ip", lambda req, trusted: "127.0.0.1")
    monkeypatch.setattr("app.auth_middleware.is_ip_allowed", lambda ip, nets: True)


def _auth_headers():
    return {"X-API-Key": "secret-42"}


def _make_session_mock():
    mgr = MagicMock()
    mgr.get_session = AsyncMock(
        return_value=MagicMock(
            owner_type="master",
            owner_name="admin",
            owner_token_fingerprint="fp",
            is_connected=MagicMock(return_value=True),
        )
    )
    return mgr


def _override_manager(client, mock_mgr):
    from app import state as _app_state

    _app_state.manager = mock_mgr


def test_candidate_patch_contention_before_mutation_and_resume(client, monkeypatch, tmp_path):
    from app import state
    from app.workspace.maintenance import candidate_directory_admission
    from app.workspace.models import ProjectInfo
    from app.workspace.registry import WorkspaceRegistry

    _patch_base(monkeypatch)
    monkeypatch.setattr(settings, "workspace_readonly", False)
    monkeypatch.setattr(state, "manager", _make_session_mock())
    root = tmp_path / ".mcp-candidate-clones" / "candidate-test"
    root.mkdir(parents=True)
    target = root / "file.txt"
    target.write_text("old\n", encoding="utf-8")
    registry = WorkspaceRegistry(
        {"myproject": ProjectInfo("myproject", root, "app", "candidate", [])},
        [tmp_path],
        granted_scopes={"project:read", "project:write", "project:patch"},
    )
    monkeypatch.setattr("app.workspace.registry.get_registry", lambda: registry)
    url = "/api/projects/myproject/apply-patch"
    payload = {
        "session_id": "x",
        "project": "myproject",
        "patch": "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+new\n",
        "expected_hashes": {},
        "strip": 0,
    }
    with candidate_directory_admission(root, exclusive=True):
        preview = client.post(url, json={**payload, "dry_run": True}, headers=_auth_headers())
        assert preview.status_code == 200, preview.text
        blocked = client.post(url, json=payload, headers=_auth_headers())
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "WORKSPACE_CONTENDED"
        assert blocked.json()["detail"]["retryable"] is True
        assert target.read_text() == "old\n"
        assert sorted(p.name for p in root.iterdir()) == ["file.txt"]
    applied = client.post(url, json=payload, headers=_auth_headers())
    assert applied.status_code == 200, applied.text
    assert applied.json()["success"] is True
    assert target.read_text() == "new\n"


def test_apply_patch_requires_auth(client, monkeypatch):
    _patch_base(monkeypatch)
    resp = client.post(
        "/api/projects/myproject/apply-patch",
        json={
            "session_id": "x",
            "patch": "--- a/f\n+++ b/f\n",
            "expected_hashes": {},
        },
    )
    assert resp.status_code == 401


def test_apply_patch_empty_patch_rejected(client, monkeypatch):
    _patch_base(monkeypatch)
    resp = client.post(
        "/api/projects/myproject/apply-patch",
        json={
            "session_id": "x",
            "patch": "",
            "expected_hashes": {},
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_apply_patch_session_not_found(client, monkeypatch):
    _patch_base(monkeypatch)
    mock_mgr = MagicMock()
    mock_mgr.get_session = AsyncMock(return_value=None)
    _override_manager(client, mock_mgr)

    resp = client.post(
        "/api/projects/myproject/apply-patch",
        json={
            "session_id": "nonexistent",
            "project": "myproject",
            "patch": "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n",
            "expected_hashes": {},
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 404
