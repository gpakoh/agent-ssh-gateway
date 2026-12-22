"""Evidence-preserving, owner-only discard of one untracked managed-candidate file."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess

import pytest

from examples.mcp_server.candidate_clone import CandidateCloneError
from examples.mcp_server.candidate_file_discard import discard_untracked_candidate_file
from tests.test_candidate_abandon_unmodified import _empty_candidate
from tests.test_candidate_clone import registry_fixture as registry_fixture


def _setup(registry_fixture, monkeypatch, *, content: bytes = b"abandoned scratch\n"):
    root, cleanup_args = _empty_candidate(registry_fixture, monkeypatch)
    path = root / "scratch.txt"
    path.write_bytes(content)
    params = {
        "project_id": cleanup_args["project_id"],
        "expected_head_sha": cleanup_args["expected_head_sha"],
        "expected_branch": cleanup_args["expected_branch"],
        "expected_source_project": cleanup_args["expected_source_project"],
        "relative_path": path.name,
        "expected_size": len(content),
        "expected_sha256": hashlib.sha256(content).hexdigest(),
        "config_dir": cleanup_args["config_dir"],
        "journal_root": cleanup_args["journal_root"],
        "reference_guard": lambda: None,
    }
    return root, path, params


def _delivery_plan_setup(registry_fixture, monkeypatch):
    from tests.test_candidate_clone import _git

    root, plan, params = _setup_legacy_plan(registry_fixture, monkeypatch)
    remote_head = params["expected_head_sha"]
    _git(root, "commit", "--allow-empty", "-m", "unpublished delivery commit")
    params["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
    params.pop("relative_path")
    params.update(
        expected_index_sha256=hashlib.sha256(subprocess.check_output(
            ["git", "ls-files", "--stage", "-z"], cwd=root,
        )).hexdigest(),
        expected_status_sha256=hashlib.sha256(subprocess.check_output(
            ["git", "status", "--porcelain=v1"], cwd=root,
        )).hexdigest(),
        pull_number=176,
        expected_pull_head_sha=remote_head,
        expected_pull_base_sha=remote_head,
        expected_pull_base_branch="master",
    )
    return root, plan, params


def test_delivery_plan_preservation_binds_exact_pr_and_preserves_source(registry_fixture, monkeypatch):
    import json

    from examples.mcp_server import candidate_file_discard as module
    from tests.test_candidate_clone import _git

    root, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    original = plan.read_bytes()
    checks = []
    params["reference_guard"] = lambda: checks.append(True)
    receipt = module.preserve_active_delivery_plan(**params)
    assert receipt["preserved"] is True
    assert receipt["pull_number"] == 176
    assert receipt["expected_pull_head_sha"] == params["expected_pull_head_sha"]
    assert checks == [True, True, True]
    assert not plan.exists()
    assert _git(root, "rev-parse", "HEAD") == params["expected_head_sha"]
    assert _git(root, "status", "--porcelain") == ""
    archives = params["journal_root"] / "candidate-file-archive"
    assert (archives / (receipt["archive_id"] + ".blob")).read_bytes() == original
    identity = json.loads((archives / (receipt["operation_id"] + ".blob")).read_bytes())
    assert identity["pull_number"] == 176
    assert identity["head"] == params["expected_head_sha"]
    assert identity["archive_id"] == receipt["archive_id"]
    assert identity["expected_pull_base_sha"] == params["expected_pull_base_sha"]
    # Recreated byte-identical plan is not permission to replay the operation.
    plan.write_bytes(original)
    with pytest.raises(CandidateCloneError) as error:
        module.preserve_active_delivery_plan(**params)
    assert error.value.retryable is False
    assert error.value.details["operation_id"] == receipt["operation_id"]
    assert plan.read_bytes() == original


@pytest.mark.parametrize("change", ["index", "status", "head", "base", "extra", "ignored", "active", "lock"])
def test_delivery_plan_preservation_rejects_unproven_local_state(registry_fixture, monkeypatch, change):
    from examples.mcp_server import candidate_file_discard as module

    root, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    if change == "index":
        params["expected_index_sha256"] = "0" * 64
    elif change == "status":
        params["expected_status_sha256"] = "0" * 64
    elif change == "head":
        params["expected_pull_head_sha"] = "0" * 40
    elif change == "base":
        params["expected_pull_base_sha"] = "0" * 40
    elif change == "extra":
        (root / "extra.txt").write_bytes(b"keep")
    elif change == "ignored":
        (root / ".git" / "info" / "exclude").write_text(".ai-bridge/agent-status.md\n")
        (plan.parent / "agent-status.md").write_bytes(b"keep")
    elif change == "active":
        (plan.parent / "tasks").mkdir(exist_ok=True)
        (plan.parent / "tasks" / "active.json").write_bytes(b"keep")
    else:
        (root / ".git" / "index.lock").write_bytes(b"other")
    with pytest.raises(CandidateCloneError):
        module.preserve_active_delivery_plan(**params)
    assert plan.read_bytes() == b"abandoned scratch\n"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


@pytest.mark.parametrize("failure", ["remote_second", "remote_third", "archive_third", "new_status_third"])
def test_delivery_plan_preservation_fails_closed_after_archive(registry_fixture, monkeypatch, failure):
    from examples.mcp_server import candidate_file_discard as module

    root, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    original = plan.read_bytes()
    checks = []

    def guard():
        checks.append(True)
        if failure == "remote_second" and len(checks) == 2 or failure == "remote_third" and len(checks) == 3:
            raise CandidateCloneError("CHECK_FAILED", "remote PR changed")
        if failure == "archive_third" and len(checks) == 3:
            for archive in (params["journal_root"] / "candidate-file-archive").glob("*.blob"):
                archive.unlink()
        if failure == "new_status_third" and len(checks) == 3:
            (plan.parent / "agent-status.md").write_bytes(b"new work")

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError) as error:
        module.preserve_active_delivery_plan(**params)
    assert error.value.retryable is False
    assert plan.read_bytes() == original
    assert not list(plan.parent.glob(".mcp-discard-*"))


@pytest.mark.parametrize("fault", ["none", "ack", "unknown-head", "same-base"])
def test_single_discard_delivery_pr_binds_ancestry(registry_fixture, monkeypatch, fault):
    from tests.test_candidate_clone import _git

    root, path, params = _setup(registry_fixture, monkeypatch)
    remote_head = params["expected_head_sha"]
    _git(root, "commit", "--allow-empty", "-m", "unpublished delivery commit")
    params["expected_head_sha"] = _git(root, "rev-parse", "HEAD")
    contract = {
        "acknowledge": fault != "ack",
        "pull_number": 311,
        "head_sha": "f" * 40 if fault == "unknown-head" else remote_head,
        "base_sha": remote_head,
        "base_branch": params["expected_branch"] if fault == "same-base" else "master",
    }
    params["delivery_pr"] = contract
    if fault == "none":
        receipt = discard_untracked_candidate_file(**params)
        assert receipt["discarded"] is True
        assert receipt["delivery_pr"] == contract
        assert not path.exists()
        assert _git(root, "rev-parse", "HEAD") == params["expected_head_sha"]
    else:
        with pytest.raises(CandidateCloneError):
            discard_untracked_candidate_file(**params)
        assert path.read_bytes() == b"abandoned scratch\n"
        assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_discard_single_exact_untracked_file_preserves_durable_archive(registry_fixture, monkeypatch):
    root, path, params = _setup(registry_fixture, monkeypatch)
    before = (root / ".git" / "mcp-candidate-clone.json").read_bytes()
    receipt = discard_untracked_candidate_file(**params)

    assert receipt["discarded"] is True
    assert receipt["archived_size"] == params["expected_size"]
    assert receipt["archived_sha256"] == params["expected_sha256"]
    assert not path.exists()
    assert (root / ".git" / "mcp-candidate-clone.json").read_bytes() == before
    archives = list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
    assert len(archives) == 1
    assert archives[0].read_bytes() == b"abandoned scratch\n"
    assert archives[0].stat().st_mode & 0o077 == 0
    from tests.test_candidate_clone import _git

    assert _git(root, "status", "--porcelain") == ""


@pytest.mark.parametrize("mutation", ["sha", "size", "another", "tracked", "active", "hardlink", "symlink", "wrong-branch"])
def test_discard_rejects_all_nontrivial_candidate_mutations(registry_fixture, monkeypatch, mutation, tmp_path):
    root, path, params = _setup(registry_fixture, monkeypatch)
    if mutation == "sha":
        params["expected_sha256"] = "0" * 64
    elif mutation == "size":
        params["expected_size"] += 1
    elif mutation == "another":
        (root / "another-file.txt").write_text("important", encoding="utf-8")
    elif mutation == "tracked":
        (root / "README.md").write_text("important", encoding="utf-8")
    elif mutation == "active":
        bridge = root / ".ai-bridge"
        bridge.mkdir()
        (bridge / "current-plan.md").write_text("important", encoding="utf-8")
    elif mutation == "hardlink":
        os.link(path, tmp_path / "valuable-copy")
    elif mutation == "symlink":
        outside = tmp_path / "outside-secret"
        outside.write_text("important", encoding="utf-8")
        path.unlink()
        path.symlink_to(outside)
    else:
        params["expected_branch"] = "fix/unrelated"
    with pytest.raises(CandidateCloneError):
        discard_untracked_candidate_file(**params)
    assert path.exists() or path.is_symlink()
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


@pytest.mark.parametrize("relative_path", ["/tmp/file", "../scratch.txt", ".git/config", ".ai-bridge/plan", "name//file", "file name", "a/" * 7 + "z"])
def test_discard_rejects_bad_target_path(registry_fixture, monkeypatch, relative_path):
    _, path, params = _setup(registry_fixture, monkeypatch)
    params["relative_path"] = relative_path
    with pytest.raises(CandidateCloneError, match="relative_path"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("when", ["before", "reference_guard", "second_reference_guard"])
def test_single_discard_rejects_hidden_tracked_drift(registry_fixture, monkeypatch, flag, when):
    from tests.test_candidate_clone import _git

    root, path, params = _setup(registry_fixture, monkeypatch)
    original = path.read_bytes()
    tracked = root / "README.md"
    _git(root, "update-index", flag, "README.md")
    calls = []

    def drift():
        tracked.write_bytes(b"uncommitted source to preserve")
        assert _git(root, "status", "--porcelain") == "?? scratch.txt"

    def guard():
        calls.append(True)
        if when == "reference_guard" and len(calls) == 1:
            drift()
        if when == "second_reference_guard" and len(calls) == 2:
            drift()

    params["reference_guard"] = guard
    if when == "before":
        drift()
    with pytest.raises(CandidateCloneError, match="tracked content differs from HEAD"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == original
    assert tracked.read_bytes() == b"uncommitted source to preserve"
    assert len(calls) == {"before": 0, "reference_guard": 1, "second_reference_guard": 2}[when]
    assert not list(root.glob(".mcp-discard-*"))
    archives = list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
    if when == "second_reference_guard":
        assert len(archives) == 1
        assert archives[0].read_bytes() == original
    else:
        assert not archives


@pytest.mark.parametrize("legacy", [False, True])
def test_single_discard_refuses_shared_directory_writer(registry_fixture, monkeypatch, legacy):
    from app.workspace.maintenance import candidate_directory_admission

    setup = _setup_legacy_plan if legacy else _setup
    root, path, params = setup(registry_fixture, monkeypatch)
    with candidate_directory_admission(root, exclusive=False):
        with pytest.raises(CandidateCloneError, match="candidate maintenance"):
            discard_untracked_candidate_file(**params)
        assert path.read_bytes() == b"abandoned scratch\n"
        assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
    assert discard_untracked_candidate_file(**params)["discarded"] is True


def test_single_discard_preserves_existing_index_lock(registry_fixture, monkeypatch):
    root, path, params = _setup(registry_fixture, monkeypatch)
    lock = root / ".git" / "index.lock"
    lock.write_bytes(b"other writer")
    with pytest.raises(CandidateCloneError, match="index lock"):
        discard_untracked_candidate_file(**params)
    assert lock.read_bytes() == b"other writer"
    assert path.read_bytes() == b"abandoned scratch\n"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_single_discard_excludes_real_git_writers_during_reference_checks(registry_fixture, monkeypatch):
    root, path, params = _setup(registry_fixture, monkeypatch)
    lock = root / ".git" / "index.lock"
    before = (root / ".git" / "index").read_bytes()
    checks = []

    def guard():
        result = subprocess.run(
            ["git", "add", "-A"], cwd=root, capture_output=True, timeout=10, check=False,
        )
        assert result.returncode != 0, "concurrent Git add was not excluded"
        assert b"index.lock" in result.stderr
        assert lock.is_file()
        checks.append(True)

    params["reference_guard"] = guard
    assert discard_untracked_candidate_file(**params)["discarded"] is True
    assert checks == [True, True]
    assert not path.exists()
    assert not lock.exists()
    assert (root / ".git" / "index").read_bytes() == before


@pytest.mark.parametrize("guard_number", [1, 2])
def test_single_discard_rejects_same_tree_head_drift(registry_fixture, monkeypatch, guard_number):
    from tests.test_candidate_clone import _git

    root, path, params = _setup(registry_fixture, monkeypatch)
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    new_head = _git(root, "commit-tree", tree, "-p", params["expected_head_sha"], "-m", "other head")
    checks = []

    def guard():
        checks.append(True)
        if len(checks) == guard_number:
            _git(root, "update-ref", "HEAD", new_head, params["expected_head_sha"])

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError, match="HEAD changed"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"
    assert _git(root, "rev-parse", "HEAD") == new_head
    assert not (root / ".git" / "index.lock").exists()


def test_single_discard_refuses_lost_index_lock(registry_fixture, monkeypatch):
    root, path, params = _setup(registry_fixture, monkeypatch)
    lock = root / ".git" / "index.lock"
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == 2:
            lock.unlink()
            lock.write_bytes(b"replacement")

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError, match="lock ownership lost") as error:
        discard_untracked_candidate_file(**params)
    assert error.value.retryable is False
    assert lock.read_bytes() == b"replacement"
    assert path.read_bytes() == b"abandoned scratch\n"


def test_discard_exact_python_cache_file(registry_fixture, monkeypatch):
    from tests.test_candidate_clone import _git

    root, scratch, params = _setup(registry_fixture, monkeypatch)
    relative = "tests/__pycache__/test_retry_fixture_lifecycle.cpython-312.pyc"
    path = root / relative
    path.parent.mkdir(parents=True)
    scratch.rename(path)
    params["relative_path"] = relative
    head = _git(root, "rev-parse", "HEAD")

    receipt = discard_untracked_candidate_file(**params)

    assert receipt["discarded"] is True
    assert not path.exists()
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "rev-parse", "HEAD") == head
    archive = params["journal_root"] / "candidate-file-archive" / (receipt["archive_id"] + ".blob")
    assert archive.read_bytes() == b"abandoned scratch\n"


@pytest.mark.parametrize("relative", [
    "tests/__pycache__/file.txt",
    "tests/__pycache__/nested/test.cpython-312.pyc",
    "tests/__pycache__/__pycache__/test.cpython-312.pyc",
    "tests/_private/test.cpython-312.pyc",
    "tests/__pycache__/../test.cpython-312.pyc",
    ".git/__pycache__/test.cpython-312.pyc",
    ".ai-bridge/__pycache__/test.cpython-312.pyc",
    "tests/__pycache__",
])
def test_cache_path_exception_does_not_admit_other_paths(registry_fixture, monkeypatch, relative):
    _, path, params = _setup(registry_fixture, monkeypatch)
    params["relative_path"] = relative
    with pytest.raises(CandidateCloneError, match="relative_path"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_cache_path_still_requires_exact_idle_untracked_file(registry_fixture, monkeypatch):
    root, scratch, params = _setup(registry_fixture, monkeypatch)
    relative = "tests/__pycache__/test_retry_fixture_lifecycle.cpython-312.pyc"
    path = root / relative
    path.parent.mkdir(parents=True)
    scratch.rename(path)
    params["relative_path"] = relative
    (root / "valuable.txt").write_bytes(b"preserve")
    with pytest.raises(CandidateCloneError, match="other changes"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"
    assert (root / "valuable.txt").read_bytes() == b"preserve"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def _setup_legacy_plan(registry_fixture, monkeypatch):
    root, scratch, params = _setup(registry_fixture, monkeypatch)
    bridge = root / ".ai-bridge"
    bridge.mkdir()
    path = bridge / "current-plan.md"
    scratch.rename(path)
    params["relative_path"] = ".ai-bridge/current-plan.md"
    return root, path, params


def test_discard_exact_idle_legacy_plan_before_delivery(registry_fixture, monkeypatch):
    from tests.test_candidate_clone import _git

    root, plan, params = _setup_legacy_plan(registry_fixture, monkeypatch)
    (plan.parent / "tasks").mkdir()
    (plan.parent / "archive").mkdir()
    before = plan.read_bytes()
    head = _git(root, "rev-parse", "HEAD")
    calls = []
    params["reference_guard"] = lambda: calls.append(True)
    receipt = discard_untracked_candidate_file(**params)
    assert calls == [True, True]
    assert receipt["discarded"]
    assert not plan.exists()
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "rev-parse", "HEAD") == head
    archive = params["journal_root"] / "candidate-file-archive" / (receipt["archive_id"] + ".blob")
    assert archive.read_bytes() == before


@pytest.mark.parametrize("fault", [
    "hash", "size", "task", "archive", "status", "ignored_extra",
    "symlink", "hardlink", "tracked", "hidden_tracked", "other_source",
])
def test_legacy_plan_exception_preserves_other_evidence(registry_fixture, monkeypatch, fault):
    from tests.test_candidate_clone import _git

    root, plan, params = _setup_legacy_plan(registry_fixture, monkeypatch)
    before = plan.read_bytes()
    if fault == "hash":
        params["expected_sha256"] = "0" * 64
    elif fault == "size":
        params["expected_size"] += 1
    elif fault == "task":
        (plan.parent / "tasks" / "active").mkdir(parents=True)
    elif fault == "archive":
        (plan.parent / "archive" / "historic").mkdir(parents=True)
    elif fault == "status":
        (plan.parent / "agent-status.md").write_text("unfinished", encoding="utf-8")
    elif fault == "ignored_extra":
        (root / ".git" / "info" / "exclude").write_text(".ai-bridge/ignored.md\n", encoding="utf-8")
        (plan.parent / "ignored.md").write_text("preserve", encoding="utf-8")
    elif fault == "symlink":
        plan.rename(plan.parent / "real-plan")
        plan.symlink_to(plan.parent / "real-plan")
    elif fault == "hardlink":
        os.link(plan, root / ".git" / "hardlink")
    elif fault == "tracked":
        _git(root, "add", ".ai-bridge/current-plan.md")
    elif fault == "hidden_tracked":
        _git(root, "update-index", "--assume-unchanged", "README.md")
        (root / "README.md").write_text("preserve", encoding="utf-8")
    else:
        (root / "unfinished.py").write_text("preserve", encoding="utf-8")
    with pytest.raises(CandidateCloneError):
        discard_untracked_candidate_file(**params)
    assert plan.read_bytes() == before
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_legacy_plan_rechecks_idle_evidence_after_archive(registry_fixture, monkeypatch):
    _, plan, params = _setup_legacy_plan(registry_fixture, monkeypatch)
    before = plan.read_bytes()
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == 2:
            (plan.parent / "tasks" / "late").mkdir(parents=True)

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError):
        discard_untracked_candidate_file(**params)
    assert plan.read_bytes() == before
    assert calls == [True, True]
    assert (plan.parent / "tasks" / "late").is_dir()


@pytest.mark.parametrize("fault", ["missing", "changed", "symlink", "unsafe_mode"])
def test_legacy_plan_requires_durable_archive_after_final_reference_guard(
    registry_fixture, monkeypatch, tmp_path, fault,
):
    _, plan, params = _setup_legacy_plan(registry_fixture, monkeypatch)
    before = plan.read_bytes()
    calls = []

    def guard():
        calls.append(True)
        if len(calls) != 2:
            return
        archive = next((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
        if fault == "missing":
            archive.unlink()
        elif fault == "changed":
            archive.write_bytes(b"x" * len(before))
        elif fault == "symlink":
            target = tmp_path / "replacement"
            target.write_bytes(before)
            archive.unlink()
            archive.symlink_to(target)
        else:
            archive.chmod(0o644)

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError):
        discard_untracked_candidate_file(**params)
    assert calls == [True, True]
    assert plan.read_bytes() == before
    assert not list(plan.parent.glob(".mcp-discard-*"))


def test_discard_refuses_unsafe_archive_directory_without_deleting_file(
    registry_fixture, monkeypatch, tmp_path
):
    _, path, params = _setup(registry_fixture, monkeypatch)
    archive_dir = params["journal_root"] / "candidate-file-archive"
    outside = tmp_path / "untrusted"
    outside.mkdir()
    archive_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(CandidateCloneError, match="archive unsafe"):
        discard_untracked_candidate_file(**params)

    assert path.read_bytes() == b"abandoned scratch\n"
    assert not list(outside.iterdir())


def test_discard_rejects_fifo_before_open_without_hanging(
    registry_fixture, monkeypatch
):
    _, path, params = _setup(registry_fixture, monkeypatch)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(CandidateCloneError, match="other changes|type"):
        discard_untracked_candidate_file(**params)
    assert path.is_fifo()


def test_discard_requires_external_reference_guard_and_preserves_file(registry_fixture, monkeypatch):
    _, path, params = _setup(registry_fixture, monkeypatch)

    def active_reference():
        raise CandidateCloneError("WORKSPACE_CONTENDED", "active ref")

    params["reference_guard"] = active_reference
    with pytest.raises(CandidateCloneError, match="active ref"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_discard_detects_writer_race_after_quarantine_and_restores_path(
    registry_fixture, monkeypatch
):
    from examples.mcp_server import candidate_file_discard as module

    _, path, params = _setup(registry_fixture, monkeypatch)
    original_rename = module.os.rename
    observed = []

    def concurrent_change(src, dst, *args, **kwargs):
        result = original_rename(src, dst, *args, **kwargs)
        if src == "scratch.txt":
            observed.append(dst)
            fd = os.open(dst, os.O_WRONLY, dir_fd=kwargs["dst_dir_fd"])
            try:
                os.write(fd, b"abandoned CHANGED!")
            finally:
                os.close(fd)
        return result

    monkeypatch.setattr(module.os, "rename", concurrent_change)
    with pytest.raises(CandidateCloneError, match="changed"):
        discard_untracked_candidate_file(**params)

    assert len(observed) == 1
    assert path.is_file()
    assert path.read_bytes() == b"abandoned CHANGED!"
    archive = params["journal_root"] / "candidate-file-archive"
    assert [p.read_bytes() for p in archive.glob("*.blob")] == [b"abandoned scratch\n"]
    assert not list(path.parent.glob(".mcp-discard-*"))


def test_discard_replay_after_success_preserves_recreated_identical_file(
    registry_fixture, monkeypatch
):
    _, path, params = _setup(registry_fixture, monkeypatch)
    first = discard_untracked_candidate_file(**params)
    assert first["discarded"]
    assert not path.exists()

    # Same path, HEAD, SHA and size, but it is a NEW file. A replay of the
    # previous ambiguous request must never silently delete it.
    path.write_bytes(b"abandoned scratch\n")
    with pytest.raises(CandidateCloneError, match="archive already exists"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"
    archive = (
        params["journal_root"] / "candidate-file-archive" /
        (first["archive_id"] + ".blob")
    )
    assert archive.read_bytes() == b"abandoned scratch\n"


def test_discard_archive_collision_keeps_original_bytes(registry_fixture, monkeypatch):
    _, path, params = _setup(registry_fixture, monkeypatch)
    first = discard_untracked_candidate_file(**params)
    path.write_bytes(b"abandoned scratch\n")
    archive = params["journal_root"] / "candidate-file-archive" / (first["archive_id"] + ".blob")
    archive.write_bytes(b"evil but same length")
    with pytest.raises(CandidateCloneError, match="archive"):
        discard_untracked_candidate_file(**params)
    assert path.read_bytes() == b"abandoned scratch\n"


@pytest.mark.parametrize("fail_parent_sync", [False, True])
def test_discard_syncs_archive_parent_before_original_rename(
    registry_fixture, monkeypatch, fail_parent_sync,
):
    import stat

    from examples.mcp_server import candidate_file_discard as module

    _, path, params = _setup(registry_fixture, monkeypatch)
    parent = params["journal_root"].stat()
    original_fsync = module.os.fsync
    synced = []

    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (parent.st_dev, parent.st_ino):
            # The source must still exist and the exact archive must already be present.
            assert path.read_bytes() == b"abandoned scratch\n"
            archives = list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
            assert len(archives) == 1
            assert archives[0].read_bytes() == b"abandoned scratch\n"
            synced.append(True)
            if fail_parent_sync:
                raise OSError("directory fsync failed")
        return original_fsync(fd)

    monkeypatch.setattr(module.os, "fsync", sync)
    if fail_parent_sync:
        with pytest.raises(CandidateCloneError) as exc_info:
            discard_untracked_candidate_file(**params)
        assert exc_info.value.code == "AUDIT_UNAVAILABLE"
        assert path.read_bytes() == b"abandoned scratch\n"
    else:
        assert discard_untracked_candidate_file(**params)["discarded"]
        assert not path.exists()
    assert synced


def test_discard_zero_progress_archive_write_fails_closed(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    _, path, params = _setup(registry_fixture, monkeypatch)
    original_write = module.os.write
    injected = False

    def write(fd, data):
        nonlocal injected
        if not injected and bytes(data) == b"abandoned scratch\n":
            injected = True
            return 0
        return original_write(fd, data)

    monkeypatch.setattr(module.os, "write", write)
    with pytest.raises(CandidateCloneError) as exc_info:
        discard_untracked_candidate_file(**params)
    assert injected
    assert exc_info.value.code == "AUDIT_UNAVAILABLE"
    assert path.read_bytes() == b"abandoned scratch\n"


def _setup_batch(registry_fixture, monkeypatch, *, second_content=b"b" * (4 * 1024 * 1024 + 123)):
    from examples.mcp_server.candidate_file_discard import _git_bytes

    root, path, single = _setup(registry_fixture, monkeypatch)
    other = root / "archive.tgz"
    other.write_bytes(second_content)
    files = [
        {
            "relative_path": file.name,
            "expected_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "expected_size": file.stat().st_size,
        }
        for file in (path, other)
    ]
    params = {
        key: value for key, value in single.items()
        if key not in {"relative_path", "expected_size", "expected_sha256"}
    }
    params.update(
        files=files,
        expected_index_sha256=hashlib.sha256(_git_bytes(root, ["ls-files", "--stage", "-z"])).hexdigest(),
        expected_status_sha256=hashlib.sha256(_git_bytes(root, ["status", "--porcelain=v1"])).hexdigest(),
    )
    return root, path, other, params


def test_batch_discards_exact_python_cache_path(registry_fixture, monkeypatch):
    from examples.mcp_server.candidate_file_discard import (
        _git_bytes,
        discard_untracked_candidate_files,
    )
    from tests.test_candidate_clone import _git

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    relative = "tests/__pycache__/test_retry_fixture_lifecycle.cpython-312.pyc"
    path = root / relative
    path.parent.mkdir(parents=True)
    first.rename(path)
    params["files"][0]["relative_path"] = relative
    params["expected_status_sha256"] = hashlib.sha256(
        _git_bytes(root, ["status", "--porcelain=v1"])
    ).hexdigest()

    receipt = discard_untracked_candidate_files(**params)
    assert receipt["discarded"] is True
    assert not path.exists() and not second.exists()
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "rev-parse", "HEAD") == params["expected_head_sha"]
    archive_root = params["journal_root"] / "candidate-file-archive"
    actual = {
        record["path"]: (archive_root / (record["archive_id"] + ".blob")).read_bytes()
        for record in receipt["files"]
    }
    assert actual == {relative: b"abandoned scratch\n", second.name: b"second"}


def test_batch_refuses_shared_directory_writer_before_archival(registry_fixture, monkeypatch):
    from app.workspace.maintenance import candidate_directory_admission
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    with candidate_directory_admission(root, exclusive=False):
        with pytest.raises(CandidateCloneError, match="candidate maintenance") as error:
            module.discard_untracked_candidate_files(**params)
        assert error.value.retryable is True
        assert first.read_bytes() == b"abandoned scratch\n"
        assert second.read_bytes() == b"second"
        assert not (root / ".git" / "index.lock").exists()
        assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))
    assert module.discard_untracked_candidate_files(**params)["discarded"] is True


def test_batch_excludes_managed_file_edits_during_every_reference_check(registry_fixture, monkeypatch):
    from app.workspace.edit import project_file_edit
    from app.workspace.maintenance import CandidateMaintenanceContended
    from app.workspace.models import ProjectInfo
    from app.workspace.registry import WorkspaceRegistry
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    registry = WorkspaceRegistry(
        {"candidate-alias": ProjectInfo(project_id="candidate-alias", root=root,
                                        type="candidate-clone", description="test", tags=[])},
        [root.parent.parent], granted_scopes={"project:read", "project:write"},
    )
    checks = []

    def guard():
        with pytest.raises(CandidateMaintenanceContended):
            project_file_edit("candidate-alias", "scratch.txt", "scratch", "changed", registry=registry)
        checks.append(True)

    params["reference_guard"] = guard
    assert module.discard_untracked_candidate_files(**params)["discarded"] is True
    assert checks == [True, True, True]
    assert not first.exists() and not second.exists()


def test_batch_excludes_real_git_index_writers_until_completion(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    lock = root / ".git" / "index.lock"
    before = (root / ".git" / "index").read_bytes()
    seen = []

    def guard():
        # A real Git writer, not a mock: attempting to stage the two source
        # paths or the later quarantine paths must fail throughout cleanup.
        result = subprocess.run(
            ["git", "add", "-A"], cwd=root, capture_output=True, timeout=10, check=False,
        )
        assert result.returncode != 0, "concurrent Git add was not excluded"
        assert b"index.lock" in result.stderr
        assert lock.is_file()
        seen.append(True)

    params["reference_guard"] = guard
    receipt = module.discard_untracked_candidate_files(**params)
    assert receipt["discarded"] is True
    assert seen == [True, True, True]
    assert not lock.exists()
    assert not first.exists() and not second.exists()
    assert (root / ".git" / "index").read_bytes() == before


def test_batch_does_not_remove_existing_git_index_lock(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    lock = root / ".git" / "index.lock"
    lock.write_bytes(b"other writer owns this")
    with pytest.raises(CandidateCloneError, match="index lock"):
        module.discard_untracked_candidate_files(**params)
    assert lock.read_bytes() == b"other writer owns this"
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_batch_denies_alternate_git_index(registry_fixture, monkeypatch, tmp_path):
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    alternate = tmp_path / "alternate-index"
    shutil.copyfile(root / ".git" / "index", alternate)
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    with pytest.raises(CandidateCloneError, match="index path"):
        module.discard_untracked_candidate_files(**params)
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert not (root / ".git" / "index.lock").exists()
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_batch_refuses_lost_index_lock_without_unlinking_replacement(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    lock = root / ".git" / "index.lock"
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == 2:
            # Simulate an out-of-band lock replacement. Do not let the
            # cleanup overwrite/unlink the other writer's lock.
            lock.unlink()
            lock.write_bytes(b"replacement lock")

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError) as error:
        module.discard_untracked_candidate_files(**params)
    assert error.value.retryable is False
    assert error.value.details["outcome"] == "partial_or_unknown"
    assert lock.read_bytes() == b"replacement lock"
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert calls == [True, True]


def test_batch_archives_all_before_any_rename_and_preserves_index(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module
    from tests.test_candidate_clone import _git

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch)
    expected = {f.name: f.read_bytes() for f in (first, second)}
    guard_calls = []
    params["reference_guard"] = lambda: guard_calls.append(True)
    original_rename = module.os.rename
    seen = []

    def rename(src, dst, *args, **kwargs):
        if src in expected:
            archives = params["journal_root"] / "candidate-file-archive"
            contents = [p.read_bytes() for p in archives.glob("*.blob")]
            assert all(data in contents for data in expected.values())
            seen.append(src)
        return original_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(module.os, "rename", rename)
    receipt = module.discard_untracked_candidate_files(**params)
    assert receipt["discarded"] is True
    assert sorted(receipt["removed"]) == sorted(expected)
    assert sorted(seen) == sorted(expected)
    assert guard_calls == [True, True, True]
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "rev-parse", "HEAD") == params["expected_head_sha"]
    assert hashlib.sha256(module._git_bytes(root, ["ls-files", "--stage", "-z"])).hexdigest() == params["expected_index_sha256"]
    archive_root = params["journal_root"] / "candidate-file-archive"
    for record in receipt["files"]:
        assert (archive_root / (record["archive_id"] + ".blob")).read_bytes() == expected[record["path"]]
    assert (archive_root / (receipt["operation_id"] + ".blob")).is_file()
    completed_id = hashlib.sha256((receipt["operation_id"] + ":completed").encode()).hexdigest()
    assert (archive_root / (completed_id + ".blob")).is_file()


@pytest.mark.parametrize("fault", [
    "extra", "tracked", "hidden-tracked", "duplicate", "wrong-index",
    "wrong-status", "wrong-hash", "symlink", "hardlink", "oversize", "legacy",
])
def test_batch_denies_unreviewed_or_unsafe_entries(registry_fixture, monkeypatch, tmp_path, fault):
    from examples.mcp_server.candidate_file_discard import discard_untracked_candidate_files
    from tests.test_candidate_clone import _git

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    if fault == "extra":
        (root / "valuable.txt").write_bytes(b"preserve")
    elif fault == "tracked":
        (root / "README.md").write_bytes(b"preserve")
    elif fault == "hidden-tracked":
        _git(root, "update-index", "--assume-unchanged", "README.md")
        (root / "README.md").write_bytes(b"preserve")
    elif fault == "duplicate":
        params["files"][1] = params["files"][0].copy()
    elif fault == "wrong-index":
        params["expected_index_sha256"] = "0" * 64
    elif fault == "wrong-status":
        params["expected_status_sha256"] = "0" * 64
    elif fault == "wrong-hash":
        params["files"][1]["expected_sha256"] = "0" * 64
    elif fault == "symlink":
        outside = tmp_path / "outside-file"
        outside.write_bytes(b"second")
        second.unlink()
        second.symlink_to(outside)
    elif fault == "hardlink":
        os.link(second, tmp_path / "preserve-link")
    elif fault == "oversize":
        params["files"][1]["expected_size"] = 8 * 1024 * 1024 + 1
    else:
        params["files"][1]["relative_path"] = ".ai-bridge/current-plan.md"
    with pytest.raises(CandidateCloneError):
        discard_untracked_candidate_files(**params)
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


def test_batch_second_archive_failure_preserves_all_originals(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    _, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    archive = module._archive
    calls = []

    def failing_archive(*args, **kwargs):
        calls.append(args[1])
        if len(calls) == 3:
            raise CandidateCloneError("AUDIT_UNAVAILABLE", "injected archive failure")
        return archive(*args, **kwargs)

    monkeypatch.setattr(module, "_archive", failing_archive)
    with pytest.raises(CandidateCloneError) as error:
        module.discard_untracked_candidate_files(**params)
    assert error.value.retryable is False
    assert error.value.details["removed"] == []
    assert error.value.details["outcome"] == "partial_or_unknown"
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"


@pytest.mark.parametrize("deny_at", [1, 2, 3])
def test_batch_late_reference_restores_originals(registry_fixture, monkeypatch, deny_at):
    from examples.mcp_server import candidate_file_discard as module

    _, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == deny_at:
            raise CandidateCloneError("WORKSPACE_CONTENDED", "active reference")

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError):
        module.discard_untracked_candidate_files(**params)
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert not list(first.parent.glob(".mcp-discard-*"))
    assert len(calls) == deny_at


@pytest.mark.parametrize("guard_number", [2, 3])
@pytest.mark.parametrize("target", ["plan", "file"])
def test_batch_requires_durable_archive_after_reference_guard(
    registry_fixture, monkeypatch, guard_number, target,
):
    from examples.mcp_server import candidate_file_discard as module

    _, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    calls = []

    def guard():
        calls.append(True)
        if len(calls) != guard_number:
            return
        archive_root = params["journal_root"] / "candidate-file-archive"
        archive = next(
            p for p in archive_root.glob("*.blob")
            if (p.read_bytes().startswith(b"{") if target == "plan" else p.read_bytes() == b"second")
        )
        archive.unlink()

    params["reference_guard"] = guard
    with pytest.raises(CandidateCloneError) as error:
        module.discard_untracked_candidate_files(**params)
    assert error.value.retryable is False
    assert error.value.details["removed"] == []
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"
    assert not list(first.parent.glob(".mcp-discard-*"))


def test_batch_unlink_failure_has_partial_receipt_and_retains_archive(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    _, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    unlink = module.os.unlink
    calls = []

    def failing_unlink(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith(".mcp-discard-"):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("injected second removal failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(module.os, "unlink", failing_unlink)
    with pytest.raises(CandidateCloneError) as error:
        module.discard_untracked_candidate_files(**params)
    assert error.value.details["outcome"] == "partial_or_unknown"
    assert error.value.details["removed"] == [second.name]
    assert not second.exists()
    assert first.read_bytes() == b"abandoned scratch\n"
    archive_root = params["journal_root"] / "candidate-file-archive"
    assert any(p.read_bytes() == b"second" for p in archive_root.glob("*.blob"))
    assert any(p.read_bytes() == b"abandoned scratch\n" for p in archive_root.glob("*.blob"))


def test_batch_replay_preserves_recreated_exact_files(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    _, first, second, params = _setup_batch(registry_fixture, monkeypatch, second_content=b"second")
    assert module.discard_untracked_candidate_files(**params)["discarded"]
    first.write_bytes(b"abandoned scratch\n")
    second.write_bytes(b"second")
    with pytest.raises(CandidateCloneError, match="archive already exists"):
        module.discard_untracked_candidate_files(**params)
    assert first.read_bytes() == b"abandoned scratch\n"
    assert second.read_bytes() == b"second"


def _setup_generated_build_batch(registry_fixture, monkeypatch, count):
    from examples.mcp_server.candidate_file_discard import _git_bytes

    root, scratch, single = _setup(registry_fixture, monkeypatch)
    scratch.unlink()
    paths = []
    for index in range(count):
        path = root / "build" / "lib" / "app" / ("services" if index % 2 else "routes") / f"generated_{index:02}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"# generated module {index}\n".encode())
        paths.append(path)
    originals = {path.relative_to(root).as_posix(): path.read_bytes() for path in paths}
    params = {
        key: value for key, value in single.items()
        if key not in {"relative_path", "expected_size", "expected_sha256"}
    }
    params.update(
        files=[
            {"relative_path": name, "expected_sha256": hashlib.sha256(data).hexdigest(),
             "expected_size": len(data)}
            for name, data in originals.items()
        ],
        expected_index_sha256=hashlib.sha256(_git_bytes(root, ["ls-files", "--stage", "-z"])).hexdigest(),
        expected_status_sha256=hashlib.sha256(_git_bytes(root, ["status", "--porcelain=v1"])).hexdigest(),
    )
    return root, originals, params


@pytest.mark.parametrize("count", [15, 16])
def test_batch_generated_build_archives_every_file_before_any_move(registry_fixture, monkeypatch, count):
    from examples.mcp_server import candidate_file_discard as module

    root, originals, params = _setup_generated_build_batch(registry_fixture, monkeypatch, count)
    archive_root = params["journal_root"] / "candidate-file-archive"
    rename = module.os.rename
    observed = []

    def verify_archive_before_move(src, dst, *args, **kwargs):
        if isinstance(dst, str) and dst.startswith(".mcp-discard-"):
            archived = [p.read_bytes() for p in archive_root.glob("*.blob")]
            assert all(data in archived for data in originals.values())
            observed.append(src)
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(module.os, "rename", verify_archive_before_move)
    index_before = (root / ".git" / "index").read_bytes()
    receipt = module.discard_untracked_candidate_files(**params)
    assert receipt["discarded"] is True
    assert sorted(receipt["removed"]) == sorted(originals)
    assert len(observed) == count
    assert (root / ".git" / "index").read_bytes() == index_before
    assert module._git_bytes(root, ["rev-parse", "HEAD"]).decode().strip() == params["expected_head_sha"]
    assert module._git_bytes(root, ["status", "--porcelain=v1", "--untracked-files=all"]) == b""
    assert (root / "build").is_dir()
    assert not list((root / "build").rglob("*.py"))
    for record in receipt["files"]:
        assert (archive_root / (record["archive_id"] + ".blob")).read_bytes() == originals[record["path"]]
    assert (archive_root / (receipt["operation_id"] + ".blob")).is_file()
    completed_id = hashlib.sha256((receipt["operation_id"] + ":completed").encode()).hexdigest()
    assert (archive_root / (completed_id + ".blob")).is_file()


@pytest.mark.parametrize("fault", ["count", "total-bytes", "extra-file", "last-hash", "last-archive"])
def test_batch_generated_build_rejects_unproven_full_set(registry_fixture, monkeypatch, fault):
    from examples.mcp_server import candidate_file_discard as module

    root, originals, params = _setup_generated_build_batch(
        registry_fixture, monkeypatch, 17 if fault == "count" else 15,
    )
    if fault == "total-bytes":
        for item in params["files"]:
            item["expected_size"] = 2 * 1024 * 1024
    elif fault == "extra-file":
        (root / "unreviewed.txt").write_bytes(b"keep")
        originals["unreviewed.txt"] = b"keep"
    elif fault == "last-hash":
        params["files"][-1]["expected_sha256"] = "0" * 64
    elif fault == "last-archive":
        archive = module._archive
        calls = []

        def fail_last(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1 + len(params["files"]):
                raise CandidateCloneError("AUDIT_UNAVAILABLE", "injected final archive failure")
            return archive(*args, **kwargs)

        monkeypatch.setattr(module, "_archive", fail_last)
    with pytest.raises(CandidateCloneError) as error:
        module.discard_untracked_candidate_files(**params)
    if fault in {"count", "total-bytes"}:
        assert error.value.code == "INVALID_INPUT"
    elif fault == "last-archive":
        assert len(calls) == 16
        assert error.value.retryable is False
        assert error.value.details["removed"] == []
        assert error.value.details["outcome"] == "partial_or_unknown"
    for name, data in originals.items():
        assert (root / name).read_bytes() == data
    assert not list(root.rglob(".mcp-discard-*"))
    assert not (root / ".git" / "index.lock").exists()
    if fault != "last-archive":
        assert not list((params["journal_root"] / "candidate-file-archive").glob("*.blob"))


@pytest.mark.parametrize("failure", ["none", "response_lost", "before_archive", "after_unlink"])
def test_delivery_plan_receipt_only_after_unknown_outcome(registry_fixture, monkeypatch, failure):
    from examples.mcp_server import candidate_file_discard as module

    root, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    original = plan.read_bytes()
    archive = module._archive
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(args[1])
        if failure == "before_archive" and len(calls) == 2:
            raise TimeoutError("archive interrupted")
        if failure == "after_unlink" and len(calls) == 3:
            raise TimeoutError("completion receipt interrupted")
        archive(*args, **kwargs)
        if failure == "response_lost" and len(calls) == 3:
            raise TimeoutError("response lost after durable receipt")

    monkeypatch.setattr(module, "_archive", interrupted)
    if failure == "none":
        module.preserve_active_delivery_plan(**params)
    else:
        with pytest.raises(CandidateCloneError) as error:
            module.preserve_active_delivery_plan(**params)
        assert error.value.details["outcome"] == "partial_or_unknown"

    # Simulate a later invocation with no retained operation-local state.
    # A recreated original must not be removed by historical receipt reads.
    if failure in {"none", "response_lost"}:
        plan.write_bytes(original)
    archives = params["journal_root"] / "candidate-file-archive"
    before = {p.name: p.read_bytes() for p in archives.iterdir()}
    plan_before = plan.read_bytes() if plan.exists() else None

    def forbidden(*args, **kwargs):
        pytest.fail("receipt_only must not dispatch preservation or create evidence")

    monkeypatch.setattr(module, "_archive", forbidden)
    params["reference_guard"] = forbidden
    observed = module.preserve_active_delivery_plan(**params, receipt_only=True)
    assert observed["receipt_only"] is True
    assert observed["authorizes_mutation"] is False
    assert observed["retry_safe"] is False
    assert observed["historical_only"] is True
    assert observed["outcome"] == (
        "completed_receipt_observed" if failure in {"none", "response_lost"} else "partial_or_unknown"
    )
    assert observed["archive_verified"] is (failure != "before_archive")
    assert {p.name: p.read_bytes() for p in archives.iterdir()} == before
    assert (plan.read_bytes() if plan.exists() else None) == plan_before
    assert not (root / ".git" / "index.lock").exists()


@pytest.mark.parametrize("fault", ["record", "archive", "receipt", "symlink", "missing_record"])
def test_delivery_plan_receipt_only_rejects_untrusted_evidence(registry_fixture, monkeypatch, fault):
    from examples.mcp_server import candidate_file_discard as module

    _, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    receipt = module.preserve_active_delivery_plan(**params)
    archives = params["journal_root"] / "candidate-file-archive"
    record = archives / (receipt["operation_id"] + ".blob")
    data = archives / (receipt["archive_id"] + ".blob")
    completed = archives / (hashlib.sha256((receipt["operation_id"] + ":completed").encode()).hexdigest() + ".blob")
    if fault == "missing_record":
        record.unlink()
    elif fault == "symlink":
        data.unlink()
        data.symlink_to(record)
    else:
        {"record": record, "archive": data, "receipt": completed}[fault].write_bytes(b"tampered")
    with pytest.raises(CandidateCloneError) as error:
        module.preserve_active_delivery_plan(**params, receipt_only=True)
    assert error.value.code == "AUDIT_UNAVAILABLE"
    assert not plan.exists()


def test_delivery_plan_receipt_only_missing_is_not_replay_authority(registry_fixture, monkeypatch):
    from examples.mcp_server import candidate_file_discard as module

    _, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    result = module.preserve_active_delivery_plan(**params, receipt_only=True)
    assert result["outcome"] == "not_observed"
    assert result["retry_safe"] is False
    assert result["authorizes_mutation"] is False
    assert not (params["journal_root"] / "candidate-file-archive").exists()
    assert plan.read_bytes() == b"abandoned scratch\n"


def test_delivery_plan_receipt_only_survives_fresh_process(registry_fixture, monkeypatch):
    import json
    import sys

    from examples.mcp_server import candidate_file_discard as module

    _, plan, params = _delivery_plan_setup(registry_fixture, monkeypatch)
    receipt = module.preserve_active_delivery_plan(**params)
    # A new interpreter has no operation-local state or monkeypatches.
    # It must be able to read the old receipt without a candidate registry.
    payload = {key: value for key, value in params.items() if key != "reference_guard"}
    payload["config_dir"] = str(params["config_dir"] / "missing")
    payload["journal_root"] = str(params["journal_root"])
    script = """
