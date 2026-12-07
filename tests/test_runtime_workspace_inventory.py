from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from examples.mcp_server.agent_paths import project_state_key
from examples.mcp_server.runtime_workspace_inventory import inventory_runtime_workspaces

PROJECT = "agent-ssh-gateway"
TASK = "runtime-restore-20261207"
BASE = "a" * 40


@pytest.fixture
def roots(tmp_path, monkeypatch):
    state = tmp_path / "state"
    work = tmp_path / "workspaces"
    delivery = tmp_path / "delivery"
    verifier = tmp_path / "verifier"
    for key, path in (
        ("MCP_AGENT_STATE_ROOT", state),
        ("MCP_AGENT_WORKSPACE_ROOT", work),
        ("MCP_TASK_CANDIDATE_ROOT", delivery),
        ("MCP_VERIFIER_ROOT", verifier),
    ):
        path.mkdir()
        monkeypatch.setenv(key, str(path))
    key = project_state_key(PROJECT)
    workspace = work / key / TASK
    (workspace / ".git").mkdir(parents=True)
    (workspace / ".git" / "HEAD").write_text(BASE + "\n")
    for folder in ("tasks", "archive"):
        (state / key / folder).mkdir(parents=True)
    return state / key, workspace, delivery, verifier


def write_task(state: Path, folder="archive", **updates):
    path = state / folder / TASK
    path.mkdir()
    data = {"task_id": TASK, "base_ref": BASE, **updates}
    (path / "task.json").write_text(json.dumps(data))
    return path


def trusted_task(delivery: Path, **binding_updates):
    project_key = hashlib.sha256(PROJECT.encode()).hexdigest()[:24]
    task_key = hashlib.sha256(TASK.encode()).hexdigest()[:24]
    path = delivery / ("project-" + project_key) / ("task-" + task_key)
    path.mkdir(parents=True)
    identity = {"version": 1, "project": PROJECT, "task_id": TASK}
    (path / "delivery-contract.json").write_text(json.dumps({**identity, "base_ref": BASE}))
    binding = {**identity, "attempt_id": "b" * 32, "fingerprint": "fingerprint", "job_id": "job-id", **binding_updates}
    (path / "attempt-binding.json").write_text(json.dumps(binding))
    return path


def test_missing_state_is_preserved_and_git_head_observed(roots):
    _, workspace, _, _ = roots
    result = inventory_runtime_workspaces(PROJECT)
    assert result.scan_complete
    assert len(result.workspaces) == 1
    row = result.workspaces[0]
    assert row.head == BASE
    assert row.inode == workspace.stat().st_ino
    assert row.reason == "missing_task_state"
    assert not row.deletion_authorized
    assert not result.deletion_authorized


def test_current_and_archive_are_distinct(roots):
    state, _, _, _ = roots
    write_task(state, "tasks")
    assert inventory_runtime_workspaces(PROJECT).workspaces[0].reason == "current_task_state"
    write_task(state)
    assert inventory_runtime_workspaces(PROJECT).workspaces[0].reason == "ambiguous_task_state"


def test_archived_without_receipt_is_not_delivery(roots):
    state, _, delivery, _ = roots
    write_task(state)
    trusted_task(delivery)
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.state_location == "archive"
    assert row.base_ref == row.source_ref == BASE
    assert row.attempt_id == "b" * 32
    assert row.delivery_head is None
    assert row.reason == "missing_delivery_receipt"
    assert not row.deletion_authorized


def test_unbound_attempt_is_protected(roots):
    state, _, delivery, _ = roots
    write_task(state)
    trusted_task(delivery, job_id=None)
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.reason == "unbound_attempt"
    assert not row.deletion_authorized


