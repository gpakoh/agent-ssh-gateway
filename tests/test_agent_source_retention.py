"""Retention inventory must never turn incomplete pin evidence into authority."""

import json
import os
from pathlib import Path

import pytest

from examples.mcp_server.agent_paths import (
    managed_source_bundle_path,
    task_archive_dir,
    task_tasks_dir,
)
from examples.mcp_server.agent_source_retention import inventory_source_retention

PROJECT = "retention-fixture"
NOW = 2_000_000_000
OLD = NOW - 40 * 86400
A = "a" * 40
B = "b" * 40
C = "c" * 40
D = "d" * 64


@pytest.fixture
def roots(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setenv("MCP_AGENT_STATE_ROOT", str(tmp_path / "state"))
    Path(task_tasks_dir(PROJECT)).mkdir(parents=True)
    Path(task_archive_dir(PROJECT)).mkdir(parents=True)
    return tmp_path


def bundle(ref, stamp=OLD):
    path = Path(managed_source_bundle_path(PROJECT, ref))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fixture")
    os.utime(path, (stamp, stamp))
    return path


def task(folder, name, data):
    path = Path(folder) / name
    path.mkdir()
    (path / "task.json").write_text(json.dumps(data))
    return path


def test_active_and_archive_pin_exact_source_refs(roots):
    bundle(A)
    bundle(B)
    bundle(C)
    bundle(D, NOW)
    task(task_tasks_dir(PROJECT), "active-task-001", {"base_ref": A, "managed_source_sha256": "1" * 64})
    task(task_archive_dir(PROJECT), "archive-task-001", {
        "base_ref": A, "source_ref": B, "source_tree_sha": C,
        "source_mode": "dirty_worktree_snapshot", "managed_source_sha256": "2" * 64,
    })
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert result.protected_refs == (A, B)
    assert [row.ref for row in result.review_candidates] == [C]
    assert result.total_bundles == 4
    assert result.deletion_authorized is False
    assert all(Path(managed_source_bundle_path(PROJECT, ref)).exists() for ref in (A, B, C, D))


@pytest.mark.parametrize("bad", ["missing", "malformed", "symlink", "oversized"])
def test_incomplete_task_evidence_fails_closed(roots, bad):
    bundle(A)
    path = Path(task_tasks_dir(PROJECT)) / "broken-task-001"
    path.mkdir()
    meta = path / "task.json"
    if bad == "malformed":
        meta.write_text("{bad")
    if bad == "symlink":
        meta.symlink_to(bundle(B))
    if bad == "oversized":
        meta.write_bytes(b"x" * (1024 * 1024 + 1))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates
    assert not result.deletion_authorized


def test_scan_budget_and_unsafe_bundle_types(roots):
    old = bundle(A)
    bundle(B)
    (old.parent / (C + ".bundle")).symlink_to(old)
    os.link(old, old.parent / (D + ".bundle"))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert result.excluded_entries == 3  # symlink plus both hardlinks
    assert [row.ref for row in result.review_candidates] == [B]
    limited = inventory_source_retention(PROJECT, now=NOW, max_entries=1)
    assert not limited.scan_complete
    assert not limited.review_candidates


def test_absent_state_root_is_not_complete(roots, monkeypatch):
    bundle(A)
    monkeypatch.delenv("MCP_AGENT_STATE_ROOT")
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates

def test_inventory_refuses_while_source_directory_is_admitted(roots):
    from examples.mcp_server.agent_source_lifecycle import source_directory_admission

    path = bundle(A)
    with source_directory_admission(PROJECT):
        with source_directory_admission(PROJECT):
            result = inventory_source_retention(PROJECT, now=NOW)
            assert not result.scan_complete
            assert result.incomplete_reason == "source_lifecycle_contended"
            assert not result.review_candidates
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert [row.ref for row in result.review_candidates] == [A]
    assert path.exists()


def test_source_admission_rejects_symlink_project_directory(roots):
    from examples.mcp_server.agent_source_lifecycle import (
        SourceLifecycleError,
        source_directory_admission,
    )

    path = Path(managed_source_bundle_path(PROJECT, A))
    path.parent.parent.mkdir()
    target = roots / "outside"
    target.mkdir()
    path.parent.symlink_to(target, target_is_directory=True)
    with pytest.raises(SourceLifecycleError):
        with source_directory_admission(PROJECT, create=True):
            pytest.fail("unsafe directory admitted")
    assert not list(target.iterdir())


def test_worker_private_copy_obeys_project_directory_admission(roots):
    import hashlib
    import shutil
    import subprocess
    import sys

    from examples.mcp_server.agent_source_lifecycle import source_directory_admission
    from examples.mcp_server.agent_tools import _WORKER_SECURE_COPY_PY

    path = bundle(A)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    argv = [sys.executable, "-c", _WORKER_SECURE_COPY_PY, str(path), digest]
    with source_directory_admission(PROJECT, exclusive=True):
        blocked = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        if blocked.returncode == 0:
            shutil.rmtree(blocked.stdout.splitlines()[1])
        assert blocked.returncode == 3
        assert "lifecycle admission unavailable" in blocked.stdout
    copied = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=True)
    copy, private_dir = copied.stdout.splitlines()
    try:
        assert Path(copy).read_bytes() == path.read_bytes()
    finally:
        shutil.rmtree(private_dir)


@pytest.mark.parametrize("dirty", [False, True])
def test_publishers_refuse_exclusive_maintenance_before_bundle_creation(roots, monkeypatch, dirty):
    from unittest.mock import Mock

    from examples.mcp_server import agent_sources
    from examples.mcp_server.agent_source_lifecycle import source_directory_admission

    path = bundle(A)

    def unexpected_publication(*args, **kwargs):
        pytest.fail("bundle publication began during maintenance")

    monkeypatch.setattr(agent_sources, "get_registry", lambda: Mock(
        project_info=lambda project: {"root": str(roots)}
    ))
    monkeypatch.setattr(agent_sources, "_source_is_shallow", lambda root: False)
    monkeypatch.setattr(agent_sources, "_publish_dirty_worktree_review_bundle", unexpected_publication)
    monkeypatch.setattr(agent_sources, "_publish_managed_source_bundle", unexpected_publication)
    publish = (
        agent_sources.ensure_dirty_worktree_review_bundle if dirty
        else agent_sources.ensure_managed_source_bundle
    )
    with source_directory_admission(PROJECT, exclusive=True):
        with pytest.raises(agent_sources.ManagedSourceBundleError, match="source_lifecycle_contended"):
            publish(PROJECT, A)
    assert path.read_bytes() == b"fixture"
