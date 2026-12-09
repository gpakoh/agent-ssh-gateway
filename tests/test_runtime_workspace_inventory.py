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


@pytest.fixture
def reference_history(roots, tmp_path, monkeypatch):
    import subprocess

    from examples.mcp_server import candidate_clone

    state, workspace, _, _ = roots
    reference = tmp_path / "ancestry-reference"
    reference.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(reference), *args], text=True).strip()

    git("init", "--object-format=sha1")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (reference / "file").write_bytes(b"first\n")
    git("add", "file")
    git("commit", "-m", "first")
    first = git("rev-parse", "HEAD")
    (workspace / "file").write_bytes(b"first\n")
    (workspace / ".git/HEAD").write_text(first + "\n")
    write_task(state, base_ref=first)
    (reference / "file").write_bytes(b"second\n")
    git("commit", "-am", "second")
    second = git("rev-parse", "HEAD")
    git("checkout", "--detach", first)
    (reference / "file").write_bytes(b"divergent\n")
    git("commit", "-am", "divergent")
    divergent = git("rev-parse", "HEAD")
    monkeypatch.setattr(candidate_clone, "_source_root", lambda *a, **kw: reference)
    monkeypatch.setattr(candidate_clone, "_workspace_root", lambda *a: tmp_path)
    monkeypatch.setattr(
        candidate_clone, "_probe_remote_default_head",
        lambda _: candidate_clone.RemoteDefaultHeadProbe(
            candidate_clone.RemoteRefStatus.FOUND, "master", second,
        ),
    )
    return reference, workspace, first, second, divergent