def test_untrusted_receipt_cannot_claim_delivery(roots):
    state, _, delivery, _ = roots
    write_task(state)
    task = trusted_task(delivery)
    attempt = hashlib.sha256(("b" * 32).encode()).hexdigest()[:24]
    record = task / ("attempt-" + attempt)
    record.mkdir()
    (record / "candidate-receipt.json").write_text(json.dumps({
        "version": 1, "project": PROJECT, "task_id": TASK, "attempt_id": "b" * 32,
        "candidate_head_sha": "c" * 40, "checks_verified": True,
    }))
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.reason == "unverified_delivery_receipt"
    assert row.delivery_head is None


def test_drift_and_symbolic_head_are_protected(roots):
    state, workspace, _, _ = roots
    write_task(state)
    head = workspace / ".git" / "HEAD"
    head.write_text("c" * 40 + "\n")
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.reason == "workspace_head_differs_from_source"
    head.write_text("ref: refs/heads/feature/recovery\n")
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.reason == "symbolic_head_requires_review"
    assert row.branch == "feature/recovery"
    assert row.head is None


def test_symlink_head_and_workspace_are_not_followed(roots, tmp_path):
    _, workspace, _, _ = roots
    outside = tmp_path / "outside"
    outside.write_text("e" * 40)
    head = workspace / ".git" / "HEAD"
    head.unlink()
    head.symlink_to(outside)
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.head is None
    assert not row.deletion_authorized
    (workspace.parent / "another-task-20261207").symlink_to(workspace, target_is_directory=True)
    rows = inventory_runtime_workspaces(PROJECT).workspaces
    assert len(rows) == 2
    assert all(r.head is None for r in rows)


def test_incomplete_metadata_is_not_missing(roots):
    state, _, _, _ = roots
    (state / "archive" / TASK).mkdir()
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.reason != "missing_task_state"
    assert not row.deletion_authorized


def test_entry_limit_fails_closed(roots):
    _, workspace, _, _ = roots
    (workspace.parent / "another-task-20261207").mkdir()
    result = inventory_runtime_workspaces(PROJECT, max_entries=1)
    assert not result.scan_complete
    assert result.incomplete_reason == "entry_budget_exhausted"
    assert result.workspaces == ()


