"""Integration smoke tests for workspace REST endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.workspace.models import ProjectInfo
from app.workspace.registry import WorkspaceRegistry


@pytest.fixture(autouse=True)
def _auth_bypass(monkeypatch):
    """Bypass IP allowlist and set API key for TestClient."""
    monkeypatch.setattr(settings, "api_key", "test-api-key")
    monkeypatch.setattr(settings, "allowed_client_cidrs", "0.0.0.0/0")
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "127.0.0.1/32")
    monkeypatch.setattr(
        "app.auth_middleware.get_client_ip", lambda req, trusted: "127.0.0.1"
    )


@pytest.fixture(autouse=True)
def _workspace_test_registry(monkeypatch, tmp_path: Path):
    """Use a temp project registry instead of host-specific /media/1TB paths."""
    project_ids = [
        "web-ssh-gateway",
        "nod-gateway",
        "quart-platform",
        "quart-core",
        "kojo-bot-service",
        "pricetuner-scraper",
        "tg-audio-bot",
    ]

    projects: dict[str, ProjectInfo] = {}
    for project_id in project_ids:
        root = tmp_path / project_id
        root.mkdir(parents=True)
        projects[project_id] = ProjectInfo(
            project_id=project_id,
            root=root,
            type="app",
            description=f"{project_id} test fixture",
            tags=["test"],
            parent="quart-platform" if project_id in {"quart-core", "kojo-bot-service"} else None,
        )

    web_root = tmp_path / "web-ssh-gateway"
    (web_root / "pyproject.toml").write_text("[project]\nname = 'fixture'\n", encoding="utf-8")
    policy_path = web_root / "app" / "workspace"
    policy_path.mkdir(parents=True)
    (policy_path / "policy.py").write_text(
        "class WorkspacePolicy:\n    pass\n",
        encoding="utf-8",
    )

    registry = WorkspaceRegistry(
        projects,
        [tmp_path],
        granted_scopes={
            "project:read",
            "project:write",
            "workspace:read",
            "workspace:write",
        },
    )

    def fake_get_registry(*_args: Any, **_kwargs: Any) -> WorkspaceRegistry:
        return registry

    monkeypatch.setattr("app.workspace.tools.get_registry", fake_get_registry)
    monkeypatch.setattr("app.workspace.files.get_registry", fake_get_registry)
    monkeypatch.setattr("app.workspace.search.get_registry", fake_get_registry)
    monkeypatch.setattr("app.workspace.git.get_registry", fake_get_registry)
    monkeypatch.setattr("app.workspace.preview.get_registry", fake_get_registry)
    monkeypatch.setattr("app.routers.workspace.get_registry", fake_get_registry)


client = TestClient(app)

API_KEY = "test-api-key"

HEADERS = {"X-API-Key": API_KEY}


def _get(path: str, **kwargs):
    return client.get(path, headers=HEADERS, **kwargs)


def _post(path: str, json: dict[str, Any] | None = None, headers: dict | None = None, **kwargs):
    return client.post(path, json=json, headers=headers or HEADERS, **kwargs)


# ---------------------------------------------------------------------------
# Project listing
# ---------------------------------------------------------------------------


class TestWorkspaceProjects:
    def test_list_projects(self):
        resp = _get("/api/workspace/projects")
        assert resp.status_code == 200
        data = resp.json()
        assert "projects" in data
        assert data["count"] >= 7
        ids = [p["project_id"] for p in data["projects"]]
        assert "web-ssh-gateway" in ids

    def test_project_info(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway")
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "web-ssh-gateway"
        assert "type" in data

    def test_project_info_does_not_leak_absolute_host_path(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway")
        assert resp.status_code == 200
        data = resp.json()
        assert data["root"] == "web-ssh-gateway"
        assert not Path(data["root"]).is_absolute()

    def test_list_projects_reports_unavailable_and_registered_count(self):
        resp = _get("/api/workspace/projects")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == len(data["projects"])
        # The fixture registry has no unavailable entries, so the
        # diagnostic fields stay absent (backwards compatible).
        assert "unavailable_projects" not in data
        assert "registered_count" not in data

    def test_project_info_not_found(self):
        resp = _get("/api/workspace/projects/nonexistent")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Tree
# ---------------------------------------------------------------------------


class TestWorkspaceTree:
    def test_tree_root(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway/tree")
        assert resp.status_code == 200
        data = resp.json()
        assert data["type"] == "directory"
        assert "children" in data

    def test_tree_with_depth(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway/tree?depth=1")
        assert resp.status_code == 200

    def test_tree_not_found(self):
        resp = _get("/api/workspace/projects/nonexistent/tree")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# File read
# ---------------------------------------------------------------------------


class TestWorkspaceFileRead:
    def test_read_file(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/files/read",
            params={"path": "pyproject.toml"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["type"] == "file"
        assert "content" in data
        assert data["truncated"] is False

    def test_read_file_not_found(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/files/read",
            params={"path": "nonexistent.py"},
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# File find
# ---------------------------------------------------------------------------


class TestWorkspaceFindFiles:
    def test_find_files(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/files/find",
            params={"pattern": "*.py", "max_results": 5},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) <= 5


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class TestWorkspaceSearch:
    def test_search(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/search",
            params={"query": "WorkspacePolicy", "max_matches": 3},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["matches"]) <= 3

    def test_search_empty_query(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/search",
            params={"query": ""},
        )
        assert resp.status_code == 422  # FastAPI validation


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------


class TestWorkspaceGit:
    def test_git_status(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway/git/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "is_git_repo" in data

    def test_git_branch(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway/git/branch")
        assert resp.status_code == 200

    def test_git_log(self):
        resp = _get(
            "/api/workspace/projects/web-ssh-gateway/git/log",
            params={"limit": 5},
        )
        assert resp.status_code == 200

    def test_git_diff(self):
        resp = _get("/api/workspace/projects/web-ssh-gateway/git/diff")
        assert resp.status_code == 200

    def test_git_non_repo(self):
        resp = _get("/api/workspace/projects/nod-gateway/git/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("is_git_repo") is False


# ---------------------------------------------------------------------------
# File write — POST /api/workspace/projects/{project_id}/files/write
# ---------------------------------------------------------------------------


@pytest.fixture()
def write_ws(tmp_path: Path):
    """Create a temporary project tree for write endpoint tests."""
    project = tmp_path / "test-project"
    project.mkdir()
    (project / "src").mkdir()
    (project / "src" / "main.py").write_text("print('hello')\n")
    (project / ".env").write_text("SECRET=abc\n")
    return {"tmp_path": tmp_path, "project": project}


def _mock_registry(project_root: Path):
    """Return a WorkspaceRegistry pointing at *project_root*."""
    from app.workspace.models import ProjectInfo

    projects = {
        "test-project": ProjectInfo(
            project_id="test-project",
            root=project_root,
            type="app",
            description="test",
            tags=[],
        )
    }
    return WorkspaceRegistry(
        projects,
        [project_root.parent],
        granted_scopes={
            "project:read",
            "project:write",
            "workspace:read",
            "workspace:write",
        },
    )


def _mock_master_identity():
    """Return a master AuthIdentity."""
    from app.auth_middleware import AuthIdentity

    return AuthIdentity(
        token_type="master", token=API_KEY, name="master", scopes=("*",)
    )


def _mock_agent_identity(scopes: tuple[str, ...] = ()):
    """Return an agent AuthIdentity with the given scopes."""
    from app.auth_middleware import AuthIdentity

    return AuthIdentity(
        token_type="agent", token="agent-token", name="agent", scopes=scopes
    )


def test_candidate_maintenance_contention_rest_and_mcp(tmp_path, monkeypatch):
    from app.workspace.maintenance import candidate_directory_admission
    from examples.mcp_server.mcp_infra.adapters import workspace as mcp_workspace

    root = tmp_path / ".mcp-candidate-clones" / "candidate-rest-test"
    root.mkdir(parents=True)
    registry = _mock_registry(root)
    monkeypatch.setattr(settings, "workspace_readonly", False)
    monkeypatch.setattr("app.routers.workspace.get_registry", lambda: registry)
    monkeypatch.setattr(mcp_workspace, "_server_workspace_registry", lambda: registry)
    with candidate_directory_admission(root, exclusive=True):
        response = _post(
            "/api/workspace/projects/test-project/files/write",
            json={"path": "out.txt", "content": "new content"},
        )
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "WORKSPACE_CONTENDED"
        assert response.json()["detail"]["retryable"] is True
        result = mcp_workspace.gateway_workspace_file_write("test-project", "out.txt", "new content")
        assert result["ok"] is False
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert result["error"]["retryable"] is True
        assert not (root / "out.txt").exists()
    assert _post(
        "/api/workspace/projects/test-project/files/write",
        json={"path": "out.txt", "content": "new content"},
    ).status_code == 200
    assert (root / "out.txt").read_text() == "new content"


class TestWriteFileEndpoint:
    def test_write_success(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "out.txt", "content": "new content"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert data["size"] > 0
        assert (write_ws["project"] / "out.txt").read_text() == "new content"

    def test_scope_denied(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        from unittest.mock import AsyncMock

        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "out.txt", "content": "data"},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"

    def test_traversal_rejected(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "../escape.txt", "content": "data"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "TRAVERSALERROR"

    def test_symlink_rejected(self, write_ws):
        sibling = write_ws["tmp_path"] / "other"
        sibling.mkdir()
        (sibling / "loot.txt").write_text("stolen")
        link = write_ws["project"] / "escape_link"
        link.symlink_to(sibling)

        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "escape_link/loot.txt", "content": "hacked"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "SYMLINKESCAPEERROR"

    def test_hidden_path_rejected(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": ".env", "content": "EVIL=true"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "HIDDENPATHERROR" or "HIDDEN" in body["detail"]["code"]

    def test_unknown_project(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/write",
                json={"path": "x.txt", "content": "data"},
            )
        assert resp.status_code == 404

    def test_content_too_large(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        big = "x" * 2_000_001
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "big.txt", "content": big},
            )
        assert resp.status_code == 413
        body = resp.json()
        assert body["detail"]["code"] == "CONTENT_TOO_LARGE"

    def test_no_secret_in_error(self, write_ws):
        """Error responses must not leak absolute file system paths."""
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": ".env", "content": "EVIL=true"},
            )
        assert resp.status_code == 403
        body_text = resp.text
        assert str(write_ws["tmp_path"]) not in body_text

    def test_safe_false_no_receipt(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "out.txt", "content": "data", "safe": False},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "receipt" not in data

    def test_safe_true_receipt_present(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "out.txt", "content": "safe data", "safe": True},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "receipt" in data
        r = data["receipt"]
        assert r["receipt_id"].startswith("rcpt_")
        assert r["operation"] == "write"
        assert r["after_hash"].startswith("sha256:")
        assert r["verified"] is True
        assert (write_ws["project"] / "out.txt").read_text() == "safe data"

    def test_safe_true_receipt_no_content_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "out.txt", "content": "secret stuff", "safe": True},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("content") is None
        assert "secret stuff" not in resp.text

    def test_agent_with_write_scope_safe(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:write",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "agent.txt", "content": "agent data", "safe": True},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 200
        assert "receipt" in resp.json()

    def test_agent_without_write_scope_denied(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:read",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "x.txt", "content": "data", "safe": True},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"


# ---------------------------------------------------------------------------
# File edit — POST /api/workspace/projects/{project_id}/files/edit
# ---------------------------------------------------------------------------


class TestEditFileEndpoint:
    def test_edit_success(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                },
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert data["diff"]
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('world')\n"

    def test_scope_denied(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        from unittest.mock import AsyncMock

        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                },
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"

    def test_traversal_rejected(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "../escape.txt",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 400

    def test_symlink_rejected(self, write_ws):
        sibling = write_ws["tmp_path"] / "other"
        sibling.mkdir()
        (sibling / "loot.txt").write_text("stolen")
        link = write_ws["project"] / "escape_link"
        link.symlink_to(sibling)

        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "escape_link/loot.txt",
                    "old_string": "stolen",
                    "new_string": "hacked",
                },
            )
        assert resp.status_code == 400

    def test_hidden_path_rejected(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": ".env",
                    "old_string": "SECRET",
                    "new_string": "EVIL",
                },
            )
        assert resp.status_code == 403

    def test_unknown_project(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/edit",
                json={
                    "path": "x.txt",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 404

    def test_content_too_large(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        big_new = "y" * 2_000_001
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": big_new,
                },
            )
        assert resp.status_code == 413
        body = resp.json()
        assert body["detail"]["code"] == "CONTENT_TOO_LARGE"

    def test_old_string_not_found(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "DOES_NOT_EXIST",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 404
        body = resp.json()
        assert "not found" in body["detail"].get("message", "").lower()

    def test_no_secret_in_error(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": ".env",
                    "old_string": "SECRET",
                    "new_string": "EVIL",
                },
            )
        assert resp.status_code == 403
        body_text = resp.text
        assert str(write_ws["tmp_path"]) not in body_text

    def test_safe_false_no_receipt(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                    "safe": False,
                },
            )
        assert resp.status_code == 200
        assert "receipt" not in resp.json()

    def test_safe_true_receipt_present(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                    "safe": True,
                },
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "receipt" in data
        r = data["receipt"]
        assert r["receipt_id"].startswith("rcpt_")
        assert r["operation"] == "edit"
        assert r["verified"] is True
        assert r["after_hash"].startswith("sha256:")
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('world')\n"

    def test_safe_true_receipt_no_content_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "secret_replacement",
                    "safe": True,
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        receipt = body.get("receipt")
        assert receipt is not None
        assert "content" not in receipt
        assert "patch" not in receipt
        assert "raw" not in receipt


# ---------------------------------------------------------------------------
# Apply patch — POST /api/workspace/projects/{project_id}/files/patch
# ---------------------------------------------------------------------------


def _make_patch(filename: str, old: str, new: str) -> str:
    """Build a minimal unified diff patch."""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    header = f"--- a/{filename}\n+++ b/{filename}\n"
    hunk = f"@@ -1,{len(old_lines)} +1,{len(new_lines)} @@\n"
    body = "".join(
        f"-{line}\n" if not line.endswith("\n") else f"-{line}"
        for line in old_lines
    )
    body += "".join(
        f"+{line}\n" if not line.endswith("\n") else f"+{line}"
        for line in new_lines
    )
    return header + hunk + body


class TestPatchFileEndpoint:
    def test_patch_success(self, write_ws):
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert "backup_hash" in data
        # Response must NOT leak the patch text (v3.1 security)
        assert "patch" not in data or data["patch"] is None
        assert patch_text not in resp.text

    def test_scope_denied(self, write_ws):
        patch_text = _make_patch("src/main.py", "hello", "world")
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        from unittest.mock import AsyncMock

        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"

    def test_traversal_rejected(self, write_ws):
        patch_text = _make_patch("escape.txt", "a", "b")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "../escape.txt", "patch": patch_text},
            )
        assert resp.status_code == 400

    def test_symlink_rejected(self, write_ws):
        sibling = write_ws["tmp_path"] / "other"
        sibling.mkdir()
        (sibling / "loot.txt").write_text("stolen")
        link = write_ws["project"] / "escape_link"
        link.symlink_to(sibling)

        patch_text = _make_patch("escape_link/loot.txt", "stolen", "hacked")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "escape_link/loot.txt", "patch": patch_text},
            )
        assert resp.status_code == 400

    def test_hidden_path_rejected(self, write_ws):
        patch_text = _make_patch(".env", "SECRET", "EVIL")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": ".env", "patch": patch_text},
            )
        assert resp.status_code == 403

    def test_unknown_project(self, write_ws):
        patch_text = _make_patch("x.txt", "a", "b")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/patch",
                json={"path": "x.txt", "patch": patch_text},
            )
        assert resp.status_code == 404

    def test_content_too_large(self, write_ws):
        old_content = "print('hello')"
        new_content = "y" * 2_000_001
        patch_text = _make_patch("src/main.py", old_content, new_content)
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text},
            )
        assert resp.status_code == 413

    def test_invalid_patch_rejected(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": "this is not a patch"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "PATCHERROR"

    def test_binary_content_rejected(self, write_ws):
        """Binary (non-UTF-8) content must be rejected."""
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = client.post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": "bin.txt", "content": "data"},
                content=b'{"path":"bin.txt","content":"\xff\xfe"}',
                headers={**HEADERS, "Content-Type": "application/json"},
            )
        # FastAPI may reject malformed JSON or decode errors
        assert resp.status_code in (400, 422)

    def test_no_secret_in_error(self, write_ws):
        patch_text = _make_patch(".env", "SECRET", "EVIL")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": ".env", "patch": patch_text},
            )
        assert resp.status_code == 403
        body_text = resp.text
        assert str(write_ws["tmp_path"]) not in body_text

    def test_safe_false_no_receipt(self, write_ws):
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text, "safe": False},
            )
        assert resp.status_code == 200
        assert "receipt" not in resp.json()

    def test_safe_true_receipt_present(self, write_ws):
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text, "safe": True},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "receipt" in data
        r = data["receipt"]
        assert r["receipt_id"].startswith("rcpt_")
        assert r["operation"] == "patch"
        assert r["verified"] is True
        assert r["after_hash"].startswith("sha256:")
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('world')\n"

    def test_safe_true_receipt_no_content_leak(self, write_ws):
        patch_text = _make_patch("src/main.py", "print('hello')", "print('secret')")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={"path": "src/main.py", "patch": patch_text, "safe": True},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("patch") is None
        assert "print('secret')" not in resp.text


# ---------------------------------------------------------------------------
# Preview write — POST /api/workspace/projects/{project_id}/files/preview/write
# ---------------------------------------------------------------------------


class TestPreviewWriteEndpoint:
    def test_preview_write_success(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": "new.txt", "content": "hello world"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert data["path"] == "new.txt"
        assert data["file_exists_before"] is False
        assert data["changed"] is True
        assert data["before_hash"] is None
        assert data["after_hash"] is not None
        assert "diff" in data
        # Must NOT have written to disk
        assert not (write_ws["project"] / "new.txt").exists()

    def test_preview_write_existing_file(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": "src/main.py", "content": "new content"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["file_exists_before"] is True
        assert data["changed"] is True
        # Must NOT have overwritten the file on disk
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('hello')\n"

    def test_preview_write_traversal(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": "../escape.txt", "content": "data"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "TRAVERSALERROR"

    def test_preview_write_hidden_path(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": ".env", "content": "EVIL=true"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert "HIDDEN" in body["detail"]["code"]

    def test_preview_write_unknown_project(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/preview/write",
                json={"path": "x.txt", "content": "data"},
            )
        assert resp.status_code == 404

    def test_preview_write_no_content_leak(self, write_ws):
        """Error must not leak absolute file system paths."""
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": ".env", "content": "EVIL=true"},
            )
        assert resp.status_code == 403
        assert str(write_ws["tmp_path"]) not in resp.text

    def test_agent_with_read_scope(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:read",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": "new.txt", "content": "hello"},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 200
        assert not (write_ws["project"] / "new.txt").exists()

    def test_agent_without_read_scope_denied(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:write",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={"path": "new.txt", "content": "hello"},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"


# ---------------------------------------------------------------------------
# Preview edit — POST /api/workspace/projects/{project_id}/files/preview/edit
# ---------------------------------------------------------------------------


class TestPreviewEditEndpoint:
    def test_preview_edit_success(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                },
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert data["changed"] is True
        assert data["replaced"] is True
        assert "diff" in data
        # Must NOT have changed the file on disk
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('hello')\n"

    def test_preview_edit_traversal(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": "../escape.txt",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 400

    def test_preview_edit_hidden_path(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": ".env",
                    "old_string": "SECRET",
                    "new_string": "EVIL",
                },
            )
        assert resp.status_code == 403

    def test_preview_edit_unknown_project(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/preview/edit",
                json={
                    "path": "x.txt",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 404

    def test_preview_edit_old_string_not_found(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "DOES_NOT_EXIST",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 404
        body = resp.json()
        assert "not found" in body["detail"].get("message", "").lower()

    def test_agent_with_read_scope(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:read",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                },
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 200
        # Must NOT have changed the file on disk
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('hello')\n"

    def test_agent_without_read_scope_denied(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/edit",
                json={
                    "path": "src/main.py",
                    "old_string": "hello",
                    "new_string": "world",
                },
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"


# ---------------------------------------------------------------------------
# Preview patch — POST /api/workspace/projects/{project_id}/files/preview/patch
# ---------------------------------------------------------------------------


class TestPreviewPatchEndpoint:
    def test_preview_patch_success(self, write_ws):
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": "src/main.py", "patch": patch_text},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "test-project"
        assert data["changed"] is True
        assert "diff" in data
        # Must NOT have changed the file on disk
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('hello')\n"

    def test_preview_patch_traversal(self, write_ws):
        patch_text = _make_patch("escape.txt", "a", "b")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": "../escape.txt", "patch": patch_text},
            )
        assert resp.status_code == 400

    def test_preview_patch_hidden_path(self, write_ws):
        patch_text = _make_patch(".env", "SECRET", "EVIL")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": ".env", "patch": patch_text},
            )
        assert resp.status_code == 403

    def test_preview_patch_invalid_patch(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": "src/main.py", "patch": "not a patch"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "PATCHERROR"

    def test_preview_patch_unknown_project(self, write_ws):
        patch_text = _make_patch("x.txt", "a", "b")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/preview/patch",
                json={"path": "x.txt", "patch": patch_text},
            )
        assert resp.status_code == 404

    def test_agent_with_read_scope(self, write_ws):
        from unittest.mock import AsyncMock
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:read",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": "src/main.py", "patch": patch_text},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 200
        # Must NOT have changed the file on disk
        assert (write_ws["project"] / "src" / "main.py").read_text() == "print('hello')\n"

    def test_agent_without_read_scope_denied(self, write_ws):
        from unittest.mock import AsyncMock
        patch_text = _make_patch("src/main.py", "print('hello')", "print('world')")
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/patch",
                json={"path": "src/main.py", "patch": patch_text},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"


# ---------------------------------------------------------------------------
# Verify — POST /api/workspace/projects/{project_id}/files/verify
# ---------------------------------------------------------------------------


class TestVerifyFileEndpoint:
    def test_verify_match(self, write_ws):
        import hashlib
        content = (write_ws["project"] / "src" / "main.py").read_bytes()
        expected_hash = "sha256:" + hashlib.sha256(content).hexdigest()
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={"path": "src/main.py", "expected_hash": expected_hash},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["matches"] is True
        assert data["current_hash"] == expected_hash
        assert data["file_exists"] is True
        assert data["size_bytes"] == len(content)

    def test_verify_mismatch(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={
                    "path": "src/main.py",
                    "expected_hash": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                },
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["matches"] is False
        assert data["file_exists"] is True

    def test_verify_missing_file(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={
                    "path": "nonexistent.txt",
                    "expected_hash": "sha256:abc",
                },
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["matches"] is False
        assert data["current_hash"] is None
        assert data["file_exists"] is False
        assert data["size_bytes"] is None

    def test_verify_traversal(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={"path": "../escape.txt", "expected_hash": "sha256:abc"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["detail"]["code"] == "TRAVERSALERROR"

    def test_verify_hidden_path(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={"path": ".env", "expected_hash": "sha256:abc"},
            )
        assert resp.status_code == 403

    def test_verify_unknown_project(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/nonexistent/files/verify",
                json={"path": "x.txt", "expected_hash": "sha256:abc"},
            )
        assert resp.status_code == 404

    def test_agent_with_read_scope(self, write_ws):
        import hashlib
        from unittest.mock import AsyncMock
        content = (write_ws["project"] / "src" / "main.py").read_bytes()
        expected_hash = "sha256:" + hashlib.sha256(content).hexdigest()
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("project:read",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={"path": "src/main.py", "expected_hash": expected_hash},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 200
        assert resp.json()["matches"] is True

    def test_agent_without_read_scope_denied(self, write_ws):
        from unittest.mock import AsyncMock
        registry = _mock_registry(write_ws["project"])
        identity = _mock_agent_identity(scopes=("ssh:connect",))
        with (
            patch(
                "app.auth_middleware.verify_api_key",
                AsyncMock(return_value=identity),
            ),
            patch(
                "app.routers.workspace.get_registry", return_value=registry
            ),
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/verify",
                json={"path": "src/main.py", "expected_hash": "sha256:abc"},
                headers={"X-API-Key": "agent-token"},
            )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "MISSING_SCOPE"


# ---------------------------------------------------------------------------
# Issue #10: absolute path leak prevention
# ---------------------------------------------------------------------------

_ABS_PATH_PATTERNS = [
    "/media/",
    "/tmp/",
    "/root/",
    "/home/",
    "/var/",
    "/opt/",
    "/srv/",
    "C:\\",
    "D:\\",
]


def _assert_no_absolute_paths(body_text: str, tmp_path: Path):
    """Assert error response contains no host absolute paths."""
    for pattern in _ABS_PATH_PATTERNS:
        assert pattern not in body_text, (
            f"Error response leaks absolute path pattern {pattern!r}"
        )
    assert str(tmp_path) not in body_text, (
        "Error response leaks test fixture tmp_path"
    )


class TestNoAbsolutePathLeak:
    """Issue #10: error messages must not leak host absolute paths."""

    def test_write_missing_parent_no_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={
                    "path": "nonexistent-dir/file.txt",
                    "content": "data",
                },
            )
        assert resp.status_code == 400
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])
        detail = resp.json()["detail"]
        assert "Parent directory does not exist" in detail["message"]
        assert str(write_ws["project"]) not in detail["message"]

    def test_edit_missing_parent_no_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "nonexistent-dir/file.txt",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        # edit calls _exact_read first → "File not found" → 404
        assert resp.status_code == 404
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])

    def test_patch_missing_parent_no_leak(self, write_ws):
        patch_text = _make_patch("nonexistent-dir/file.txt", "a", "b")
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/patch",
                json={
                    "path": "nonexistent-dir/file.txt",
                    "patch": patch_text,
                },
            )
        # patch calls _exact_read first → "File not found" → 404
        assert resp.status_code == 404
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])

    def test_preview_write_missing_parent_no_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/preview/write",
                json={
                    "path": "nonexistent-dir/file.txt",
                    "content": "data",
                },
            )
        assert resp.status_code == 400
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])
        detail = resp.json()["detail"]
        assert "Parent directory does not exist" in detail["message"]

    def test_file_not_found_error_no_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/edit",
                json={
                    "path": "src/does-not-exist.py",
                    "old_string": "a",
                    "new_string": "b",
                },
            )
        assert resp.status_code == 404
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])

    def test_hidden_path_error_no_leak(self, write_ws):
        registry = _mock_registry(write_ws["project"])
        with patch(
            "app.routers.workspace.get_registry", return_value=registry
        ):
            resp = _post(
                "/api/workspace/projects/test-project/files/write",
                json={"path": ".env", "content": "EVIL=true"},
            )
        assert resp.status_code == 403
        _assert_no_absolute_paths(resp.text, write_ws["tmp_path"])
