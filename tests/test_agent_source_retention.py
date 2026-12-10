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
    monkeypatch.setenv("MCP_TASK_CANDIDATE_ROOT", str(tmp_path / "delivery"))
    (tmp_path / "delivery").mkdir()
    workspace = tmp_path / "workspace"
    (workspace / ".mcp-candidate-clones").mkdir(parents=True)
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(f"version: 1\nregistry_root: {workspace}\nprojects: {{}}\n")
    monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(config))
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
    (path / "task.json").write_text(json.dumps({"task_id": name, **data}))
    return path


@pytest.mark.parametrize("scenario", [
    "complete", "staging", "contended", "wrong_build", "unknown_project", "coordination_only",
])
def test_operator_inventory_cli(roots, monkeypatch, scenario):
    import subprocess
    import sys
    from contextlib import nullcontext

    from examples.mcp_server.agent_source_lifecycle import source_directory_admission

    source = roots / "workspace" / "source"
    source.mkdir()
    (roots / "config" / "projects.yaml").write_text(
        f"version: 1\nregistry_root: {roots / 'workspace'}\nprojects:\n"
        f"  {PROJECT}:\n    root: source\n    type: service\n"
        "  coord-fixture:\n    type: coordination-only\n    gitea_repo: gpakoh/coord-fixture\n"
    )
    monkeypatch.setenv("MCP_COORD_GITEA_OWNER", "gpakoh")
    monkeypatch.delenv("MCP_RUNTIME_PROJECTS_PATH", raising=False)
    monkeypatch.delenv("MCP_SUPERVISOR_JOURNAL_ROOT", raising=False)
    monkeypatch.setenv("BUILD_SHA", A)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    path = bundle(B, 1)
    task(task_tasks_dir(PROJECT), "cli-task-001", {"base_ref": B})
    if scenario == "staging":
        (roots / "workspace" / ".mcp-candidate-clones" / ".registered-source-1234abcd").mkdir()
    project = {
        "unknown_project": "unregistered-fixture",
        "coordination_only": "coord-fixture",
    }.get(scenario, PROJECT)
    before = path.stat()
    with source_directory_admission(PROJECT) if scenario == "contended" else nullcontext():
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "examples.mcp_server.agent_source_retention",
             "--project", project, "--expected-build-sha", C if scenario == "wrong_build" else A],
            capture_output=True, text=True, timeout=15,
            cwd=Path(__file__).resolve().parents[1],
        )
    result = json.loads(completed.stdout)
    assert result["deletion_authorized"] is False
    assert result["observation_atomic"] is False
    assert str(roots) not in completed.stdout
    assert B not in completed.stdout
    assert "cli-task-001" not in completed.stdout
    assert path.read_bytes() == b"fixture"
    after = path.stat()
    assert (before.st_ino, before.st_size, before.st_mtime_ns) == (
        after.st_ino, after.st_size, after.st_mtime_ns,
    )
    if scenario in {"wrong_build", "unknown_project", "coordination_only"}:
        assert completed.returncode == 2
        assert result["scan_started"] is False
        assert result["incomplete_reason"] == (
            "build_mismatch" if scenario == "wrong_build" else "project_unavailable"
        )
        return
    assert result["scan_started"] is True
    assert result["build_sha"] == A
    assert result["project"] == PROJECT
    assert result["scan_complete"] is (scenario == "complete")
    assert completed.returncode == (0 if scenario == "complete" else 2)
    if scenario == "contended":
        assert result["incomplete_reason"] == "source_lifecycle_contended"
        assert not result["bundle_inventory_complete"]
        return
    assert result["bundle_inventory_complete"]
    assert result["total_bundles"] == 1
    assert result["allocated_bytes"] == before.st_blocks * 512
    assert result["protected_ref_count"] == 1
    assert result["review_candidate_count"] == 0
    assert result["candidate_scan_complete"] is True
    assert result["candidate_blockers"] == (
        {"registered_source_staging_entry": 1} if scenario == "staging" else {}
    )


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
    assert result.bundle_inventory_complete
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
    assert not limited.bundle_inventory_complete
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


def test_trusted_delivery_contract_pins_missing_worker_task(roots):
    from examples.mcp_server.task_candidate import record_task_delivery_contract

    bundle(A)
    bundle(B)
    record_task_delivery_contract(
        project=PROJECT, task_id="delivery-task-001", base_ref=A,
        allowed_files=["src/**"], forbidden_files=[], required_checks=[],
    )
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert result.protected_refs == (A,)
    assert [row.ref for row in result.review_candidates] == [B]


def test_delivery_pin_store_unavailable_fails_closed(roots, monkeypatch):
    bundle(A)
    monkeypatch.delenv("MCP_TASK_CANDIDATE_ROOT")
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates


