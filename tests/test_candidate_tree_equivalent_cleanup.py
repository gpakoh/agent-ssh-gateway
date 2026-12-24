"""Explicit disposal of a single-parent commit whose tree equals the creation base.

Unlike ``abandon_unmodified`` (HEAD == base) and ``equivalent_merge`` (a
two-parent merge), a tree-equivalent HEAD is a distinct single-parent commit
whose tree is byte-identical to the immutable creation-base tree. The commit
itself carries no unique content, so it is discardable only with an explicit
proof and a live remote-default ancestry check for the base.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from examples.mcp_server import candidate_clone as clones
from examples.mcp_server.candidate_clone import (
    CandidateCloneError,
    candidate_cleanup,
    validate_tree_equivalent,
)
from tests.test_candidate_clone import _git, _idle_guard
from tests.test_candidate_clone import registry_fixture as registry_fixture


def _tree_equivalent_candidate(registry_fixture, monkeypatch):
    workspace, source, config, journal, base = registry_fixture
    default_branch = _git(source, "branch", "--show-current")
    branch = "fix/historical-tree-equivalent"
    prepared = clones.prepare_candidate_clone(
        "source-project",
        branch,
        base,
        config_dir=config,
        journal_root=journal,
    )
    root = workspace / ".mcp-candidate-clones" / prepared.project_id
    # A distinct single-parent commit with no content change: HEAD != base,
    # HEAD has exactly one parent (the base), and HEAD's tree equals base's.
    _git(root, "commit", "-q", "--allow-empty", "-m", "no-op local commit")
    head = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", f"{head}^{{tree}}")
    assert tree == _git(source, "rev-parse", f"{base}^{{tree}}")
    assert _git(root, "rev-parse", f"{head}^") == base
    assert head != base
    # Advance the live default with a real change so the base is a proper
    # ancestor of the remote head, not the remote head itself.
    (source / "README.md").write_text("delivered change\n")
    _git(source, "commit", "-qam", "delivered change")
    remote_head = _git(source, "rev-parse", "HEAD")
    assert remote_head != base
    # Real Git graphs; only the network observation is replaced by a fixture.
    monkeypatch.setattr(
        clones,
        "_probe_remote_default_head",
        lambda _: clones.RemoteDefaultHeadProbe(
            clones.RemoteRefStatus.FOUND,
            default_branch,
            remote_head,
        ),
    )
    monkeypatch.setattr(
        clones,
        "_probe_remote_ref",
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
        "tree_equivalent": {
            "base_sha": base,
            "tree_sha": tree,
            "reason": "Owner approved discarding the no-op tree-equivalent commit.",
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


def test_discards_single_parent_tree_equivalent_commit(registry_fixture, monkeypatch):
    root, _, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
    # The historical candidate also carried a redundant archive alias at HEAD.
    _git(root, "branch", "archive/candidate-tree-equivalent")
    completed = candidate_cleanup(**args)
    assert completed.registry_removed and completed.directory_removed
    assert not root.exists()
    assert completed.as_dict()["tree_equivalent"] == args["tree_equivalent"]
    tombstone, _ = clones._cleanup_tombstone_path(args["journal_root"], args["project_id"])
    assert json.loads(tombstone.read_text())["tree_equivalent"] == args["tree_equivalent"]
    assert candidate_cleanup(**args).already_cleaned


@pytest.mark.parametrize(
    "mutation",
    [
        "dirty",
        "ignored",
        "active",
        "unknown_remote",
        "published_branch",
        "wrong_tree",
        "wrong_base",
        "base_not_in_remote",
        "head_not_expected",
        "two_parent",
        "parent_not_base",
        "unrelated_ref",
        "unreachable",
        "wrong_metadata",
        "graft",
        "no_approval",
    ],
)
def test_refuses_unproven_tree_equivalent(registry_fixture, monkeypatch, mutation):
    root, source, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
    proof = args["tree_equivalent"]
    if mutation == "dirty":
        (root / "uncommitted.txt").write_text("preserve")
    elif mutation == "ignored":
        (root / ".git/info/exclude").write_text("private-output\n")
        (root / "private-output").write_text("preserve")
    elif mutation == "active":
        (root / ".ai-bridge").mkdir()
        (root / ".ai-bridge/current-plan.md").write_text("active")
    elif mutation == "unknown_remote":
        monkeypatch.setattr(
            clones,
            "_probe_remote_default_head",
            lambda _: clones.RemoteDefaultHeadProbe(clones.RemoteRefStatus.UNKNOWN),
        )
    elif mutation == "published_branch":
        monkeypatch.setattr(
            clones,
            "_probe_remote_ref",
            lambda *_: clones.RemoteRefProbe(
                clones.RemoteRefStatus.FOUND, args["expected_head_sha"]
            ),
        )
    elif mutation == "wrong_tree":
        proof["tree_sha"] = "0" * 40
    elif mutation == "wrong_base":
        proof["base_sha"] = "0" * 40
    elif mutation == "base_not_in_remote":
        _git(source, "checkout", "-q", "--orphan", "unrelated")
        (source / "README.md").write_text("unrelated\n")
        _git(source, "add", "README.md")
        _git(source, "commit", "-qm", "unrelated root")
        orphan = _git(source, "rev-parse", "HEAD")
        monkeypatch.setattr(
            clones,
            "_probe_remote_default_head",
            lambda _: clones.RemoteDefaultHeadProbe(
                clones.RemoteRefStatus.FOUND,
                _git(source, "branch", "--show-current"),
                orphan,
            ),
        )
    elif mutation == "head_not_expected":
        args["expected_head_sha"] = "0" * 40
    elif mutation == "two_parent":
        _git(source, "checkout", "-q", "-b", "side", proof["base_sha"])
        (source / "side.txt").write_text("delivered side\n")
        _git(source, "add", "side.txt")
        _git(source, "commit", "-qm", "side history")
        side = _git(source, "rev-parse", "HEAD")
        _git(root, "fetch", "-q", str(source), "side:refs/remotes/origin/side")
        _git(root, "merge", "-q", "--no-ff", "-s", "ours", "-m", "local merge", side)
        args["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
        assert _git(root, "rev-parse", f"{args['expected_head_sha']}^{{tree}}") == proof["tree_sha"]
    elif mutation == "parent_not_base":
        _git(root, "commit", "-q", "--allow-empty", "-m", "second no-op commit")
        args["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
    elif mutation == "unrelated_ref":
        _git(root, "branch", "unfinished", proof["base_sha"])
    elif mutation == "unreachable":
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=root,
            input="unique data",
            text=True,
            capture_output=True,
            check=True,
        )
    elif mutation == "wrong_metadata":
        metadata = root / ".git/mcp-candidate-clone.json"
        value = json.loads(metadata.read_text())
        value["head"] = args["expected_head_sha"]
        metadata.write_text(json.dumps(value))
    elif mutation == "graft":
        (root / ".git/info/grafts").write_text(args["expected_head_sha"] + "\n")
    else:
        proof["reason"] = ""
    _assert_refused(root, args)


def test_tree_equivalent_is_not_a_default_cleanup_mode(registry_fixture, monkeypatch):
    root, _, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
    without = dict(args)
    without.pop("tree_equivalent")
    _assert_refused(root, without, match="delivery_guard")
    _assert_refused(root, dict(args, abandon_unmodified=True))
    _assert_refused(root, dict(args, preserved_ref="archive/candidate-tree-equivalent"))
    _assert_refused(root, dict(args, delivery_guard=_idle_guard))
    _assert_refused(
        root,
        dict(
            args,
            equivalent_merge={
                "base_sha": args["tree_equivalent"]["base_sha"],
                "tree_sha": args["tree_equivalent"]["tree_sha"],
                "other_parent_sha": args["expected_head_sha"],
                "reason": "Owner approved discarding the redundant local merge commit.",
            },
        ),
    )

    def active_reference():
        raise CandidateCloneError("WORKSPACE_CONTENDED", "active PR")

    _assert_refused(root, dict(args, reference_guard=active_reference), match="active PR")


def test_tree_equivalent_rechecks_remote_and_journal_before_recovery(registry_fixture, monkeypatch):
    root, _, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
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
    changed = dict(
        args,
        tree_equivalent={
            **args["tree_equivalent"],
            "reason": "Different owner decision must not resume a leased deletion.",
        },
    )
    with pytest.raises(CandidateCloneError, match="tombstone identity"):
        candidate_cleanup(**changed)
    with monkeypatch.context() as remote_context:
        remote_context.setattr(
            clones,
            "_probe_remote_default_head",
            lambda _: clones.RemoteDefaultHeadProbe(clones.RemoteRefStatus.UNKNOWN),
        )
        with pytest.raises(CandidateCloneError):
            candidate_cleanup(**args)
    assert root.exists()
    assert candidate_cleanup(**args).directory_removed


def test_tree_equivalent_uses_real_remote_default_and_absence_probes(registry_fixture, monkeypatch):
    probe_ref = clones._probe_remote_ref
    probe_default = clones._probe_remote_default_head
    root, source, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
    monkeypatch.setattr(clones, "_probe_remote_ref", probe_ref)
    monkeypatch.setattr(clones, "_probe_remote_default_head", probe_default)
    # A local repository is the trusted remote only in this isolated test.
    monkeypatch.setattr(
        clones, "_resolve_trusted_remote", lambda _: ("fixture", str(source), "test-only")
    )
    assert candidate_cleanup(**args).directory_removed
    assert not root.exists()


def test_tree_equivalent_resumes_gitless_tail_only_if_delivered_subset(
    registry_fixture, monkeypatch
):
    root, _, args = _tree_equivalent_candidate(registry_fixture, monkeypatch)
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


def test_validate_tree_equivalent_rejects_bad_shapes():
    assert validate_tree_equivalent(None) is None
    base, tree = "a" * 40, "b" * 40
    reason = "Owner approved discarding the no-op tree-equivalent commit."
    assert validate_tree_equivalent({"base_sha": base, "tree_sha": tree, "reason": reason}) == {
        "base_sha": base,
        "tree_sha": tree,
        "reason": reason,
    }
    for bad in (
        {"base_sha": base, "tree_sha": tree},
        {"base_sha": base, "tree_sha": tree, "reason": reason, "extra": "x"},
        {"base_sha": base.upper(), "tree_sha": tree, "reason": reason},
        {"base_sha": base, "tree_sha": "short", "reason": reason},
        {"base_sha": base, "tree_sha": tree, "reason": "too short"},
        {"base_sha": base, "tree_sha": tree, "reason": reason * 30},
        {"base_sha": base, "tree_sha": tree, "reason": reason + "\x01"},
        {"base_sha": 123, "tree_sha": tree, "reason": reason},
        "not-a-dict",
    ):
        with pytest.raises(CandidateCloneError) as excinfo:
            validate_tree_equivalent(bad)
        assert excinfo.value.code == "INVALID_INPUT"