def test_aggregate_metadata_budget_is_incomplete(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    monkeypatch.setattr(inventory, "_MAX_METADATA", 40)
    result = inventory.inventory_runtime_workspaces(PROJECT)
    assert not result.scan_complete
    assert result.incomplete_reason == "metadata_budget_exhausted"
    assert result.workspaces == ()
    assert not result.deletion_authorized


def test_oversized_metadata_file_is_preserved(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    monkeypatch.setattr(inventory, "_MAX_FILE", 40)
    result = inventory.inventory_runtime_workspaces(PROJECT)
    assert result.scan_complete
    assert result.workspaces[0].reason == "metadata_file_limit_exceeded"
    assert not result.workspaces[0].deletion_authorized


def test_verifier_lock_observation_never_creates_or_unlinks_marker(roots):
    import fcntl

    from examples.mcp_server.verifier_storage import verifier_project_root

    _, workspace, _, _ = roots
    verifier = Path(verifier_project_root(str(workspace)))
    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.verifier_lock == "absent"
    assert not verifier.exists()

    verifier.mkdir()
    lock = verifier / ".sync.lock"
    assert inventory_runtime_workspaces(PROJECT).workspaces[0].verifier_lock == "missing_lock"
    assert not lock.exists()
    lock.touch()
    identity = lock.stat().st_ino

    with lock.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = inventory_runtime_workspaces(PROJECT).workspaces[0]
        assert row.verifier_lock == "busy"
        assert not row.deletion_authorized

    row = inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.verifier_lock == "idle_observed"
    assert not row.deletion_authorized
    assert lock.stat().st_ino == identity


def test_metadata_budget_is_shared_across_workspaces(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    other = workspace.parent / "another-task-20261207"
    (other / ".git").mkdir(parents=True)
    (other / ".git" / "HEAD").write_text(BASE + "\n")
    monkeypatch.setattr(inventory, "_MAX_METADATA", 81)
    result = inventory.inventory_runtime_workspaces(PROJECT)
    assert not result.scan_complete
    assert result.incomplete_reason == "metadata_budget_exhausted"
    assert not result.deletion_authorized


def test_absent_trusted_root_never_creates_it(roots):
    _, _, delivery, _ = roots
    delivery.rmdir()
    result = inventory_runtime_workspaces(PROJECT)
    assert not result.scan_complete
    assert not delivery.exists()


def test_exact_observation_matches_inventory_and_binds_identity(roots):
    from dataclasses import replace

    from examples.mcp_server.runtime_workspace_inventory import (
        observation_sha256,
        observe_runtime_workspace,
    )

    state, _, delivery, _ = roots
    write_task(state)
    trusted_task(delivery)
    row = observe_runtime_workspace(PROJECT, TASK)
    assert row == inventory_runtime_workspaces(PROJECT).workspaces[0]
    assert row.job_id == "job-id"
    assert row.delivery_receipt_sha256 is None
    assert not row.deletion_authorized
    digest = observation_sha256(row)
    assert digest == observation_sha256(replace(row, verifier_lock="busy"))
    assert digest != observation_sha256(replace(row, job_id="other-job"))
    assert digest != observation_sha256(replace(row, inode=0))
    assert digest != observation_sha256(replace(row, delivery_receipt_sha256="f" * 64))


def test_exact_observation_missing_workspace_is_not_authority(roots):
    from examples.mcp_server.runtime_workspace_inventory import observe_runtime_workspace

    row = observe_runtime_workspace(PROJECT, "missing-task-20261207")
    assert row.head is None
    assert not row.deletion_authorized


def test_exact_observation_fails_closed_on_budget_and_path_mismatch(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    monkeypatch.setattr(inventory, "_MAX_METADATA", 40)
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.reason == "metadata_budget_exhausted"
    assert not row.deletion_authorized

    monkeypatch.setattr(inventory, "managed_workspace_path", lambda *_: str(workspace.parent / "wrong-task"))
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.reason == "workspace_identity_mismatch"
    assert not row.deletion_authorized


def test_symbolic_head_loose_and_packed_refs_are_observations_only(roots):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, workspace, _, _ = roots
    write_task(state)
    git = workspace / ".git"
    (git / "HEAD").write_text("ref: refs/heads/feature/recovery\n")
    (git / "packed-refs").write_text("# pack-refs with: peeled\n" + BASE + " refs/heads/feature/recovery\n")
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == BASE
    assert row.branch == "feature/recovery"
    assert row.reason == "symbolic_head_requires_review"
    assert not row.deletion_authorized

    loose = git / "refs/heads/feature/recovery"
    loose.parent.mkdir(parents=True)
    loose.write_text("c" * 40 + "\n")
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == "c" * 40
    assert not row.deletion_authorized


def test_symbolic_ref_symlink_does_not_fall_back_to_packed(roots, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    git = workspace / ".git"
    (git / "HEAD").write_text("ref: refs/heads/recovery\n")
    (git / "packed-refs").write_text(BASE + " refs/heads/recovery\n")
    loose = git / "refs/heads/recovery"
    loose.parent.mkdir(parents=True)
    outside = tmp_path / "outside-ref"
    outside.write_text("c" * 40)
    loose.symlink_to(outside)
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head is None
    assert not row.deletion_authorized


@pytest.mark.parametrize("branch", ["feature/../recovery", "feature/.hidden", "feature/recovery.lock", "x/" * 65 + "y"])
def test_symbolic_ref_invalid_branch_is_not_resolved(roots, branch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    (workspace / ".git/HEAD").write_text("ref: refs/heads/" + branch + "\n")
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head is None
    assert row.reason == "unknown_git_head"
    assert not row.deletion_authorized


def test_duplicate_packed_ref_is_not_authority(roots):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    git = workspace / ".git"
    (git / "HEAD").write_text("ref: refs/heads/recovery\n")
    (git / "packed-refs").write_text((BASE + " refs/heads/recovery\n") * 2)
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head is None
    assert row.reason == "invalid_packed_ref"
    assert not row.deletion_authorized


def _blob(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def test_runtime_tree_exact_bytes_and_ignored_entries(roots):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    (workspace / "src").mkdir()
    tracked = workspace / "src/main.py"
    tracked.write_bytes(b"print(1)\n")
    (workspace / "link").symlink_to("src/main.py")
    manifest = {
        "src": ("040000", "tree", BASE),
        "src/main.py": ("100644", "blob", _blob(b"print(1)\n")),
        "link": ("120000", "blob", _blob(b"src/main.py")),
    }

    def compare():
        return inventory.compare_runtime_workspace_tree(
            PROJECT, TASK, expected_head=BASE, reference_manifest=manifest,
        )

    row = compare()
    assert row.matches_reference
    assert row.entries_observed == 3
    assert not row.deletion_authorized

    ignored = workspace / ".env"
    ignored.write_text("unpublished")
    assert compare().reason == "extra_workspace_entry"
    ignored.unlink()
    tracked.write_bytes(b"print(2)\n")
    assert compare().reason == "workspace_content_mismatch"
    tracked.write_bytes(b"print(1)\n")
    tracked.chmod(0o755)
    assert compare().reason == "workspace_mode_mismatch"
    tracked.unlink()
    assert compare().reason == "missing_workspace_entry"


def test_runtime_tree_rejects_hardlinks_and_unsafe_types(roots, tmp_path):
    import os

    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    external = tmp_path / "external"
    external.write_bytes(b"data")
    os.link(external, workspace / "file")
    manifest = {"file": ("100644", "blob", _blob(b"data"))}
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=BASE, reference_manifest=manifest,
    )
    assert row.reason == "workspace_entry_type_mismatch"
    assert not row.matches_reference
    (workspace / "file").unlink()
    os.mkfifo(workspace / "file")
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=BASE, reference_manifest=manifest,
    )
    assert row.reason == "unsupported_workspace_entry"


def test_runtime_tree_budget_and_head_fences(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _ = roots
    (workspace / "file").write_bytes(b"data")
    manifest = {"file": ("100644", "blob", _blob(b"data"))}
    monkeypatch.setattr(inventory, "_MAX_TREE_BYTES", 3)
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=BASE, reference_manifest=manifest,
    )
    assert row.reason == "tree_byte_budget_exhausted"
    assert not row.deletion_authorized
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head="b" * 40, reference_manifest=manifest,
    )
    assert row.reason == "workspace_head_mismatch"
    monkeypatch.setattr(inventory, "_MAX_TREE_ENTRIES", 0)
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=BASE, reference_manifest=manifest,
    )
    assert row.reason == "tree_entry_budget_exhausted"


def test_runtime_tree_uses_existing_trusted_git_manifest(roots, tmp_path):
    import subprocess

    from examples.mcp_server import runtime_workspace_inventory as inventory
    from examples.mcp_server.candidate_orphan_finalize import _tree_manifest

    _, workspace, _, _ = roots
    reference = tmp_path / "trusted-reference"
    reference.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(reference), *args], text=True).strip()

    git("init", "--object-format=sha1")
    (reference / ".gitignore").write_text("*.local\n")
    (reference / "file").write_bytes(b"actual git blob\n")
    git("add", ".gitignore", "file")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "reference")
    head = git("rev-parse", "HEAD")
    (workspace / ".git/HEAD").write_text(head + "\n")
    for name in (".gitignore", "file"):
        (workspace / name).write_bytes((reference / name).read_bytes())
    manifest = _tree_manifest(reference, head)
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=head, reference_manifest=manifest,
    )
    assert row.matches_reference
    assert not row.deletion_authorized
    (workspace / "secret.local").write_text("ignored unique bytes")
    row = inventory.compare_runtime_workspace_tree(
        PROJECT, TASK, expected_head=head, reference_manifest=manifest,
    )
    assert row.reason == "extra_workspace_entry"
    assert not row.deletion_authorized