import json
import sys
from pathlib import Path
from examples.mcp_server.candidate_file_discard import preserve_active_delivery_plan

params = json.loads(sys.stdin.read())
params["config_dir"] = Path(params["config_dir"])
params["journal_root"] = Path(params["journal_root"])

def forbidden():
    raise AssertionError("receipt observation dispatched a reference guard")

print(json.dumps(preserve_active_delivery_plan(**params, reference_guard=forbidden, receipt_only=True)))
"""
    observed = json.loads(subprocess.check_output(
        [sys.executable, "-c", script], input=json.dumps(payload).encode(), timeout=30,
    ))
    assert observed["operation_id"] == receipt["operation_id"]
    assert observed["outcome"] == "completed_receipt_observed"
    assert observed["authorizes_mutation"] is False
    assert not plan.exists()


@pytest.mark.parametrize("fault", ["none", "ack", "unknown-head", "same-base", "late-pr"])
def test_batch_delivery_pr_binds_ancestry_and_durable_archive(registry_fixture, monkeypatch, fault):
    import json

    from examples.mcp_server import candidate_file_discard as module

    root, first, second, params = _setup_batch(registry_fixture, monkeypatch)
    originals = {first: first.read_bytes(), second: second.read_bytes()}
    index = (root / ".git" / "index").read_bytes()
    contract = {
        "acknowledge": fault != "ack",
        "pull_number": 528,
        "head_sha": "f" * 40 if fault == "unknown-head" else params["expected_head_sha"],
        # The newer remote base is not yet materialized in this candidate.
        "base_sha": "c" * 40,
        "base_branch": params["expected_branch"] if fault == "same-base" else "master",
    }
    params["delivery_pr"] = contract
    calls = []

    def guard():
        calls.append(True)
        if fault == "late-pr" and len(calls) == 3:
            raise CandidateCloneError("WORKSPACE_CONTENDED", "remote PR changed")

    params["reference_guard"] = guard
    if fault == "none":
        receipt = module.discard_untracked_candidate_files(**params)
        assert receipt["delivery_pr"] == contract
        assert calls == [True, True, True]
        archive = params["journal_root"] / "candidate-file-archive"
        plan = json.loads((archive / (receipt["operation_id"] + ".blob")).read_bytes())
        assert plan["delivery_pr"] == contract
        for item in receipt["files"]:
            assert (archive / (item["archive_id"] + ".blob")).read_bytes() == originals[root / item["path"]]
        assert not first.exists() and not second.exists()
    else:
        with pytest.raises(CandidateCloneError) as error:
            module.discard_untracked_candidate_files(**params)
        for file, data in originals.items():
            assert file.read_bytes() == data
        if fault == "late-pr":
            assert error.value.details["outcome"] == "partial_or_unknown"
            assert error.value.details["removed"] == []
        else:
            assert not calls
            assert not (params["journal_root"] / "candidate-file-archive").exists()
    assert (root / ".git" / "index").read_bytes() == index
    assert module._git_bytes(root, ["rev-parse", "HEAD"]).decode().strip() == params["expected_head_sha"]
    assert not (root / ".git" / "index.lock").exists()
    assert not list(root.rglob(".mcp-discard-*"))