def test_reconcile_runtime_workspace_uses_existing_reference(reference_history, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, second, _ = reference_history
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.remote_head == second
    assert result.workspace_head_reachable is True
    assert result.delivery_head_reachable is None
    assert result.tree is not None and result.tree.matches_reference
    assert not result.deletion_authorized
    (workspace / "ignored.local").write_text("unique bytes")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "extra_workspace_entry"
    assert result.workspace_head_reachable is True
    assert not result.deletion_authorized


def test_reconcile_distinguishes_divergent_from_missing_commit(reference_history, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _, _, divergent = reference_history
    (workspace / ".git/HEAD").write_text(divergent + "\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.workspace_head_reachable is False
    assert result.reason == "workspace_head_not_in_remote_default"
    (workspace / ".git/HEAD").write_text("f" * 40 + "\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.workspace_head_reachable is None
    assert result.reason == "reference_commit_unavailable"
    assert not result.deletion_authorized


def test_reconcile_discards_remote_drift(reference_history, tmp_path, monkeypatch):
    from examples.mcp_server import candidate_clone
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, _, first, second, _ = reference_history
    probes = iter([
        candidate_clone.RemoteDefaultHeadProbe(candidate_clone.RemoteRefStatus.FOUND, "master", second),
        candidate_clone.RemoteDefaultHeadProbe(candidate_clone.RemoteRefStatus.FOUND, "master", first),
    ])
    monkeypatch.setattr(candidate_clone, "_probe_remote_default_head", lambda _: next(probes))
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "trusted_remote_changed"
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized


def test_reconcile_rejects_untrusted_root_and_output_budget(reference_history, tmp_path, monkeypatch):
    from examples.mcp_server import candidate_clone
    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _, _, _ = reference_history
    monkeypatch.setattr(candidate_clone, "_source_root", lambda *a, **kw: workspace)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "untrusted_reference_root"
    monkeypatch.setattr(candidate_clone, "_source_root", lambda *a, **kw: reference)
    monkeypatch.setattr(inventory, "_REFERENCE_OUTPUT_LIMIT", 4)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "reference_output_budget_exhausted"
    assert result.workspace_head_reachable is None
    assert not result.deletion_authorized


def test_reconcile_missing_remote_object_is_not_negative_proof(reference_history, tmp_path, monkeypatch):
    from examples.mcp_server import candidate_clone
    from examples.mcp_server import runtime_workspace_inventory as inventory

    monkeypatch.setattr(
        candidate_clone, "_probe_remote_default_head",
        lambda _: candidate_clone.RemoteDefaultHeadProbe(
            candidate_clone.RemoteRefStatus.FOUND, "master", "f" * 40,
        ),
    )
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "reference_commit_unavailable"
    assert result.workspace_head_reachable is None
    assert not result.deletion_authorized


def test_reconcile_checks_delivery_ancestry_separately(reference_history, tmp_path, monkeypatch):
    from dataclasses import replace

    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, _, _, _, divergent = reference_history
    observe = inventory.observe_runtime_workspace
    monkeypatch.setattr(
        inventory, "observe_runtime_workspace",
        lambda *args: replace(observe(*args), delivery_head=divergent),
    )
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.workspace_head_reachable is True
    assert result.delivery_head_reachable is False
    assert result.reason == "delivery_head_not_in_remote_default"
    assert not result.deletion_authorized


@pytest.fixture
def index_reference(reference_history):
    import subprocess

    reference, workspace, first, _, _ = reference_history
    subprocess.check_call(["git", "-C", str(reference), "checkout", "--detach", first])
    subprocess.check_call(["git", "-C", str(reference), "update-index", "--index-version=2"])
    (workspace / ".git/index").write_bytes((reference / ".git/index").read_bytes())
    # Copy only reachable loose objects into the isolated test fixture.
    ids = subprocess.check_output(
        ["git", "-C", str(reference), "rev-list", "--objects", "--no-object-names", first], text=True,
    ).splitlines()
    for oid in ids:
        rel = Path("objects") / oid[:2] / oid[2:]
        dest = workspace / ".git" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((reference / ".git" / rel).read_bytes())
    return reference, workspace, first


def test_reconcile_checks_actual_git_index(index_reference, tmp_path):
    import subprocess

    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _ = index_reference
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.index is not None and result.index.matches_reference
    assert result.index.entries_observed == 1
    assert result.tree is not None and result.tree.matches_reference
    assert not result.deletion_authorized

    # Stage unique bytes without touching the runtime workspace's file.
    (reference / "file").write_bytes(b"staged but not published\n")
    subprocess.check_call(["git", "-C", str(reference), "add", "file"])
    (workspace / ".git/index").write_bytes((reference / ".git/index").read_bytes())
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.tree is not None and result.tree.matches_reference
    assert result.index is not None and not result.index.matches_reference
    assert result.reason == "workspace_index_differs_from_reference"
    assert not result.deletion_authorized


def test_index_rejects_bad_checksum_and_lock(index_reference, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _ = index_reference
    path = workspace / ".git/index"
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "invalid_workspace_index"
    path.write_bytes(raw)
    (workspace / ".git/index.lock").touch()
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "workspace_index_locked"
    assert not result.deletion_authorized


def test_index_preserves_unsupported_extensions_and_flags(index_reference, tmp_path):
    import struct

    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _ = index_reference
    path = workspace / ".git/index"
    original = path.read_bytes()[:-20]
    with_extension = original + b"link" + struct.pack(">I", 0)
    path.write_bytes(with_extension + hashlib.sha1(with_extension).digest())
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "unsupported_index_extension"
    data = bytearray(original)
    flags = struct.unpack_from(">H", data, 12 + 60)[0]
    struct.pack_into(">H", data, 12 + 60, flags | 0x1000)
    path.write_bytes(data + hashlib.sha1(data).digest())
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "unmerged_workspace_index"
    assert not result.deletion_authorized


def test_index_rejects_symlink(index_reference, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _ = index_reference
    path = workspace / ".git/index"
    path.unlink()
    path.symlink_to(reference / ".git/index")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "workspace_index_unavailable"
    assert not result.deletion_authorized


def _runtime_ref(workspace, name, value):
    path = workspace / ".git" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)
    return path


def test_reconcile_refs_and_reflogs_reachable(index_reference, reference_history, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, first = index_reference
    _, _, _, second, _ = reference_history
    _runtime_ref(workspace, "refs/heads/local", first + "\n")
    _runtime_ref(workspace, "packed-refs", "# pack-refs with: peeled fully-peeled sorted\n" + second + " refs/remotes/origin/master\n")
    _runtime_ref(workspace, "refs/remotes/origin/HEAD", "ref: refs/remotes/origin/master\n")
    _runtime_ref(workspace, "logs/HEAD", "0" * 40 + " " + first + " Test <test@example.invalid> 1 +0000\tcheckout\n")
    _runtime_ref(workspace, "ORIG_HEAD", second + "\n")
    _runtime_ref(workspace, "FETCH_HEAD", second + "\t\tbranch 'master'\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None
    assert result.refs.all_commits_reachable is True
    assert result.refs.commits_observed == 2
    assert len(result.refs.metadata_sha256) == 64
    assert not result.deletion_authorized


def test_reconcile_retains_unique_ref_and_reflog(index_reference, reference_history, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, first = index_reference
    _, _, _, _, divergent = reference_history
    branch = _runtime_ref(workspace, "refs/heads/unpublished", divergent + "\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.index is not None and result.index.matches_reference
    assert result.tree is not None and result.tree.matches_reference
    assert result.refs is not None and result.refs.all_commits_reachable is False
    assert result.reason == "local_ref_or_reflog_not_in_remote_default"
    branch.unlink()
    _runtime_ref(
        workspace, "logs/HEAD",
        divergent + " " + first + " Test <test@example.invalid> 1 +0000\treset\n",
    )
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is False
    assert not result.deletion_authorized


def test_reconcile_preserves_shadowed_packed_ref(index_reference, reference_history, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, first = index_reference
    _, _, _, _, divergent = reference_history
    _runtime_ref(workspace, "refs/heads/local", first + "\n")
    _runtime_ref(workspace, "packed-refs", divergent + " refs/heads/local\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is False
    assert not result.deletion_authorized


def test_reconcile_real_stash_and_missing_ref(index_reference, tmp_path):
    import subprocess

    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _ = index_reference
    (reference / "file").write_bytes(b"unique stash contents\n")
    subprocess.check_call(["git", "-C", str(reference), "stash", "push", "-m", "preserve"])
    stash = subprocess.check_output(
        ["git", "-C", str(reference), "rev-parse", "refs/stash"], text=True,
    ).strip()
    ref = _runtime_ref(workspace, "refs/stash", stash + "\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is False
    ref.write_text("f" * 40 + "\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is None
    assert result.reason == "ref_commit_unavailable_or_unsupported"
    assert not result.deletion_authorized


@pytest.mark.parametrize(("name", "content", "reason"), [
    ("refs/heads/x.lock", "", "workspace_ref_locked"),
    ("refs/heads/x", "ref: refs/heads/x\n", "invalid_symbolic_ref"),
    ("refs/heads/x", "ref: refs/heads/missing\n", "unresolved_symbolic_ref"),
    ("logs/HEAD", "invalid log\n", "invalid_workspace_reflog"),
    ("MERGE_HEAD", "", "workspace_git_operation_or_unsupported_layout"),
    ("commondir", "../other\n", "workspace_git_operation_or_unsupported_layout"),
    ("worktrees/linked/HEAD", "ref: refs/heads/unique\n", "workspace_git_operation_or_unsupported_layout"),
    ("modules/retained/HEAD", "ref: refs/heads/unique\n", "workspace_git_operation_or_unsupported_layout"),
    ("reftable/tables.list", "unique.ref\n", "workspace_git_operation_or_unsupported_layout"),
    ("info/grafts", "unreviewed history override\n", "workspace_git_operation_or_unsupported_layout"),
    ("MERGE_AUTOSTASH", "f" * 40 + "\n", "workspace_git_operation_or_unsupported_layout"),
])
def test_reconcile_refs_fail_closed(index_reference, tmp_path, name, content, reason):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _ = index_reference
    _runtime_ref(workspace, name, content)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is None
    assert result.reason == reason
    assert not result.deletion_authorized


def test_reconcile_ref_budget_and_symlink(index_reference, tmp_path, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, first = index_reference
    ref = _runtime_ref(workspace, "refs/heads/local", first + "\n")
    monkeypatch.setattr(inventory, "_MAX_REF_FILES", 1)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "ref_file_budget_exhausted"
    monkeypatch.setattr(inventory, "_MAX_REF_FILES", 2000)
    ref.unlink()
    ref.symlink_to(reference / ".git/HEAD")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "workspace_refs_unavailable"
    assert not result.deletion_authorized


def test_operator_cli_exact_task_is_read_only(index_reference, tmp_path, monkeypatch, capsys):
    import sys

    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _ = index_reference
    monkeypatch.setattr(
        sys, "argv",
        ["inventory", "--project", PROJECT, "--task-id", TASK, "--config-dir", str(tmp_path)],
    )
    before = (workspace / ".git/index").read_bytes()
    assert inventory.main() == 0
    data = json.loads(capsys.readouterr().out)
    assert data["task_id"] == TASK
    assert data["refs"]["all_commits_reachable"] is True
    assert data["deletion_authorized"] is False
    assert (workspace / ".git/index").read_bytes() == before
    (workspace / "unique.local").write_text("preserve")
    assert inventory.main() == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "extra_workspace_entry"
    assert (workspace / "unique.local").read_text() == "preserve"


def test_operator_cli_rejects_missing_config(roots, monkeypatch):
    import sys

    from examples.mcp_server import runtime_workspace_inventory as inventory

    monkeypatch.setattr(sys, "argv", ["inventory", "--project", PROJECT, "--task-id", TASK])
    with pytest.raises(SystemExit) as exc:
        inventory.main()
    assert exc.value.code == 2


def _write_runtime_object(reference, workspace, body):
    import subprocess

    oid = subprocess.check_output(
        ["git", "-C", str(reference), "hash-object", "-w", "--stdin"], input=body,
    ).decode().strip()
    rel = Path("objects") / oid[:2] / oid[2:]
    target = workspace / ".git" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((reference / ".git" / rel).read_bytes())
    return target


def test_reconcile_loose_objects_detects_unreferenced_blob(index_reference, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _ = index_reference
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.objects is not None
    assert result.objects.all_objects_reachable is True
    assert result.objects.objects_observed == 3
    assert not result.deletion_authorized
    target = _write_runtime_object(reference, workspace, b"unpublished dangling blob\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.refs is not None and result.refs.all_commits_reachable is True
    assert result.objects is not None and result.objects.all_objects_reachable is False
    assert result.reason == "local_objects_not_in_remote_default"
    assert target.exists()
    assert not result.deletion_authorized


def test_reconcile_invalid_loose_object_preserved(index_reference, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, _ = index_reference
    target = _write_runtime_object(reference, workspace, b"corrupt me\n")
    target.write_bytes(b"not zlib")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.objects is not None and result.objects.all_objects_reachable is None
    assert result.reason == "invalid_loose_object"
    assert not result.deletion_authorized


def test_reconcile_actual_pack_without_worker_git(index_reference, tmp_path):
    import subprocess

    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, first = index_reference
    pack_dir = workspace / ".git/objects/pack"
    pack_dir.mkdir()
    subprocess.check_output(
        ["git", "-C", str(reference), "pack-objects", "--revs", str(pack_dir / "pack")],
        input=(first + "\n").encode(),
    )
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.objects is not None
    assert result.objects.all_objects_reachable is True, result
    assert result.objects.objects_observed == 3
    assert not result.deletion_authorized
    packed = next(pack_dir.glob("*.pack"))
    raw = packed.read_bytes()
    packed.chmod(0o600)
    packed.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "workspace_pack_verification_failed"
    assert not result.deletion_authorized


def test_reconcile_object_alternates_and_budget_fail_closed(index_reference, tmp_path, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, _ = index_reference
    info = workspace / ".git/objects/info"
    info.mkdir()
    alternate = info / "alternates"
    alternate.write_text("/untrusted/objects\n")
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "unsupported_object_info"
    alternate.unlink()
    monkeypatch.setattr(inventory, "_MAX_OBJECT_BYTES", 1)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "object_byte_budget_exhausted"
    assert not result.deletion_authorized


def test_reconcile_packed_only_unique_object(index_reference, tmp_path):
    import subprocess

    from examples.mcp_server import runtime_workspace_inventory as inventory

    reference, workspace, first = index_reference
    unique = subprocess.check_output(
        ["git", "-C", str(reference), "hash-object", "-w", "--stdin"],
        input=b"unreferenced packed object\n",
    ).decode().strip()
    pack_dir = workspace / ".git/objects/pack"
    pack_dir.mkdir()
    subprocess.check_output(
        ["git", "-C", str(reference), "pack-objects", "--revs", str(pack_dir / "pack")],
        input=(first + "\n" + unique + "\n").encode(),
    )
    for directory in (workspace / ".git/objects").iterdir():
        if len(directory.name) == 2:
            for entry in directory.iterdir():
                entry.unlink()
            directory.rmdir()
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.objects is not None
    assert result.objects.all_objects_reachable is False
    assert result.objects.objects_observed == 4
    assert result.reason == "local_objects_not_in_remote_default"
    assert not result.deletion_authorized


def test_reconcile_missing_head_object(index_reference, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, first = index_reference
    (workspace / ".git/objects" / first[:2] / first[2:]).unlink()
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.objects is not None and result.objects.all_objects_reachable is None
    assert result.reason == "workspace_head_object_missing"
    assert not result.deletion_authorized


@pytest.mark.parametrize("state_present", [True, False])
@pytest.mark.parametrize("contract_present", [True, False])
def test_unbound_preclaim_blocks_reconciliation_even_without_metadata(
    roots, tmp_path, monkeypatch, state_present, contract_present,
):
    from examples.mcp_server import candidate_clone
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, _, delivery, _ = roots
    if state_present:
        write_task(state)
    trusted = trusted_task(delivery, job_id=None)
    if not contract_present:
        (trusted / "delivery-contract.json").unlink()

    def unexpected_reference(*args, **kwargs):
        pytest.fail("unbound attempt must be preserved before Git reconciliation")

    monkeypatch.setattr(candidate_clone, "_source_root", unexpected_reference)
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "unbound_attempt"
    assert result.workspace_head_reachable is None
    assert not result.deletion_authorized
    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.attempt_id == "b" * 32
    assert row.job_id is None


def test_clean_workspace_with_unbound_preclaim_is_not_reconciled(index_reference, roots, tmp_path):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, _, first = index_reference
    _, _, delivery, _ = roots
    clean = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert clean.reason == "remote_tree_index_refs_objects_observed_requires_lifecycle_proof"

    task = trusted_task(delivery, job_id=None)
    contract = task / "delivery-contract.json"
    payload = json.loads(contract.read_text())
    payload["base_ref"] = first
    contract.write_text(json.dumps(payload))
    blocked = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert blocked.reason == "unbound_attempt"
    assert blocked.workspace_head_reachable is None
    assert blocked.tree is None
    assert not blocked.deletion_authorized


@pytest.mark.parametrize("layout, reason", [
    ("both", "ambiguous_task_state"),
    ("foreign_current", "current_task_state"),
    ("foreign_archive", "unbound_attempt"),
])
def test_reconcile_preserves_ambiguous_or_foreign_task_state(
    index_reference, roots, tmp_path, layout, reason,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, _, delivery, _ = roots
    _, _, first = index_reference
    archive = state / "archive" / TASK
    if layout == "both":
        write_task(state, "tasks", base_ref=first)
    elif layout == "foreign_current":
        current = state / "tasks" / TASK
        archive.rename(current)
        (current / "task.json").write_text(json.dumps({"task_id": "foreign", "base_ref": first}))
    else:
        (archive / "task.json").write_text(json.dumps({"task_id": "foreign", "base_ref": first}))
        trusted_task(delivery, job_id=None)

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    if layout == "foreign_archive":
        assert row.attempt_id == "b" * 32
        assert row.job_id is None
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == reason
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized


@pytest.mark.parametrize("folder", ["tasks", "archive"])
@pytest.mark.parametrize("invalid", ["missing", "malformed", "list", "symlink"])
@pytest.mark.parametrize("binding", ["absent", "unbound", "bound"])
def test_invalid_worker_metadata_preserves_observed_identity(
    index_reference, roots, tmp_path, folder, invalid, binding,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, workspace, delivery, _ = roots
    _, _, first = index_reference
    directory = state / "archive" / TASK
    if folder == "tasks":
        destination = state / folder / TASK
        directory.rename(destination)
        directory = destination
    metadata = directory / "task.json"
    if invalid == "missing":
        metadata.unlink()
    elif invalid == "malformed":
        metadata.write_text("{")
    elif invalid == "list":
        metadata.write_text("[]")
    else:
        metadata.unlink()
        metadata.symlink_to(workspace / ".git/HEAD")
    if binding != "absent":
        trusted_task(delivery, job_id=None if binding == "unbound" else "job-id")

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == first
    assert row.inode == workspace.stat().st_ino
    assert row.state_location == folder
    assert row.reason == "invalid_task_metadata"
    assert row.base_ref is None and row.source_ref is None
    assert row.attempt_id == ("b" * 32 if binding != "absent" else None)
    assert row.job_id == ("job-id" if binding == "bound" else None)
    assert row.delivery_head is None
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == (
        "current_task_state" if folder == "tasks" else
        "unbound_attempt" if binding == "unbound" else
        "delivery_identity_mismatch" if binding == "bound" else
        "invalid_task_metadata"
    )
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized


@pytest.mark.parametrize("invalid_folder", ["tasks", "archive", "both"])
def test_unreadable_duplicate_task_state_keeps_current_guard(
    index_reference, roots, tmp_path, invalid_folder,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, _, _, _ = roots
    _, _, first = index_reference
    current = write_task(state, "tasks", base_ref=first)
    archive = state / "archive" / TASK
    for folder, path in (("tasks", current), ("archive", archive)):
        if invalid_folder in {folder, "both"}:
            (path / "task.json").unlink()

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == first
    assert row.state_location == "tasks"
    assert row.reason == "invalid_task_metadata"
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == "current_task_state"
    assert result.workspace_head_reachable is None
    assert not result.deletion_authorized


def test_task_metadata_read_preserves_aggregate_budget_failure(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, _, _, _ = roots
    write_task(state)
    monkeypatch.setattr(inventory, "_MAX_METADATA", 42)
    result = inventory.inventory_runtime_workspaces(PROJECT)
    assert not result.scan_complete
    assert result.incomplete_reason == "metadata_budget_exhausted"
    assert result.workspaces == ()


@pytest.mark.parametrize("folder", ["tasks", "archive"])
@pytest.mark.parametrize("invalid", [
    {"source_ref": 123},
    {"source_mode": "dirty_worktree_snapshot"},
    {"base_ref": "master"},
])
@pytest.mark.parametrize("preclaim", [False, True])
def test_invalid_source_preserves_independent_attempt(
    index_reference, roots, tmp_path, folder, invalid, preclaim,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, workspace, delivery, _ = roots
    _, _, first = index_reference
    directory = state / "archive" / TASK
    if folder == "tasks":
        destination = state / folder / TASK
        directory.rename(destination)
        directory = destination
    (directory / "task.json").write_text(json.dumps({
        "task_id": TASK, "base_ref": first, **invalid,
    }))
    if preclaim:
        trusted_task(delivery, job_id=None)

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == first
    assert row.inode == workspace.stat().st_ino
    assert row.state_location == folder
    assert row.reason == "invalid_task_source_contract"
    assert row.base_ref is None and row.source_ref is None
    assert row.attempt_id == ("b" * 32 if preclaim else None)
    assert row.job_id is None and row.delivery_head is None
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    expected = "current_task_state" if folder == "tasks" else (
        "unbound_attempt" if preclaim else "invalid_task_source_contract"
    )
    assert result.reason == expected
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized


@pytest.mark.parametrize("folder", ["tasks", "archive"])
@pytest.mark.parametrize("stage, reason", [
    ("binding", "invalid_attempt_binding"),
    ("contract", "invalid_delivery_contract"),
    ("receipt", "unverified_delivery_receipt"),
])
@pytest.mark.parametrize("damage", ["malformed", "list", "symlink", "deep"])
def test_invalid_delivery_metadata_preserves_independent_evidence(
    index_reference, roots, tmp_path, folder, stage, reason, damage,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, workspace, delivery, _ = roots
    _, _, first = index_reference
    if folder == "tasks":
        (state / "archive" / TASK).rename(state / "tasks" / TASK)
    task = trusted_task(delivery)
    contract = task / "delivery-contract.json"
    contract.write_text(json.dumps({**json.loads(contract.read_text()), "base_ref": first}))
    record = task / ("attempt-" + hashlib.sha256(("b" * 32).encode()).hexdigest()[:24])
    record.mkdir()
    receipt = record / "candidate-receipt.json"
    receipt.write_text("{}")
    path = {"binding": task / "attempt-binding.json", "contract": contract, "receipt": receipt}[stage]
    if damage == "symlink":
        path.unlink()
        path.symlink_to(workspace / ".git/HEAD")
    else:
        path.write_text({"malformed": "{", "list": "[]", "deep": "[" * 2000 + "]" * 2000}[damage])

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == first
    assert row.inode == workspace.stat().st_ino
    assert row.state_location == folder
    assert row.base_ref == row.source_ref == first
    assert row.attempt_id == (None if stage == "binding" else "b" * 32)
    assert row.job_id == (None if stage == "binding" else "job-id")
    assert row.delivery_reason == reason
    assert row.delivery_head is None and row.delivery_receipt_sha256 is None
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == ("current_task_state" if folder == "tasks" else reason)
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized


@pytest.mark.parametrize("stage, reason", [
    ("project_dir", "invalid_trusted_task_state"),
    ("task_dir", "invalid_trusted_task_state"),
    ("attempt_dir", "unverified_delivery_receipt"),
    ("missing_contract", "missing_delivery_contract"),
    ("padded_fingerprint", "invalid_attempt_binding"),
    ("padded_job", "invalid_attempt_binding"),
])
def test_unavailable_delivery_metadata_is_not_absence(index_reference, roots, tmp_path, stage, reason):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    _, workspace, delivery, _ = roots
    _, _, first = index_reference
    task = trusted_task(delivery)
    contract = task / "delivery-contract.json"
    contract.write_text(json.dumps({**json.loads(contract.read_text()), "base_ref": first}))
    record = task / ("attempt-" + hashlib.sha256(("b" * 32).encode()).hexdigest()[:24])
    if stage in {"project_dir", "task_dir", "attempt_dir"}:
        path = {"project_dir": task.parent, "task_dir": task, "attempt_dir": record}[stage]
        if path.exists():
            path.rename(path.with_name(path.name + "-retained"))
        path.symlink_to(workspace, target_is_directory=True)
    elif stage == "missing_contract":
        contract.unlink()
    else:
        binding = task / "attempt-binding.json"
        value = json.loads(binding.read_text())
        key = "fingerprint" if stage == "padded_fingerprint" else "job_id"
        value[key] = " " + value[key]
        binding.write_text(json.dumps(value))

    row = inventory.observe_runtime_workspace(PROJECT, TASK)
    assert row.head == first and row.inode == workspace.stat().st_ino
    assert row.state_location == "archive"
    assert row.delivery_reason == reason
    assert row.attempt_id == ("b" * 32 if stage in {"attempt_dir", "missing_contract", "padded_job"} else None)
    assert row.job_id == ("job-id" if stage in {"attempt_dir", "missing_contract"} else None)
    assert row.delivery_head is None and row.delivery_receipt_sha256 is None
    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == reason
    assert result.workspace_head_reachable is None and result.tree is None
    assert not result.deletion_authorized


def test_delivery_metadata_budget_still_marks_inventory_incomplete(roots, monkeypatch):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, workspace, delivery, _ = roots
    metadata = write_task(state) / "task.json"
    task = trusted_task(delivery)
    binding = task / "attempt-binding.json"
    monkeypatch.setattr(
        inventory, "_MAX_METADATA",
        (workspace / ".git/HEAD").stat().st_size + metadata.stat().st_size + binding.stat().st_size - 1,
    )
    result = inventory.inventory_runtime_workspaces(PROJECT)
    assert not result.scan_complete
    assert result.incomplete_reason == "metadata_budget_exhausted"
    assert result.workspaces == ()


@pytest.mark.parametrize("layout, reason", [
    ("invalid_fingerprint", "invalid_attempt_binding"),
    ("foreign_without_task", "delivery_identity_mismatch"),
    ("blank_job", "invalid_attempt_binding"),
    ("missing_binding", "missing_attempt_binding"),
])
def test_reconcile_blocks_unverifiable_trusted_attempt(
    index_reference, roots, tmp_path, layout, reason,
):
    from examples.mcp_server import runtime_workspace_inventory as inventory

    state, _, delivery, _ = roots
    if layout == "invalid_fingerprint":
        trusted_task(delivery, fingerprint=" ")
    elif layout == "foreign_without_task":
        (state / "archive" / TASK / "task.json").unlink()
        (state / "archive" / TASK).rmdir()
        trusted_task(delivery, project="foreign")
    elif layout == "blank_job":
        trusted_task(delivery, job_id=" ")
    else:
        task = trusted_task(delivery)
        (task / "attempt-binding.json").unlink()

    result = inventory.reconcile_runtime_workspace(PROJECT, TASK, config_dir=tmp_path)
    assert result.reason == reason
    assert result.workspace_head_reachable is None
    assert result.tree is None
    assert not result.deletion_authorized
