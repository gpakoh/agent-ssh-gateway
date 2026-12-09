"""Explicit disposal of a redundant merge, not arbitrary tree-equal history."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from examples.mcp_server import candidate_clone as clones
from examples.mcp_server.candidate_clone import CandidateCloneError, candidate_cleanup
from tests.test_candidate_clone import _git, _idle_guard
from tests.test_candidate_clone import registry_fixture as registry_fixture


def _equivalent_candidate(registry_fixture, monkeypatch):
    workspace, source, config, journal, initial = registry_fixture
    default_branch = _git(source, "branch", "--show-current")
    _git(source, "checkout", "-qb", "side", initial)
    (source / "side.txt").write_text("delivered side\n")
    _git(source, "add", "side.txt")
    _git(source, "commit", "-qm", "side history")
    side = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-q", default_branch)
    (source / "README.md").write_text("reviewed base\n")
    _git(source, "commit", "-qam", "reviewed base")
    base = _git(source, "rev-parse", "HEAD")
    branch = "fix/historical-redundant-merge"
    prepared = clones.prepare_candidate_clone(
        "source-project", branch, base, config_dir=config, journal_root=journal,
    )
    root = workspace / ".mcp-candidate-clones" / prepared.project_id
    _git(root, "fetch", "-q", str(source), "side:refs/remotes/origin/side")
    _git(root, "merge", "-q", "--no-ff", "-s", "ours", "-m", "redundant local merge", side)
    head = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", f"{head}^{{tree}}")
    assert tree == _git(source, "rev-parse", f"{base}^{{tree}}")
    _git(source, "merge", "-q", "--no-ff", "-m", "reviewed delivery", side)
    remote_head = _git(source, "rev-parse", "HEAD")
    # Real Git graphs; only the network observation is replaced by a fixture.
    monkeypatch.setattr(
        clones, "_probe_remote_default_head",
        lambda _: clones.RemoteDefaultHeadProbe(
            clones.RemoteRefStatus.FOUND, default_branch, remote_head,
        ),
    )
    monkeypatch.setattr(
        clones, "_probe_remote_ref",
        lambda *_: clones.RemoteRefProbe(clones.RemoteRefStatus.ABSENT),
    )
    args = {
        "project_id": prepared.project_id,
        "expected_head_sha": head,
        "expected_branch": branch,
        "expected_source_project": "source-project",
        "preserved_ref": None,
        "config_dir": config,
        "journal_root": journal,
        "reference_guard": _idle_guard,
        "equivalent_merge": {
            "base_sha": base, "tree_sha": tree, "other_parent_sha": side,
            "reason": "Owner approved discarding the redundant local merge commit.",
        },
    }
    return root, source, args


def _assert_refused(root, args, *, match=None):
    before = (args["config_dir"] / "projects.yaml").read_bytes()
    with pytest.raises(CandidateCloneError, match=match):
        candidate_cleanup(**args)
    assert root.is_dir()
    assert (args["config_dir"] / "projects.yaml").read_bytes() == before
    tombstone, _ = clones._cleanup_tombstone_path(args["journal_root"], args["project_id"])
    assert not tombstone.exists()


def test_discards_only_redundant_merge_with_both_parents_delivered(registry_fixture, monkeypatch):
    root, _, args = _equivalent_candidate(registry_fixture, monkeypatch)
    # The actual historical Clicker candidate has a redundant local archive
    # alias at the same HEAD and origin tracking refs for its parents.
    _git(root, "branch", "archive/candidate-redundant")
    completed = candidate_cleanup(**args)
    assert completed.registry_removed and completed.directory_removed
    assert not root.exists()
    assert completed.as_dict()["equivalent_merge"] == args["equivalent_merge"]
    tombstone, _ = clones._cleanup_tombstone_path(args["journal_root"], args["project_id"])
    assert json.loads(tombstone.read_text())["equivalent_merge"] == args["equivalent_merge"]
    assert candidate_cleanup(**args).already_cleaned


@pytest.mark.parametrize("mutation", [
    "dirty", "ignored", "active", "unknown_remote", "published_branch",
    "wrong_tree", "wrong_base", "wrong_parent", "missing_remote_parent",
    "unrelated_ref", "unreachable", "wrong_metadata", "linear_commit",
    "changed_tree_merge", "graft", "no_approval",
])
def test_refuses_unproven_or_active_equivalent_merge(
    registry_fixture, monkeypatch, mutation,
):
    root, source, args = _equivalent_candidate(registry_fixture, monkeypatch)
    proof = args["equivalent_merge"]
    if mutation == "dirty":
        (root / "uncommitted.txt").write_text("preserve")
    elif mutation == "ignored":
        (root / ".git/info/exclude").write_text("private-output\n")
        (root / "private-output").write_text("preserve")
    elif mutation == "active":
        (root / ".ai-bridge").mkdir()
        (root / ".ai-bridge/current-plan.md").write_text("active")
    elif mutation == "unknown_remote":
        monkeypatch.setattr(clones, "_probe_remote_default_head", lambda _: clones.RemoteDefaultHeadProbe(clones.RemoteRefStatus.UNKNOWN))
    elif mutation == "published_branch":
        monkeypatch.setattr(clones, "_probe_remote_ref", lambda *_: clones.RemoteRefProbe(clones.RemoteRefStatus.FOUND, args["expected_head_sha"]))
    elif mutation == "wrong_tree":
        proof["tree_sha"] = "0" * 40
    elif mutation == "wrong_base":
        proof["base_sha"] = "0" * 40
    elif mutation == "wrong_parent":
        proof["other_parent_sha"] = "0" * 40
    elif mutation == "missing_remote_parent":
        monkeypatch.setattr(clones, "_probe_remote_default_head", lambda _: clones.RemoteDefaultHeadProbe(clones.RemoteRefStatus.FOUND, _git(source, "branch", "--show-current"), proof["base_sha"]))
    elif mutation == "unrelated_ref":
        _git(root, "branch", "unfinished", proof["base_sha"])
    elif mutation == "unreachable":
        subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input="unique data", text=True, capture_output=True, check=True)
    elif mutation == "wrong_metadata":
        metadata = root / ".git/mcp-candidate-clone.json"
        value = json.loads(metadata.read_text())
        value["head"] = args["expected_head_sha"]
        metadata.write_text(json.dumps(value))
    elif mutation == "linear_commit":
        _git(root, "commit", "--allow-empty", "-qm", "extra unique history")
        args["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
    elif mutation == "changed_tree_merge":
        (root / "new.txt").write_text("unique merged content")
        _git(root, "add", "new.txt")
        _git(root, "commit", "--amend", "--no-edit")
        args["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
    elif mutation == "graft":
        (root / ".git/info/grafts").write_text(args["expected_head_sha"] + "\n")
    else:
        proof["reason"] = ""
    _assert_refused(root, args)


def test_equivalent_merge_is_not_a_default_cleanup_mode(registry_fixture, monkeypatch):
    root, _, args = _equivalent_candidate(registry_fixture, monkeypatch)
    without = dict(args)
    without.pop("equivalent_merge")
    _assert_refused(root, without, match="delivery_guard")
    _assert_refused(root, dict(args, abandon_unmodified=True))
    _assert_refused(root, dict(args, preserved_ref="archive/candidate-redundant"))
    def active_reference():
        raise CandidateCloneError("WORKSPACE_CONTENDED", "active PR")
    _assert_refused(root, dict(args, reference_guard=active_reference), match="active PR")


def test_equivalent_merge_rechecks_remote_and_journal_before_recovery(registry_fixture, monkeypatch):
    root, _, args = _equivalent_candidate(registry_fixture, monkeypatch)
    original = clones.shutil.rmtree
    def interrupted(path, *a, **k):
        if Path(path) == root:
            raise OSError("injected removal interruption")
        return original(path, *a, **k)
    with monkeypatch.context() as interrupted_context:
        interrupted_context.setattr(clones.shutil, "rmtree", interrupted)
        with pytest.raises(CandidateCloneError, match="removal did not complete"):
            candidate_cleanup(**args)
    assert root.exists()
    changed = dict(args, equivalent_merge={**args["equivalent_merge"], "reason": "Different owner decision must not resume a leased deletion."})
    with pytest.raises(CandidateCloneError, match="tombstone identity"):
        candidate_cleanup(**changed)
    with monkeypatch.context() as remote_context:
        remote_context.setattr(clones, "_probe_remote_default_head", lambda _: clones.RemoteDefaultHeadProbe(clones.RemoteRefStatus.UNKNOWN))
        with pytest.raises(CandidateCloneError):
            candidate_cleanup(**args)
    assert root.exists()
    assert candidate_cleanup(**args).directory_removed


def test_equivalent_merge_uses_real_remote_default_and_absence_probes(registry_fixture, monkeypatch):
    probe_ref = clones._probe_remote_ref
    probe_default = clones._probe_remote_default_head
    root, source, args = _equivalent_candidate(registry_fixture, monkeypatch)
    monkeypatch.setattr(clones, "_probe_remote_ref", probe_ref)
    monkeypatch.setattr(clones, "_probe_remote_default_head", probe_default)
    # A local repository is the trusted remote only in this isolated test.
    monkeypatch.setattr(clones, "_resolve_trusted_remote", lambda _: ("fixture", str(source), "test-only"))
    assert candidate_cleanup(**args).directory_removed
    assert not root.exists()


def test_equivalent_merge_resumes_gitless_tail_only_if_delivered_subset(
    registry_fixture, monkeypatch,
):
    root, _, args = _equivalent_candidate(registry_fixture, monkeypatch)
    original = clones.shutil.rmtree

    def interrupted(path, *a, **k):
        if Path(path) == root:
            original(root / ".git")
            raise OSError("injected partial deletion")
        return original(path, *a, **k)

    with monkeypatch.context() as interrupted_context:
        interrupted_context.setattr(clones.shutil, "rmtree", interrupted)
        with pytest.raises(CandidateCloneError, match="removal did not complete"):
            candidate_cleanup(**args)
    assert root.exists() and not (root / ".git").exists()
    extra = root / "new-output.txt"
    extra.write_text("must not delete")
    with pytest.raises(CandidateCloneError, match="not present in the delivered base"):
        candidate_cleanup(**args)
    assert extra.read_text() == "must not delete"
    extra.unlink()
    assert candidate_cleanup(**args).directory_removed


def test_equivalent_merge_rejects_replaced_source_history(registry_fixture, monkeypatch):
    root, source, args = _equivalent_candidate(registry_fixture, monkeypatch)
    proof = args["equivalent_merge"]
    _git(source, "replace", proof["base_sha"], proof["other_parent_sha"])
    _assert_refused(root, args, match="replacement refs")
