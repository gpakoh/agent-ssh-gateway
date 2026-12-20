"""D3: candidate register/unregister must invalidate BOTH registry caches.

``app.workspace.registry`` and ``mcp_infra.adapters.workspace`` keep
independent singletons.  Resetting only one leaves ``project_list``
serving a stale snapshot until restart.
"""

from __future__ import annotations

import pytest

from app.workspace.registry import reset_registry
from examples.mcp_server import candidate_clone
from examples.mcp_server.mcp_infra.adapters import workspace as workspace_adapter


@pytest.fixture
def layout(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "source").mkdir()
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
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(journal_root))
    monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(config_dir))
    monkeypatch.delenv("MCP_RUNTIME_PROJECTS_PATH", raising=False)
    reset_registry()
    workspace_adapter.reset_workspace_registry_cache()
    yield workspace, config_dir, journal_root
    reset_registry()
    workspace_adapter.reset_workspace_registry_cache()


def _prime_caches(config_dir):
    """Populate both caches from the current on-disk registry."""
    from app.workspace.registry import get_registry

    get_registry(config_dir / "projects.yaml")
    workspace_adapter._get_workspace_registry()


def test_register_candidate_invalidates_both_caches(layout):
    workspace, config_dir, journal_root = layout
    candidate_root = workspace / ".mcp-candidate-clones" / "candidate-demo"
    candidate_root.mkdir(parents=True)
    _prime_caches(config_dir)
    assert workspace_adapter._workspace_registry_cache is not None

    registered, _hash = candidate_clone._register_candidate(
        config_dir=config_dir,
        journal_root=journal_root,
        project_id="candidate-demo",
        root=".mcp-candidate-clones/candidate-demo",
        source_project="source-project",
    )
    assert registered is True
    assert workspace_adapter._workspace_registry_cache is None
    # The MCP cache reloads from disk and sees the new candidate.
    assert "candidate-demo" in workspace_adapter._get_workspace_registry()


def test_unregister_candidate_invalidates_both_caches(layout):
    workspace, config_dir, journal_root = layout
    candidate_root = workspace / ".mcp-candidate-clones" / "candidate-demo"
    candidate_root.mkdir(parents=True)
    registered, _hash = candidate_clone._register_candidate(
        config_dir=config_dir,
        journal_root=journal_root,
        project_id="candidate-demo",
        root=".mcp-candidate-clones/candidate-demo",
        source_project="source-project",
    )
    assert registered is True
    _prime_caches(config_dir)
    assert "candidate-demo" in workspace_adapter._get_workspace_registry()

    candidate_clone._unregister_candidate(
        config_dir=config_dir,
        journal_root=journal_root,
        project_id="candidate-demo",
        root=".mcp-candidate-clones/candidate-demo",
    )
    assert workspace_adapter._workspace_registry_cache is None
    assert "candidate-demo" not in workspace_adapter._get_workspace_registry()
