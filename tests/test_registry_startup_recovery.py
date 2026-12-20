"""D9: automatic registry journal recovery at MCP startup."""

from __future__ import annotations

from pathlib import Path

import pytest

from examples.mcp_server.mcp_infra.adapters import supervisor
from examples.mcp_server.supervisor_integration import RecoveryResult


@pytest.fixture
def registry_layout(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "projects.yaml").write_text("version: 1\nprojects: {}\n", encoding="utf-8")
    journal_base = tmp_path / "journals"
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(journal_base))
    monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(config_dir))
    return config_dir, journal_base


def test_startup_recovery_runs_for_registry_namespace(registry_layout, monkeypatch):
    config_dir, journal_base = registry_layout
    calls = []

    def fake_recover(project_root, journal_root):
        calls.append((Path(project_root), Path(journal_root)))
        return [
            RecoveryResult(
                relative_path="projects.yaml",
                status="restored",
                journal_retained=False,
            )
        ]

    monkeypatch.setattr(supervisor, "recover_pending", fake_recover)
    rows = supervisor.recover_registry_journals_at_startup()

    assert len(calls) == 1
    assert calls[0][0] == config_dir.resolve()
    assert calls[0][1] == supervisor._journal_root_for_project("workspace-registry", config_dir)
    assert rows == [{"path": "projects.yaml", "status": "restored", "journal_retained": False}]


def test_startup_recovery_is_idempotent_when_no_journals(registry_layout, monkeypatch):
    monkeypatch.setattr(supervisor, "recover_pending", lambda *_args: [])
    assert supervisor.recover_registry_journals_at_startup() == []
    assert supervisor.recover_registry_journals_at_startup() == []


def test_startup_recovery_never_blocks_startup_on_error(registry_layout, monkeypatch):
    def boom(*_args):
        raise RuntimeError("journal store unavailable")

    monkeypatch.setattr(supervisor, "recover_pending", boom)
    assert supervisor.recover_registry_journals_at_startup() == []


def test_startup_recovery_noop_when_registry_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(tmp_path / "missing"))
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(tmp_path / "journals"))
    assert supervisor.recover_registry_journals_at_startup() == []
