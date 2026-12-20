"""Regression tests for registry parity between SSH Gateway and MCP.

Covers D2 (stale singleton), D4 (source/overlay priority), D5 (absolute
path leak), D6 (unavailable registrations in REST), D7 (YAML error
normalization) and the overlay lifecycle (appearance / disappearance).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

import app.workspace.registry as registry_module
from app.workspace.policy import WorkspacePolicyError
from app.workspace.registry import (
    WorkspaceRegistry,
    get_registry,
    load_registry,
    reset_registry,
)


def _write_yaml(path: Path, data: dict) -> None:
    path.write_text(yaml.dump(data), encoding="utf-8")


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """Source registry + optional runtime overlay under a temp root."""
    root = tmp_path / "python"
    root.mkdir()
    for name in ("alpha", "beta", "gamma"):
        (root / name).mkdir()
    source = tmp_path / "projects.yaml"
    _write_yaml(
        source,
        {
            "version": 1,
            "registry_root": str(root),
            "projects": {
                "alpha": {
                    "root": "alpha",
                    "type": "python-service",
                    "description": "source alpha",
                    "tags": [],
                },
                "beta": {
                    "root": "beta",
                    "type": "python-service",
                    "description": "source beta",
                    "tags": [],
                },
            },
        },
    )
    overlay = tmp_path / "runtime-projects.yaml"
    monkeypatch.setenv("MCP_RUNTIME_PROJECTS_PATH", str(overlay))
    monkeypatch.delenv("MCP_SUPERVISOR_JOURNAL_ROOT", raising=False)
    reset_registry()
    yield {"root": root, "source": source, "overlay": overlay}
    reset_registry()


def _overlay_data(**projects):
    return {"version": 1, "projects": projects}


# ── D4: overlay priority ──────────────────────────────────────────


def test_overlay_wins_over_source_for_same_id(layout):
    _write_yaml(
        layout["overlay"],
        _overlay_data(
            alpha={
                "root": "alpha",
                "type": "python-service",
                "description": "overlay alpha",
                "tags": ["overlay"],
            }
        ),
    )
    projects, _ = load_registry(layout["source"])
    assert projects["alpha"].description == "overlay alpha"
    assert projects["alpha"].tags == ["overlay"]
    assert projects["beta"].description == "source beta"


def test_overlay_wins_when_source_root_missing_but_overlay_root_exists(layout):
    # Source entry points at a missing root; overlay points at an existing
    # one. The overlay must win and the project must be available.
    _write_yaml(
        layout["source"],
        {
            "version": 1,
            "registry_root": str(layout["root"]),
            "projects": {
                "alpha": {"root": "missing-alpha", "type": "python-service"},
            },
        },
    )
    _write_yaml(
        layout["overlay"],
        _overlay_data(alpha={"root": "alpha", "type": "python-service"}),
    )
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" in projects
    assert "alpha" not in unavailable


def test_overlay_wins_when_overlay_root_missing_but_source_root_exists(layout):
    # Overlay entry points at a missing root; the source entry must not
    # silently resurrect the project -- the overlay is authoritative.
    _write_yaml(
        layout["overlay"],
        _overlay_data(alpha={"root": "missing-alpha", "type": "python-service"}),
    )
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" not in projects
    assert unavailable["alpha"]["source"] == "runtime_overlay"
    assert unavailable["alpha"]["reason"] == "root_missing"


def test_all_intersecting_ids_survive_overlay_priority(layout):
    """Every id present in both stores must remain visible (overlay wins),
    never dropped -- the production registry has 14 such intersections."""
    source = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
    overlay_projects = {}
    for pid in list(source["projects"]):
        overlay_projects[pid] = {
            "root": source["projects"][pid]["root"],
            "type": "python-service",
            "description": f"overlay {pid}",
            "tags": ["overlay"],
        }
    _write_yaml(layout["overlay"], _overlay_data(**overlay_projects))
    conflicts: dict = {}
    projects, _ = load_registry(layout["source"], conflicts=conflicts)
    assert set(projects) == set(source["projects"])
    assert all(projects[pid].description == f"overlay {pid}" for pid in projects)
    assert set(conflicts) == set(source["projects"])
    assert all(c["resolution"] == "runtime_overlay_wins" for c in conflicts.values())


def test_invalid_overlay_mapping_is_reported_unavailable(layout):
    _write_yaml(layout["overlay"], _overlay_data(alpha=None))
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" not in projects
    assert unavailable["alpha"]["source"] == "runtime_overlay"
    assert unavailable["alpha"]["reason"] == "invalid_mapping"


def test_overlay_missing_root_config_is_reported_unavailable(layout):
    _write_yaml(layout["overlay"], _overlay_data(alpha={"type": "python-service"}))
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" not in projects
    assert unavailable["alpha"]["source"] == "runtime_overlay"
    assert unavailable["alpha"]["reason"] == "root_missing_config"


def test_overlay_invalid_root_selector_is_reported_unavailable(layout):
    _write_yaml(
        layout["overlay"],
        _overlay_data(alpha={"root": "alpha", "root_selector": "unknown"}),
    )
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" not in projects
    assert unavailable["alpha"]["source"] == "runtime_overlay"
    assert unavailable["alpha"]["reason"] == "invalid_root_selector"


def test_overlay_root_escape_is_reported_unavailable_without_failing_registry(layout):
    _write_yaml(
        layout["overlay"],
        _overlay_data(alpha={"root": "../outside", "type": "python-service"}),
    )
    unavailable: dict = {}
    projects, _ = load_registry(layout["source"], unavailable=unavailable)
    assert "alpha" not in projects
    assert unavailable["alpha"]["source"] == "runtime_overlay"
    assert unavailable["alpha"]["reason"] == "invalid_root"


def test_overlay_conflict_is_reported_in_unavailable_diagnostics(layout, caplog):
    _write_yaml(
        layout["overlay"],
        _overlay_data(
            alpha={
                "root": "alpha",
                "type": "python-service",
                "description": "overlay alpha",
                "tags": [],
            }
        ),
    )
    with caplog.at_level("WARNING", logger="app.workspace.registry"):
        load_registry(layout["source"])
    assert any(
        "alpha" in record.message and "overlay" in record.message.lower()
        for record in caplog.records
    )


# ── D2: stale singleton detection ─────────────────────────────────


def test_get_registry_reloads_after_source_change(layout):
    first = get_registry(layout["source"])
    assert "gamma" not in first
    data = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
    data["projects"]["gamma"] = {"root": "gamma", "type": "python-service"}
    _write_yaml(layout["source"], data)
    second = get_registry(layout["source"])
    assert "gamma" in second


def test_get_registry_reloads_after_overlay_appears(layout):
    first = get_registry(layout["source"])
    assert "gamma" not in first
    _write_yaml(
        layout["overlay"],
        _overlay_data(gamma={"root": "gamma", "type": "python-service"}),
    )
    second = get_registry(layout["source"])
    assert "gamma" in second


def test_get_registry_reloads_after_overlay_disappears(layout):
    _write_yaml(
        layout["overlay"],
        _overlay_data(gamma={"root": "gamma", "type": "python-service"}),
    )
    first = get_registry(layout["source"])
    assert "gamma" in first
    layout["overlay"].unlink()
    second = get_registry(layout["source"])
    assert "gamma" not in second


def test_get_registry_reloads_after_overlay_change(layout):
    _write_yaml(
        layout["overlay"],
        _overlay_data(gamma={"root": "gamma", "type": "python-service"}),
    )
    first = get_registry(layout["source"])
    assert first.project_info("gamma")["type"] == "python-service"
    _write_yaml(
        layout["overlay"],
        _overlay_data(gamma={"root": "gamma", "type": "node-service"}),
    )
    second = get_registry(layout["source"])
    assert second.project_info("gamma")["type"] == "node-service"


def test_get_registry_keeps_snapshot_when_unchanged(layout):
    first = get_registry(layout["source"])
    second = get_registry(layout["source"])
    assert first is second


def test_get_registry_keeps_old_snapshot_on_corrupt_reload(layout):
    get_registry(layout["source"])
    layout["source"].write_text("projects: [unclosed\n", encoding="utf-8")
    with pytest.raises(WorkspacePolicyError):
        get_registry(layout["source"])
    # Restore the file; the cached snapshot must still be usable.
    layout["source"].write_text(
        yaml.dump(
            {
                "version": 1,
                "registry_root": str(layout["root"]),
                "projects": {
                    "alpha": {"root": "alpha", "type": "python-service"},
                },
            }
        ),
        encoding="utf-8",
    )
    assert "alpha" in get_registry(layout["source"])


def test_get_registry_retries_when_source_changes_during_load(layout, monkeypatch):
    first = get_registry(layout["source"])
    data = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
    data["projects"]["gamma"] = {"root": "gamma", "type": "python-service"}
    _write_yaml(layout["source"], data)

    original_load = WorkspaceRegistry.load
    calls = 0

    def load_then_change(cls, path, *args, **kwargs):
        nonlocal calls
        loaded = original_load(path, *args, **kwargs)
        calls += 1
        if calls == 1:
            changed = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
            changed["projects"]["gamma"]["description"] = "changed during load"
            _write_yaml(layout["source"], changed)
        return loaded

    monkeypatch.setattr(WorkspaceRegistry, "load", classmethod(load_then_change))
    second = get_registry(layout["source"])
    assert calls == 2
    assert second is not first
    assert second.project_info("gamma")["description"] == "changed during load"


def test_get_registry_retries_when_overlay_changes_during_load(layout, monkeypatch):
    first = get_registry(layout["source"])
    _write_yaml(
        layout["overlay"],
        _overlay_data(gamma={"root": "gamma", "type": "python-service"}),
    )

    original_load = WorkspaceRegistry.load
    calls = 0

    def load_then_change(cls, path, *args, **kwargs):
        nonlocal calls
        loaded = original_load(path, *args, **kwargs)
        calls += 1
        if calls == 1:
            _write_yaml(
                layout["overlay"],
                _overlay_data(gamma={
                    "root": "gamma",
                    "type": "node-service",
                    "description": "changed during load",
                }),
            )
        return loaded

    monkeypatch.setattr(WorkspaceRegistry, "load", classmethod(load_then_change))
    second = get_registry(layout["source"])
    assert calls == 2
    assert second is not first
    assert second.project_info("gamma")["type"] == "node-service"


def test_get_registry_preserves_old_snapshot_after_unstable_load(layout, monkeypatch):
    first = get_registry(layout["source"])
    data = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
    data["projects"]["gamma"] = {"root": "gamma", "type": "python-service"}
    _write_yaml(layout["source"], data)

    original_load = WorkspaceRegistry.load
    calls = 0

    def always_change(cls, path, *args, **kwargs):
        nonlocal calls
        loaded = original_load(path, *args, **kwargs)
        calls += 1
        changed = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
        changed["projects"]["gamma"]["description"] = f"mutation-{calls}"
        _write_yaml(layout["source"], changed)
        return loaded

    monkeypatch.setattr(WorkspaceRegistry, "load", classmethod(always_change))
    with pytest.raises(WorkspacePolicyError, match="all 3 load attempts"):
        get_registry(layout["source"])
    assert calls == 3
    assert registry_module._registry is first


# ── D7: YAML error normalization ──────────────────────────────────


def test_load_registry_corrupt_source_raises_policy_error(layout):
    layout["source"].write_text("projects: [unclosed\n", encoding="utf-8")
    with pytest.raises(WorkspacePolicyError, match="Registry file"):
        load_registry(layout["source"])


def test_load_registry_corrupt_overlay_raises_policy_error(layout):
    layout["overlay"].write_text("projects: [unclosed\n", encoding="utf-8")
    with pytest.raises(WorkspacePolicyError, match="Runtime registry overlay"):
        load_registry(layout["source"])


def test_load_registry_empty_source_raises_policy_error(layout):
    layout["source"].write_text("", encoding="utf-8")
    with pytest.raises(WorkspacePolicyError, match="Registry file must be a YAML mapping"):
        load_registry(layout["source"])


def test_load_registry_empty_overlay_is_tolerated(layout):
    layout["overlay"].write_text("", encoding="utf-8")
    projects, _ = load_registry(layout["source"])
    assert set(projects) == {"alpha", "beta"}


def test_load_registry_roots_corrupt_raises_policy_error(layout):
    from app.workspace.registry import load_registry_roots

    layout["source"].write_text("projects: [unclosed\n", encoding="utf-8")
    with pytest.raises(WorkspacePolicyError, match="Registry file"):
        load_registry_roots(layout["source"])


# ── D5: no absolute host paths in project_info ────────────────────


def test_project_info_uses_registry_relative_root(layout):
    registry = WorkspaceRegistry.load(layout["source"])
    info = registry.project_info("alpha", display_root=True)
    assert info["root"] == "alpha"
    assert not os.path.isabs(info["root"])


def test_project_info_falls_back_to_name_outside_allowed_roots(layout):
    registry = WorkspaceRegistry.load(layout["source"], allowed_roots=[])
    info = registry.project_info("alpha", display_root=True)
    assert info["root"] == "alpha"
    assert not os.path.isabs(info["root"])


def test_project_info_default_keeps_absolute_root_for_internal_callers(layout):
    registry = WorkspaceRegistry.load(layout["source"])
    info = registry.project_info("alpha")
    assert info["root"] == str(layout["root"] / "alpha")
    assert os.path.isabs(info["root"])


def test_unavailable_projects_are_exposed_with_relative_roots(layout):
    data = yaml.safe_load(layout["source"].read_text(encoding="utf-8"))
    data["projects"]["ghost"] = {"root": "ghost", "type": "python-service"}
    _write_yaml(layout["source"], data)
    registry = WorkspaceRegistry.load(layout["source"])
    unavailable = registry.list_unavailable_projects()
    assert [row["project_id"] for row in unavailable] == ["ghost"]
    assert unavailable[0]["root"] == "ghost"
    assert unavailable[0]["reason"] == "root_missing"
    assert unavailable[0]["source"] == "source_registry"
    assert "ghost" not in {p["project_id"] for p in registry.list_projects()}
