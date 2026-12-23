from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from examples.mcp_server.verified_workspace import (
    VerifiedWorkspaceError,
    verify_registered_delivery_workspace,
)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / "allowed.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "allowed.txt")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "allowed.txt").write_text("candidate\n", encoding="utf-8")
    _git(root, "add", "allowed.txt")
    _git(root, "commit", "-q", "-m", "candidate")
    head = _git(root, "rev-parse", "HEAD")
    return root, base, head


def test_verified_workspace_accepts_exact_clean_scoped_commit(tmp_path: Path) -> None:
    root, base, head = _repo(tmp_path)
    proof = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    assert proof["base_sha"] == base
    assert proof["head_sha"] == head
    assert proof["clean"] is True
    assert proof["changed_files"] == ["allowed.txt"]
    assert proof["scope_verified"] is True


def test_verified_workspace_digest_stable_across_calls(tmp_path: Path) -> None:
    root, base, head = _repo(tmp_path)
    first = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    second = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    assert first == second
    digest = first["worktree_sha256"]
    assert isinstance(digest, str) and len(digest) == 64
    int(digest, 16)


def test_verified_workspace_digest_changes_after_unstaged_edit(tmp_path: Path) -> None:
    root, base, head = _repo(tmp_path)
    clean = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    (root / "allowed.txt").write_text("unstaged drift\n", encoding="utf-8")
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "WORKSPACE_DIRTY"
    assert "worktree_sha256" not in exc_info.value.details
    assert clean["worktree_sha256"]


def test_verified_workspace_staged_drift_detected_via_digest(tmp_path: Path) -> None:
    """Edit + ``git add`` keeps HEAD and shows in porcelain; the digest must
    still bind the content so a proof taken after staging cannot match a
    proof taken before the edit. The staged state is dirty for git, so the
    staged proof must fail closed rather than return a clean proof."""
    root, base, head = _repo(tmp_path)
    clean = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    (root / "allowed.txt").write_text("staged drift\n", encoding="utf-8")
    _git(root, "add", "allowed.txt")
    assert _git(root, "rev-parse", "HEAD") == head
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "WORKSPACE_DIRTY"
    assert clean["worktree_sha256"]


def test_verified_workspace_digest_catches_stat_cache_drift(tmp_path: Path) -> None:
    """A tracked file edited with preserved mtime/size can evade git's stat
    cache. The content digest must still differ from the clean proof."""
    root, base, head = _repo(tmp_path)
    clean = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt"],
    )
    target = root / "allowed.txt"
    stat = target.stat()
    target.write_text("candidatX\n", encoding="utf-8")
    assert target.stat().st_size == stat.st_size
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    # Git may still report clean via the stat cache; if it does, the digest
    # must differ. If git catches it, WORKSPACE_DIRTY is also fail-closed.
    try:
        proof = verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    except VerifiedWorkspaceError as exc:
        assert exc.code == "WORKSPACE_DIRTY"
    else:
        assert proof["worktree_sha256"] != clean["worktree_sha256"]


def test_verified_workspace_symlink_digests_link_target(tmp_path: Path) -> None:
    root, base, head = _repo(tmp_path)
    (root / "link.txt").symlink_to("allowed.txt")
    _git(root, "add", "link.txt")
    _git(root, "commit", "-q", "-m", "add link")
    head = _git(root, "rev-parse", "HEAD")
    proof = verify_registered_delivery_workspace(
        project_root=root,
        expected_base_sha=base,
        expected_head_sha=head,
        allowed_files=["allowed.txt", "link.txt"],
    )
    assert proof["worktree_sha256"]
    assert proof["changed_files"] == ["allowed.txt", "link.txt"]
    (root / "link.txt").unlink()
    (root / "link.txt").symlink_to("other.txt")
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt", "link.txt"],
        )
    assert exc_info.value.code == "WORKSPACE_DIRTY"


def test_verified_workspace_rejects_dirty_tree(tmp_path: Path) -> None:
    root, base, head = _repo(tmp_path)
    (root / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "WORKSPACE_DIRTY"


def test_verified_workspace_rejects_head_mismatch(tmp_path: Path) -> None:
    root, base, _head = _repo(tmp_path)
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=base,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "HEAD_MISMATCH"


def test_verified_workspace_rejects_out_of_scope_commit(tmp_path: Path) -> None:
    root, base, _head = _repo(tmp_path)
    (root / "other.txt").write_text("other\n", encoding="utf-8")
    _git(root, "add", "other.txt")
    _git(root, "commit", "-q", "-m", "other")
    head = _git(root, "rev-parse", "HEAD")
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "CANDIDATE_SCOPE_VIOLATION"
    assert exc_info.value.details == {"path": "other.txt", "disallowed_paths": ["other.txt"]}


def test_verified_workspace_reports_all_disallowed_paths(tmp_path: Path) -> None:
    root, base, _head = _repo(tmp_path)
    (root / "other1.txt").write_text("one\n", encoding="utf-8")
    (root / "other2.txt").write_text("two\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "other3.txt").write_text("three\n", encoding="utf-8")
    _git(root, "add", "other1.txt", "other2.txt", "sub/other3.txt")
    _git(root, "commit", "-q", "-m", "out of scope")
    head = _git(root, "rev-parse", "HEAD")
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=base,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "CANDIDATE_SCOPE_VIOLATION"
    assert exc_info.value.details == {
        "path": "other1.txt",
        "disallowed_paths": ["other1.txt", "other2.txt", "sub/other3.txt"],
    }


def test_verified_workspace_rejects_unrelated_base(tmp_path: Path) -> None:
    root, _base, head = _repo(tmp_path)
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    _git(orphan, "init", "-q")
    _git(orphan, "config", "user.name", "Test")
    _git(orphan, "config", "user.email", "test@example.invalid")
    (orphan / "x.txt").write_text("x\n", encoding="utf-8")
    _git(orphan, "add", "x.txt")
    _git(orphan, "commit", "-q", "-m", "orphan")
    orphan_sha = _git(orphan, "rev-parse", "HEAD")
    _git(root, "fetch", str(orphan), orphan_sha)
    with pytest.raises(VerifiedWorkspaceError) as exc_info:
        verify_registered_delivery_workspace(
            project_root=root,
            expected_base_sha=orphan_sha,
            expected_head_sha=head,
            allowed_files=["allowed.txt"],
        )
    assert exc_info.value.code == "BASE_MISMATCH"
