"""Atomic new-subtree bootstrap on real temporary candidate directories."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.workspace.maintenance import candidate_directory_admission
from app.workspace.models import ProjectInfo
from app.workspace.policy import WorkspacePolicyError
from app.workspace.registry import WorkspaceRegistry


@pytest.fixture
def tree_workspace(tmp_path):
    root = tmp_path / ".mcp-candidate-clones" / "candidate-tree-test"
    root.mkdir(parents=True)
    (root / "README.md").write_bytes(b"existing\n")
    registry = WorkspaceRegistry(
        {"tree": ProjectInfo(project_id="tree", root=root, type="candidate-clone",
                             description="test", tags=[])},
        [tmp_path], granted_scopes={"project:read", "project:write"},
    )
    return root, registry


def _apply(registry, files, **kwargs):
    from app.workspace.tree import project_apply_tree

    return project_apply_tree("tree", "package", files, registry=registry, **kwargs)


def _assert_pristine(root):
    assert sorted(p.name for p in root.iterdir()) == ["README.md"]
    assert (root / "README.md").read_bytes() == b"existing\n"


def test_bootstrap_twelve_files_and_preview(tree_workspace):
    root, registry = tree_workspace
    files = {f"src/module{i}.py": f"value = {i}\n" for i in range(10)}
    files.update({"README.md": "example\n", "tests/test_smoke.py": "assert True\n"})
    preview = _apply(registry, files, dry_run=True)
    _assert_pristine(root)
    assert preview["file_count"] == 12
    assert preview["applied"] is False
    assert preview["manifest_sha256"] == _apply(
        registry, dict(reversed(list(files.items()))), dry_run=True
    )["manifest_sha256"]
    result = _apply(registry, files, expected_manifest_sha256=preview["manifest_sha256"])
    assert result["applied"] is True
    assert result["manifest_sha256"] == preview["manifest_sha256"]
    assert result["files"] == preview["files"]
    for entry in result["files"]:
        path = entry["path"]
        data = (root / path).read_bytes()
        assert data == files[Path(path).relative_to("package").as_posix()].encode()
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
    assert sorted(p.name for p in root.iterdir()) == ["README.md", "package"]


@pytest.mark.parametrize("files", [
    {"../escape": "x"}, {"/escape": "x"}, {"src//a": "x"},
    {"src/./a": "x"}, {"src/.git/config": "x"}, {"src/key.pem": "x"},
    {"a": "x", "a/b": "y"}, {"a": "a" * 1_000_001},
    {str(i): "x" for i in range(65)}, {"a": "x\x00"},
    {str(i): "a" * 1_000_000 for i in range(5)},
])
def test_invalid_manifest_is_read_only(tree_workspace, files):
    root, registry = tree_workspace
    with pytest.raises(WorkspacePolicyError):
        _apply(registry, files, dry_run=True)
    _assert_pristine(root)


def test_manifest_binding_required(tree_workspace):
    root, registry = tree_workspace
    preview = _apply(registry, {"a": "old"}, dry_run=True)
    for kwargs in ({}, {"expected_manifest_sha256": preview["manifest_sha256"]}):
        with pytest.raises(WorkspacePolicyError, match="manifest"):
            _apply(registry, {"a": "new"}, **kwargs)
        _assert_pristine(root)


def test_existing_destination_and_symlink_refused(tree_workspace, tmp_path):
    root, registry = tree_workspace
    (root / "package").mkdir()
    with pytest.raises(WorkspacePolicyError):
        _apply(registry, {"a": "x"}, dry_run=True)
    (root / "package").rmdir()
    (root / "package").symlink_to(tmp_path / "absent")
    with pytest.raises(WorkspacePolicyError):
        _apply(registry, {"a": "x"}, dry_run=True)
    assert (root / "package").is_symlink()


def test_staging_failure_leaves_no_partial_tree(tree_workspace, monkeypatch):
    from app.workspace import tree

    root, registry = tree_workspace
    files = {"a": "first", "b": "second"}
    preview = _apply(registry, files, dry_run=True)
    original = tree._write_entry

    def fail_second(stage_fd, parts, data):
        if parts == ("b",):
            raise OSError("injected write failure")
        original(stage_fd, parts, data)

    monkeypatch.setattr(tree, "_write_entry", fail_second)
    with pytest.raises(WorkspacePolicyError):
        _apply(registry, files, expected_manifest_sha256=preview["manifest_sha256"])
    _assert_pristine(root)


def test_destination_race_never_replaces_existing_directory(tree_workspace, monkeypatch):
    from app.workspace import tree

    root, registry = tree_workspace
    files = {"a": "first"}
    preview = _apply(registry, files, dry_run=True)
    original = tree._publish

    def race(root_fd, stage_name, destination):
        (root / "package").mkdir()
        original(root_fd, stage_name, destination)

    monkeypatch.setattr(tree, "_publish", race)
    with pytest.raises(WorkspacePolicyError) as failure:
        _apply(registry, files, expected_manifest_sha256=preview["manifest_sha256"])
    assert isinstance(failure.value.__cause__, FileExistsError)
    assert list((root / "package").iterdir()) == []
    assert sorted(p.name for p in root.iterdir()) == ["README.md", "package"]



def test_scope_and_non_candidate_rejected(tree_workspace, tmp_path):
    root, _ = tree_workspace
    for target, scopes in ((root, {"project:read"}), (tmp_path, {"project:write"})):
        registry = WorkspaceRegistry(
            {"tree": ProjectInfo(project_id="tree", root=target, type="python",
                                 description="test", tags=[])},
            [tmp_path], granted_scopes=scopes,
        )
        with pytest.raises(WorkspacePolicyError):
            _apply(registry, {"a": "x"}, dry_run=True)
    _assert_pristine(root)


def test_no_replace_unavailable_never_falls_back(tree_workspace, monkeypatch):
    import errno

    from app.workspace import tree

    root, registry = tree_workspace
    files = {"a": "first"}
    preview = _apply(registry, files, dry_run=True)

    def unsupported(*args):
        raise OSError(errno.ENOSYS, "not supported")

    monkeypatch.setattr(tree, "_publish", unsupported)
    with pytest.raises(WorkspacePolicyError):
        _apply(registry, files, expected_manifest_sha256=preview["manifest_sha256"])
    _assert_pristine(root)


def test_preview_is_bound_to_physical_root(tree_workspace, tmp_path):
    root, registry = tree_workspace
    files = {"a": "first"}
    preview = _apply(registry, files, dry_run=True)
    other = tmp_path / ".mcp-candidate-clones" / "candidate-other"
    other.mkdir()
    other_registry = WorkspaceRegistry(
        {"tree": ProjectInfo(project_id="tree", root=other, type="candidate-clone",
                             description="test", tags=[])},
        [tmp_path], granted_scopes={"project:write"},
    )
    with pytest.raises(WorkspacePolicyError, match="manifest"):
        _apply(other_registry, files, expected_manifest_sha256=preview["manifest_sha256"])
    assert list(other.iterdir()) == []
    _assert_pristine(root)

def test_candidate_interlock(tree_workspace):
    root, registry = tree_workspace
    with candidate_directory_admission(root, exclusive=False):
        with pytest.raises(WorkspacePolicyError, match="maintenance"):
            _apply(registry, {"a": "x"}, dry_run=True)
    _assert_pristine(root)