def test_delivery_contract_identity_mismatch_fails_closed(roots):
    from examples.mcp_server.task_candidate import record_task_delivery_contract

    bundle(A)
    record_task_delivery_contract(
        project=PROJECT, task_id="delivery-task-002", base_ref=A,
        allowed_files=[], forbidden_files=[], required_checks=[],
    )
    path = next((roots / "delivery").rglob("delivery-contract.json"))
    payload = json.loads(path.read_text())
    payload["project"] = "different-project"
    path.write_text(json.dumps(payload))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates


def test_archive_transfer_excludes_inventory_and_retains_pin(roots):
    import subprocess

    from examples.mcp_server.agent_tasks import archive_agent_task

    bundle(A)
    source = task(task_tasks_dir(PROJECT), "archive-pin-001", {"base_ref": A})

    def run_script(project, script):
        assert project == PROJECT
        observed = inventory_source_retention(PROJECT, now=NOW)
        assert not observed.scan_complete
        assert observed.incomplete_reason == "source_lifecycle_contended"
        completed = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=5)
        return {"exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}

    result = archive_agent_task(run_script, project=PROJECT, task_id=source.name)
    assert result["exit_code"] == 0
    assert not source.exists()
    assert inventory_source_retention(PROJECT, now=NOW).protected_refs == (A,)


def test_delivery_write_refuses_exclusive_inventory_lock(roots):
    from examples.mcp_server.agent_source_lifecycle import source_directory_admission
    from examples.mcp_server.task_candidate import CandidateError, record_task_delivery_contract

    bundle(A)
    with source_directory_admission(PROJECT, exclusive=True):
        with pytest.raises(CandidateError, match="source_lifecycle_contended"):
            record_task_delivery_contract(
                project=PROJECT, task_id="delivery-task-003", base_ref=A,
                allowed_files=[], forbidden_files=[], required_checks=[],
            )
    assert not list((roots / "delivery").rglob("delivery-contract.json"))


def candidate_record(roots, *, source=PROJECT, base=A, origin=None):
    from examples.mcp_server.candidate_clone import _project_id

    branch = "fix/retention-fixture"
    name = _project_id(source, branch, base)
    relative = f".mcp-candidate-clones/{name}"
    git = roots / "workspace" / relative / ".git"
    git.mkdir(parents=True)
    record = git / "mcp-candidate-clone.json"
    payload = {
        "version": 1, "project_id": name, "source_project": source,
        "branch": branch, "base_sha": base, "head": base, "root": relative,
        "clone_origin": origin or str(roots / "temporary" / "source.bundle"),
    }
    record.write_text(json.dumps(payload))
    return record


def test_candidate_base_and_origin_protect_separate_refs(roots):
    bundle(A)
    bundle(B)
    bundle(C)
    candidate_record(roots, origin=str(managed_source_bundle_path(PROJECT, B)))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert result.protected_refs == (A, B)
    assert [row.ref for row in result.review_candidates] == [C]


def test_foreign_candidate_origin_is_conservatively_pinned(roots):
    bundle(A)
    bundle(B)
    candidate_record(roots, source="other-project", base=C,
                     origin=str(managed_source_bundle_path(PROJECT, A)))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert result.scan_complete
    assert result.protected_refs == (A,)
    assert [row.ref for row in result.review_candidates] == [B]


@pytest.mark.parametrize("stage", ["task", "delivery", "candidate"])
def test_duplicate_metadata_keys_do_not_authorize_review(roots, stage):
    from examples.mcp_server.task_candidate import record_task_delivery_contract

    bundle(A)
    bundle(B)
    if stage == "task":
        path = task(task_tasks_dir(PROJECT), "duplicate-pin-001", {"base_ref": A}) / "task.json"
        key = "base_ref"
    elif stage == "delivery":
        record_task_delivery_contract(
            project=PROJECT, task_id="duplicate-pin-001", base_ref=A,
            allowed_files=[], forbidden_files=[], required_checks=[],
        )
        path = next((roots / "delivery").rglob("delivery-contract.json"))
        key = "base_ref"
    else:
        path = candidate_record(roots, base=A)
        key = "base_sha"
    raw = path.read_text()
    path.write_text('{' + json.dumps(key) + ':' + json.dumps(B) + ',' + raw[1:])
    before = path.read_bytes()
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert result.bundle_inventory_complete
    assert result.review_candidates == ()
    assert not result.deletion_authorized
    assert path.read_bytes() == before


def test_unstable_metadata_read_consumes_shared_budget(tmp_path, monkeypatch):
    from examples.mcp_server import agent_source_retention as retention

    first = tmp_path / "first.json"
    first.write_text("{}")
    (tmp_path / "second.json").write_text("{}")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    original = os.fstat
    inode = first.stat().st_ino
    reads = 0

    def changed_after_read(file_fd):
        nonlocal reads
        st = original(file_fd)
        if st.st_ino == inode and st.st_dev == first.stat().st_dev:
            reads += 1
            if reads == 2:
                os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                return original(file_fd)
        return st

    monkeypatch.setattr(retention.os, "fstat", changed_after_read)
    budget = retention._Budget(10, metadata_left=2)
    try:
        with pytest.raises(retention._Incomplete, match="unstable_task_metadata"):
            retention._read_metadata(fd, first.name, budget)
        assert budget.metadata_left == 0
        with pytest.raises(retention._Incomplete, match="metadata_budget_exhausted"):
            retention._read_metadata(fd, "second.json", budget)
    finally:
        os.close(fd)


def test_replaced_metadata_name_is_not_stable_evidence(tmp_path, monkeypatch):
    from examples.mcp_server import agent_source_retention as retention

    path = tmp_path / "record.json"
    path.write_text("{}")
    replacement = tmp_path / "replacement.json"
    replacement.write_text('{"foreign":true}')
    original = os.fstat
    inode = path.stat().st_ino
    reads = 0

    def replaced_after_observation(file_fd):
        nonlocal reads
        st = original(file_fd)
        if st.st_ino == inode:
            reads += 1
            if reads == 2:
                replacement.replace(path)
        return st

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    monkeypatch.setattr(retention.os, "fstat", replaced_after_observation)
    budget = retention._Budget(10, metadata_left=100)
    try:
        with pytest.raises(retention._Incomplete, match="unstable_task_metadata"):
            retention._read_metadata(fd, path.name, budget)
        assert budget.metadata_left == 98
    finally:
        os.close(fd)
    assert path.read_text() == '{"foreign":true}'


def test_candidate_staging_blockers_do_not_hide_independent_pins(roots):
    from examples.mcp_server.candidate_clone import _project_id

    bundle(A)
    bundle(B)
    bundle(C)
    store = roots / "workspace" / ".mcp-candidate-clones"
    name = _project_id(PROJECT, "fix/other-staging", C)
    (store / f".{name}.tmp-1234abcd").mkdir()
    (store / ".registered-source-1234abcd").mkdir()
    (store / ".registered-source-abcd1234").mkdir()
    (store / ".candidate-remote-1234abcd").mkdir()
    (store / ".unknown").mkdir()
    broken = candidate_record(roots, source="other-project", base=C)
    broken.unlink()
    candidate_record(roots, origin=str(managed_source_bundle_path(PROJECT, B)))

    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert result.bundle_inventory_complete
    assert result.candidate_scan_complete
    assert result.candidate_records_validated == 1
    assert dict(result.candidate_blockers) == {
        "candidate_staging_entry": 1,
        "registered_source_staging_entry": 2,
        "remote_source_staging_entry": 1,
        "unknown_candidate_entry": 1,
        "unverifiable_candidate_metadata": 1,
    }
    assert result.protected_refs == (A, B)
    assert result.review_candidates == ()
    assert not result.deletion_authorized
    assert all(path.exists() for path in store.iterdir())


def test_candidate_staging_symlink_is_not_a_validated_record(roots):
    bundle(A)
    store = roots / "workspace" / ".mcp-candidate-clones"
    outside = roots / "outside"
    outside.mkdir()
    (store / ".registered-source-1234abcd").symlink_to(outside, target_is_directory=True)
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete and result.candidate_scan_complete
    assert dict(result.candidate_blockers) == {"unsafe_candidate_entry": 1}
    assert result.candidate_records_validated == 0
    assert result.review_candidates == ()
    assert not result.deletion_authorized
    assert outside.is_dir()


def test_candidate_diagnostic_budget_never_qualifies_partial_scan(roots):
    bundle(A)
    store = roots / "workspace" / ".mcp-candidate-clones"
    for suffix in ("1234abcd", "abcd1234"):
        (store / f".registered-source-{suffix}").mkdir()
    result = inventory_source_retention(PROJECT, now=NOW, max_entries=2)
    assert result.bundle_inventory_complete
    assert not result.candidate_scan_complete
    assert not result.scan_complete
    assert result.incomplete_reason == "entry_budget_exhausted"
    assert dict(result.candidate_blockers) == {"registered_source_staging_entry": 1}
    assert result.review_candidates == ()
    assert not result.deletion_authorized


@pytest.mark.parametrize("damage", ["missing", "legacy", "identity", "symlink", "in_progress"])
def test_uncertain_candidate_provenance_suppresses_review(roots, damage):
    bundle(A)
    path = candidate_record(roots)
    if damage == "missing":
        path.unlink()
    elif damage == "symlink":
        path.unlink()
        path.symlink_to(bundle(B))
    elif damage == "in_progress":
        (roots / "workspace" / ".mcp-candidate-clones" / ".candidate-tmp").mkdir()
    else:
        data = json.loads(path.read_text())
        if damage == "legacy":
            data.pop("clone_origin")
        else:
            data["project_id"] = "different-candidate"
        path.write_text(json.dumps(data))
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates
    assert not result.deletion_authorized


@pytest.mark.parametrize("blocker", ["staging", "invalid_task", "budget"])
def test_physical_bundle_totals_survive_incomplete_pin_scan(roots, blocker):
    first = bundle(A)
    second = bundle(B, NOW)
    expected_bytes = sum(path.stat().st_blocks * 512 for path in (first, second))
    if blocker == "staging":
        (roots / "workspace" / ".mcp-candidate-clones" / ".candidate-tmp").mkdir()
    elif blocker == "invalid_task":
        (Path(task_tasks_dir(PROJECT)) / "broken-task-001").mkdir()
    else:
        task(task_tasks_dir(PROJECT), "active-task-001", {"base_ref": A})
    result = inventory_source_retention(PROJECT, now=NOW, max_entries=2 if blocker == "budget" else 100)
    assert not result.scan_complete
    assert result.bundle_inventory_complete
    assert result.total_bundles == 2
    assert result.allocated_bytes == expected_bytes
    assert not result.review_candidates
    assert not result.deletion_authorized
    assert first.exists() and second.exists()


def test_task_write_obeys_existing_source_maintenance_lock(roots):
    from unittest.mock import Mock

    from examples.mcp_server.agent_source_lifecycle import source_directory_admission
    from examples.mcp_server.agent_tasks import write_agent_task

    bundle(A)
    writer = Mock(return_value={"exit_code": 0, "stdout": "", "stderr": ""})
    kwargs = dict(project=PROJECT, task_id="write-pin-001", agent="opencode", task="fixture")
    with source_directory_admission(PROJECT, exclusive=True):
        result = write_agent_task(writer, **kwargs)
        assert result["exit_code"] != 0
        assert result["code"] == "WORKSPACE_CONTENDED"
        writer.assert_not_called()

    def check_admission(project, script):
        assert project == PROJECT
        observed = inventory_source_retention(PROJECT, now=NOW)
        assert not observed.scan_complete
        assert observed.incomplete_reason == "source_lifecycle_contended"
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    assert write_agent_task(check_admission, **kwargs)["exit_code"] == 0


def test_attempt_preclaim_obeys_source_maintenance_lock(roots):
    from examples.mcp_server.agent_source_lifecycle import source_directory_admission
    from examples.mcp_server.agent_sources import ManagedSourceBundleError
    from examples.mcp_server.task_candidate import (
        bind_task_attempt_job,
        resolve_task_attempt_identity,
    )

    bundle(A)
    kwargs = dict(project=PROJECT, task_id="attempt-pin-001", fingerprint="fixture")
    with source_directory_admission(PROJECT, exclusive=True):
        with pytest.raises(ManagedSourceBundleError, match="source_lifecycle_contended"):
            resolve_task_attempt_identity(**kwargs)
        assert not list((roots / "delivery").rglob("attempt-binding.json"))

    attempt, job = resolve_task_attempt_identity(**kwargs)
    assert job is None
    # Binding an already accepted job must remain possible: losing its
    # durable receipt during maintenance would hide an actual execution.
    with source_directory_admission(PROJECT, exclusive=True):
        bound = bind_task_attempt_job(**kwargs, attempt_id=attempt, job_id="accepted-job")
        assert bound["job_id"] == "accepted-job"
    assert resolve_task_attempt_identity(**kwargs) == (attempt, "accepted-job")


@pytest.mark.parametrize("folder", [task_tasks_dir, task_archive_dir])
@pytest.mark.parametrize("identity", ["foreign-task-001", None])
def test_task_pin_identity_must_match_directory(roots, folder, identity):
    bundle(A)
    bundle(B)
    path = task(folder(PROJECT), "identity-pin-001", {"task_id": identity, "base_ref": A})
    before = (path / "task.json").read_bytes()
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert result.incomplete_reason == "invalid_task_identity"
    assert not result.review_candidates
    assert not result.deletion_authorized
    assert (path / "task.json").read_bytes() == before


def test_preclaim_without_delivery_contract_suppresses_bundle_review(roots):
    from examples.mcp_server.task_candidate import resolve_task_attempt_identity

    bundle(A)
    resolve_task_attempt_identity(
        project=PROJECT, task_id="preclaim-only-001", fingerprint="fixture",
    )
    result = inventory_source_retention(PROJECT, now=NOW)
    assert not result.scan_complete
    assert not result.review_candidates
    assert not result.deletion_authorized
