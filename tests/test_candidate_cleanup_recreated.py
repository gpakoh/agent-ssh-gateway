"""Re-created candidates must not inherit an earlier incarnation's cleanup lease."""

from __future__ import annotations

import fcntl
import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from app.workspace.registry import reset_registry
from examples.mcp_server import candidate_clone as module
from examples.mcp_server.candidate_clone import CandidateCloneError, candidate_cleanup
from tests.test_candidate_clone import (
    _commit,
    _idle_guard,
    _mock_cleanup_remote_probe,
    prepare_candidate_clone,
)
from tests.test_candidate_clone import registry_fixture as registry_fixture


def _recreated(registry_fixture, monkeypatch):
    workspace, _source, config_dir, journal_root, base = registry_fixture
    branch = "candidate/recreated-cleanup"
    receipt = prepare_candidate_clone(
        "source-project", branch, base, config_dir=config_dir, journal_root=journal_root
    )
    root = workspace / ".mcp-candidate-clones" / receipt.project_id
    old_stat = root.stat()
    retired = workspace / "retired-incarnation"
    root.rename(retired)
    shutil.copytree(retired, root)
    head = _commit(root, "restored candidate")
    preserved = "archive/candidate-restored"
    tombstone = {
        "version": 1,
        "project_id": receipt.project_id,
        "source_project": "source-project",
        "branch": branch,
        "head": base,
        "preserved_ref": "archive/candidate-retired",
        "registry_root": f".mcp-candidate-clones/{receipt.project_id}",
        "phase": "complete",
        "root_dev": old_stat.st_dev,
        "root_ino": old_stat.st_ino,
    }
    path, _ = module._cleanup_tombstone_path(journal_root, receipt.project_id)
    module._write_cleanup_tombstone(path, tombstone)
    _mock_cleanup_remote_probe(
        monkeypatch, module, preserved_ref=preserved, head=head, delivery_branch=branch
    )
    args = (receipt.project_id, head, branch, "source-project", preserved)
    kwargs = dict(config_dir=config_dir, journal_root=journal_root, reference_guard=_idle_guard)
    return root, retired, path, tombstone, args, kwargs


def test_recreated_candidate_archives_completed_history_and_cleans_current_identity(
    registry_fixture, monkeypatch
):
    root, retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed and result.registry_removed
    assert not root.exists()
    assert retired.is_dir()
    current = json.loads(path.read_text())
    assert current["head"] == args[1]
    assert current["phase"] == "complete"
    history = path.with_name(current["previous_completed_tombstone"])
    assert json.loads(history.read_text()) == previous
    assert candidate_cleanup(*args, **kwargs).already_cleaned


@pytest.mark.parametrize(
    "blocker", ["dirty", "active", "dependency", "guard", "preservation", "registry", "identity"]
)
def test_recreated_candidate_still_enforces_current_guards_before_journal_mutation(
    registry_fixture, monkeypatch, blocker
):
    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    before = path.read_bytes()
    registry = kwargs["config_dir"] / "projects.yaml"
    registry_before = registry.read_bytes()
    if blocker == "dirty":
        (root / "uncommitted.txt").write_text("unfinished work")
    elif blocker == "active":
        (root / ".ai-bridge").mkdir()
        (root / ".ai-bridge" / "current-plan.md").write_text("still active")
    elif blocker == "dependency":
        monkeypatch.setattr(
            module, "_require_no_inbound_candidate_dependencies",
            lambda *_a: (_ for _ in ()).throw(CandidateCloneError("WORKSPACE_CONTENDED", "dependent")),
        )
    elif blocker == "guard":
        kwargs["reference_guard"] = lambda: (_ for _ in ()).throw(
            CandidateCloneError("WORKSPACE_CONTENDED", "open reference")
        )
    elif blocker == "preservation":
        monkeypatch.setattr(
            module, "_probe_remote_ref", lambda *_a: module.RemoteRefProbe(module.RemoteRefStatus.ABSENT)
        )
    elif blocker == "registry":
        data = yaml.safe_load(registry.read_text())
        data["projects"][args[0]]["type"] = "repository"
        registry.write_text(yaml.safe_dump(data, sort_keys=False))
        registry_before = registry.read_bytes()
        reset_registry()
    else:
        metadata_path = root / ".git" / "mcp-candidate-clone.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["source_project"] = "unrelated-source"
        metadata_path.write_text(json.dumps(metadata))

    with pytest.raises(CandidateCloneError):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir()
    assert path.read_bytes() == before
    assert registry.read_bytes() == registry_before
    assert not list(path.parent.glob(f"{path.stem}.completed-*.json"))


@pytest.mark.parametrize("phase", ["prepared", "registry_removed", "unknown"])
def test_recreated_candidate_never_replaces_an_unfinished_or_invalid_transaction(
    registry_fixture, monkeypatch, phase
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    previous["phase"] = phase
    module._write_cleanup_tombstone(path, previous)
    before = path.read_bytes()
    with pytest.raises(CandidateCloneError):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir() and path.read_bytes() == before


@pytest.mark.parametrize("field", ["project_id", "source_project", "branch", "registry_root"])
def test_recreated_candidate_refuses_foreign_completed_history(
    registry_fixture, monkeypatch, field
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    previous[field] = "foreign"
    module._write_cleanup_tombstone(path, previous)
    before = path.read_bytes()
    with pytest.raises(CandidateCloneError):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir() and path.read_bytes() == before


def test_recreated_candidate_rejects_same_directory_with_different_head(
    registry_fixture, monkeypatch
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    previous.update(root_dev=root.stat().st_dev, root_ino=root.stat().st_ino)
    module._write_cleanup_tombstone(path, previous)
    before = path.read_bytes()
    with pytest.raises(CandidateCloneError):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir() and path.read_bytes() == before


def test_recreated_candidate_resumes_after_registry_removal(
    registry_fixture, monkeypatch
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    real_remove = module.shutil.rmtree
    def fail_remove(target, *a, **kw):
        if Path(target) == root:
            raise OSError("interrupted cleanup")
        return real_remove(target, *a, **kw)
    monkeypatch.setattr(module.shutil, "rmtree", fail_remove)
    with pytest.raises(CandidateCloneError, match="removal did not complete"):
        candidate_cleanup(*args, **kwargs)
    interrupted = json.loads(path.read_text())
    assert interrupted["phase"] == "registry_removed"
    assert json.loads(path.with_name(interrupted["previous_completed_tombstone"]).read_text()) == previous
    monkeypatch.setattr(module.shutil, "rmtree", real_remove)
    result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed and not result.registry_removed
    assert not root.exists()


def test_recreated_candidate_resumes_after_rmtree_removed_git_metadata(
    registry_fixture, monkeypatch
):
    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    real_remove = module.shutil.rmtree

    def partially_remove(target, *a, **kw):
        if Path(target) == root:
            real_remove(root / ".git")
            raise OSError("interrupted after git metadata removal")
        return real_remove(target, *a, **kw)

    monkeypatch.setattr(module.shutil, "rmtree", partially_remove)
    with pytest.raises(CandidateCloneError, match="removal did not complete"):
        candidate_cleanup(*args, **kwargs)

    interrupted = json.loads(path.read_text())
    assert interrupted["phase"] == "registry_removed"
    assert root.is_dir() and not (root / ".git").exists()
    assert not module._registry_has_candidate(kwargs["config_dir"], args[0])

    monkeypatch.setattr(module.shutil, "rmtree", real_remove)
    result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed and not result.registry_removed
    assert not root.exists()
    assert json.loads(path.read_text())["phase"] == "complete"


def test_recreated_candidate_retry_after_history_saved_before_new_lease(
    registry_fixture, monkeypatch
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    original = module._write_cleanup_tombstone
    failed = False

    def interrupt(target, data):
        nonlocal failed
        if target == path and data.get("phase") == "prepared" and not failed:
            failed = True
            raise CandidateCloneError("TOOL_EXECUTION_FAILED", "interrupted before new lease")
        return original(target, data)

    monkeypatch.setattr(module, "_write_cleanup_tombstone", interrupt)
    with pytest.raises(CandidateCloneError, match="interrupted before new lease"):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir()
    assert json.loads(path.read_text()) == previous
    history = list(path.parent.glob(f"{path.stem}.completed-*.json"))
    assert len(history) == 1
    assert json.loads(history[0].read_text()) == previous
    assert candidate_cleanup(*args, **kwargs).directory_removed
    assert len(list(path.parent.glob(f"{path.stem}.completed-*.json"))) == 1


@pytest.mark.parametrize("unsafe", ["symlink", "conflicting_record"])
def test_recreated_candidate_history_must_be_safe_before_unregister(
    registry_fixture, monkeypatch, unsafe
):
    root, _retired, path, previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    digest = hashlib.sha256(json.dumps(previous, sort_keys=True).encode("utf-8")).hexdigest()
    history = path.with_name(f"{path.stem}.completed-{digest}.json")
    before = path.read_bytes()
    registry = kwargs["config_dir"] / "projects.yaml"
    registry_before = registry.read_bytes()
    if unsafe == "symlink":
        history.symlink_to(path)
    else:
        module._write_cleanup_tombstone(history, {"phase": "unrelated"})
    with pytest.raises(CandidateCloneError):
        candidate_cleanup(*args, **kwargs)
    assert root.is_dir()
    assert path.read_bytes() == before
    assert registry.read_bytes() == registry_before


def _verifier_fixture(root, tmp_path, monkeypatch):
    from examples.mcp_server import verifier_storage

    base = tmp_path / "verifier-cache"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    # Temporary test roots have a world-writable /tmp ancestor. The production
    # path must independently pass _trusted_base's private ancestry checks.
    monkeypatch.setattr(verifier_storage, "_trusted_base", lambda path: path.lstat().st_dev)
    verifier = Path(verifier_storage.verifier_project_root(str(root)))
    verifier.mkdir(mode=0o700)
    lock = verifier / ".sync.lock"
    lock.touch(mode=0o600)
    env = verifier / ".venv"
    env.mkdir(mode=0o700)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (env / "generated").write_text("rebuildable\n")
    return verifier, lock



@pytest.mark.parametrize("blocker", [
    "none", "no-observer", "archive-unknown", "archive-moved", "not-ancestor",
    "missing-object", "default-unknown", "default-unprotected", "graft",
    "replacement", "default-drift", "archive-reappears", "delivery-reappears",
    "guard", "busy", "candidate-reappears", "registry-reappears",
    "pending", "wrong-identity", "shallow", "shallow-positive", "late-managed-task",
])
def test_retired_preservation_only_reclaims_completed_cache(
    registry_fixture, monkeypatch, tmp_path, blocker,
):
    from tests.test_candidate_clone import _git

    workspace, source, config_dir, journal_root, base = registry_fixture
    branch = "candidate/retired-preservation"
    preserved = "archive/candidate-retired-preservation"
    prepared = prepare_candidate_clone(
        "source-project", branch, base, config_dir=config_dir, journal_root=journal_root,
    )
    root = workspace / ".mcp-candidate-clones" / prepared.project_id
    args = (prepared.project_id, base, branch, "source-project", preserved)
    kwargs = dict(config_dir=config_dir, journal_root=journal_root, reference_guard=_idle_guard)
    _mock_cleanup_remote_probe(monkeypatch, module, preserved_ref=preserved,
                               head=base, delivery_branch=branch)
    original = candidate_cleanup(*args, **kwargs)
    assert original.directory_removed
    path, _ = module._cleanup_tombstone_path(journal_root, prepared.project_id)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    lock_inode = lock.stat().st_ino
    new_head = _commit(source, "new default")
    state = {"archive": module.RemoteRefStatus.ABSENT, "delivery": module.RemoteRefStatus.ABSENT,
             "default": new_head}
    if blocker == "archive-unknown":
        state["archive"] = module.RemoteRefStatus.UNKNOWN
    elif blocker == "archive-moved":
        state["archive"] = module.RemoteRefStatus.FOUND
    elif blocker == "missing-object":
        state["default"] = "f" * 40
    elif blocker == "not-ancestor":
        _git(source, "checkout", "--orphan", "unrelated")
        state["default"] = _commit(source, "unrelated root")
    elif blocker in {"shallow", "shallow-positive"}:
        boundary = new_head if blocker == "shallow" else base
        (source / ".git" / "shallow").write_text(boundary + "\n")
        assert _git(source, "rev-parse", "--is-shallow-repository") == "true"
    elif blocker == "graft":
        (source / ".git" / "info" / "grafts").write_text(base + "\n")
    elif blocker == "replacement":
        _git(source, "replace", base, new_head)
    elif blocker == "pending":
        old = json.loads(path.read_text())
        old["phase"] = "registry_removed"
        module._write_cleanup_tombstone(path, old)
    elif blocker == "wrong-identity":
        old = json.loads(path.read_text())
        old["preserved_ref"] = "archive/candidate-other"
        module._write_cleanup_tombstone(path, old)

    task_root = tmp_path / "managed-state"
    task_root.mkdir()
    monkeypatch.setenv("MCP_AGENT_STATE_ROOT", str(task_root))

    def probe(_source, ref):
        if blocker == "late-managed-task" and ref == branch and calls:
            from examples.mcp_server.agent_paths import project_state_key
            task = task_root / project_state_key(prepared.project_id) / "tasks" / "late"
            task.mkdir(parents=True, exist_ok=True)
        status = state["archive"] if ref == preserved else state["delivery"]
        return module.RemoteRefProbe(status, new_head if status is module.RemoteRefStatus.FOUND else None)

    def default(_source):
        if blocker == "default-unknown":
            return module.RemoteDefaultHeadProbe(module.RemoteRefStatus.UNKNOWN)
        return module.RemoteDefaultHeadProbe(
            module.RemoteRefStatus.FOUND,
            "feature/not-protected" if blocker == "default-unprotected" else "master",
            state["default"],
        )

    monkeypatch.setattr(module, "_probe_remote_ref", probe)
    monkeypatch.setattr(module, "_probe_remote_default_head", default)
    evidence = []
    calls = []

    def guard():
        calls.append(True)
        assert evidence == [{"default_branch": "master", "default_head": new_head}]
        if blocker == "guard":
            raise CandidateCloneError("WORKSPACE_CONTENDED", "open reference")
        if blocker == "default-drift":
            state["default"] = _commit(source, "drift")
        elif blocker == "archive-reappears":
            state["archive"] = module.RemoteRefStatus.FOUND
        elif blocker == "delivery-reappears":
            state["delivery"] = module.RemoteRefStatus.FOUND
        elif blocker == "candidate-reappears":
            root.mkdir()
            (root / "keep").write_text("new incarnation")
        elif blocker == "registry-reappears":
            registry = config_dir / "projects.yaml"
            data = yaml.safe_load(registry.read_text())
            data["projects"][prepared.project_id] = {
                "root": f".mcp-candidate-clones/{prepared.project_id}", "type": "candidate-clone",
            }
            registry.write_text(yaml.safe_dump(data))
            reset_registry()

    kwargs["reference_guard"] = guard
    if blocker != "no-observer":
        kwargs["retired_preservation_observer"] = evidence.append
    before = path.read_bytes()
    if blocker in {"none", "shallow-positive"}:
        result = candidate_cleanup(*args, **kwargs)
        assert result.already_cleaned and not result.registry_removed and not result.directory_removed
        assert result.retired_preservation == evidence[0]
        assert result.as_dict()["retired_preservation"] == evidence[0]
        assert result.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
        assert result.verifier_cache_receipt_persisted is True
        assert not (verifier / ".venv").exists()
        current, previous = json.loads(path.read_text()), json.loads(before)
        assert {k: v for k, v in current.items() if k != "verifier_cache_cleanup"} == {
            k: v for k, v in previous.items() if k != "verifier_cache_cleanup"
        }
        assert current["preserved_ref"] == preserved
        assert calls == [True]
    else:
        with lock.open("rb") as holder:
            if blocker == "busy":
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(CandidateCloneError):
                candidate_cleanup(*args, **kwargs)
        assert path.read_bytes() == before
        assert (verifier / ".venv" / "generated").is_file()
        if blocker == "candidate-reappears":
            assert (root / "keep").read_text() == "new incarnation"
    assert lock.stat().st_ino == lock_inode


def test_retired_preservation_never_applies_to_present_source(registry_fixture, monkeypatch):
    workspace, _source, config_dir, journal_root, base = registry_fixture
    branch = "candidate/present-retired"
    preserved = "archive/candidate-present-retired"
    prepared = prepare_candidate_clone(
        "source-project", branch, base, config_dir=config_dir, journal_root=journal_root,
    )
    root = workspace / ".mcp-candidate-clones" / prepared.project_id
    _mock_cleanup_remote_probe(monkeypatch, module, preserved_ref=preserved,
                               head=base, delivery_branch=branch, preserved="absent")
    path, _ = module._cleanup_tombstone_path(journal_root, prepared.project_id)
    with pytest.raises(CandidateCloneError):
        candidate_cleanup(
            prepared.project_id, base, branch, "source-project", preserved,
            config_dir=config_dir, journal_root=journal_root, reference_guard=_idle_guard,
            retired_preservation_observer=lambda _: pytest.fail("not a terminal replay"),
        )
    assert root.is_dir()
    assert not path.exists()


def test_terminal_candidate_cleanup_reclaims_exact_verifier_after_delivery(
    registry_fixture, monkeypatch, tmp_path,
):
    root, retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    inode = lock.stat().st_ino
    result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed and result.registry_removed
    assert result.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
    assert result.verifier_cache_receipt_persisted is True
    assert json.loads(path.read_text())["verifier_cache_cleanup"] == result.verifier_cache_cleanup
    assert not (verifier / ".venv").exists()
    assert lock.stat().st_ino == inode
    assert retired.is_dir()
    retry = candidate_cleanup(*args, **kwargs)
    assert retry.already_cleaned
    assert retry.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 0}


def test_terminal_candidate_cleanup_refuses_active_verifier_before_source_mutation(
    registry_fixture, monkeypatch, tmp_path,
):
    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    before = path.read_bytes()
    registry = kwargs["config_dir"] / "projects.yaml"
    registry_before = registry.read_bytes()
    with lock.open("rb") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(CandidateCloneError) as error:
            candidate_cleanup(*args, **kwargs)
        assert error.value.code == "WORKSPACE_CONTENDED"
    assert root.is_dir()
    assert path.read_bytes() == before
    assert registry.read_bytes() == registry_before
    assert (verifier / ".venv" / "generated").is_file()


def test_terminal_cache_failure_does_not_invalidate_source_delivery_receipt(
    registry_fixture, monkeypatch, tmp_path,
):
    from examples.mcp_server import verifier_storage

    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, _lock = _verifier_fixture(root, tmp_path, monkeypatch)
    real_check = verifier_storage._require_no_mounts
    checks = 0
    with monkeypatch.context() as patch:
        def refuse_after_delivery(cache_root):
            nonlocal checks
            checks += 1
            if checks > 1:
                raise ValueError("mount observation unavailable")
            real_check(cache_root)

        patch.setattr(verifier_storage, "_require_no_mounts", refuse_after_delivery)
        result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed and result.registry_removed
    assert result.verifier_cache_cleanup == {"state": "deferred_unsafe", "removed_trees": 0}
    assert result.verifier_cache_receipt_persisted is True
    assert json.loads(path.read_text())["verifier_cache_cleanup"] == result.verifier_cache_cleanup
    assert (verifier / ".venv").is_dir()
    retry = candidate_cleanup(*args, **kwargs)
    assert retry.already_cleaned
    assert retry.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
    assert retry.verifier_cache_receipt_persisted is True
    assert json.loads(path.read_text())["verifier_cache_cleanup"] == retry.verifier_cache_cleanup
    assert not (verifier / ".venv").exists()


def test_terminal_first_use_lock_exists_before_guarded_source_transaction(
    registry_fixture, monkeypatch, tmp_path,
):
    from examples.mcp_server import verifier_storage

    root, _retired, _path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    base = tmp_path / "verifier-first-use"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    monkeypatch.setattr(verifier_storage, "_trusted_base", lambda path: path.lstat().st_dev)
    verifier = Path(verifier_storage.verifier_project_root(str(root)))
    lock = verifier / ".sync.lock"
    assert not verifier.exists()
    original = module._cleanup_candidate_locked
    identities = []

    def guarded_transaction(**kw):
        assert root.is_dir()
        identities.append(lock.stat().st_ino)
        with lock.open("rb") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return original(**kw)

    monkeypatch.setattr(module, "_cleanup_candidate_locked", guarded_transaction)
    result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed
    assert not root.exists()
    assert identities == [lock.stat().st_ino]
    assert result.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 0}


def test_terminal_cache_pending_survives_interrupted_reclaim(registry_fixture, monkeypatch, tmp_path):
    from examples.mcp_server import verifier_storage

    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    inode = lock.stat().st_ino

    def interrupt(self, candidate_root):
        assert not candidate_root.exists()
        record = json.loads(path.read_text())
        assert record["phase"] == "complete"
        assert record["verifier_cache_cleanup"] == {"state": "pending", "removed_trees": 0}
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(verifier_storage.VerifierCacheLease, "reclaim", interrupt)
        with pytest.raises(SystemExit):
            candidate_cleanup(*args, **kwargs)
    assert (verifier / ".venv").is_dir()
    assert not root.exists()
    retry = candidate_cleanup(*args, **kwargs)
    assert retry.already_cleaned and retry.verifier_cache_receipt_persisted
    assert retry.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
    assert json.loads(path.read_text())["verifier_cache_cleanup"] == retry.verifier_cache_cleanup
    assert lock.stat().st_ino == inode


@pytest.mark.parametrize("fail_stage", ["pending", "outcome"])
def test_terminal_cache_journal_failure_preserves_source_receipt(
    registry_fixture, monkeypatch, tmp_path, fail_stage,
):
    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    inode = lock.stat().st_ino
    original = module._write_cleanup_tombstone

    # A legacy complete record has no cache observation. Its first retry
    # must save pending before reclaim; simulate failure of that write.
    first = candidate_cleanup(*args, **kwargs)
    assert first.directory_removed
    record = json.loads(path.read_text())
    record.pop("verifier_cache_cleanup")
    original(path, record)
    (verifier / ".venv").mkdir()
    (verifier / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")

    def refuse(target, data):
        status = data.get("verifier_cache_cleanup", {}).get("state")
        if target == path and status == ("pending" if fail_stage == "pending" else "reclaimed"):
            raise CandidateCloneError("TOOL_EXECUTION_FAILED", "journal unavailable")
        return original(target, data)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_write_cleanup_tombstone", refuse)
        result = candidate_cleanup(*args, **kwargs)
    assert result.already_cleaned
    assert result.verifier_cache_receipt_persisted is False
    current = json.loads(path.read_text())
    assert current["phase"] == "complete"
    assert current["head"] == args[1]
    if fail_stage == "pending":
        assert result.verifier_cache_cleanup == {"state": "deferred_journal", "removed_trees": 0}
        assert (verifier / ".venv").is_dir()
        assert "verifier_cache_cleanup" not in current
    else:
        assert result.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
        assert not (verifier / ".venv").exists()
        assert current["verifier_cache_cleanup"]["state"] == "pending"
    retry = candidate_cleanup(*args, **kwargs)
    assert retry.already_cleaned and retry.verifier_cache_receipt_persisted
    assert retry.verifier_cache_cleanup["state"] == "reclaimed"
    assert not (verifier / ".venv").exists()
    assert lock.stat().st_ino == inode


def test_terminal_cache_retry_requires_fresh_reference_guard(
    registry_fixture, monkeypatch, tmp_path,
):
    from examples.mcp_server import verifier_retention, verifier_storage

    monkeypatch.delenv("MCP_RUNTIME_PROJECTS_PATH", raising=False)
    monkeypatch.delenv("MCP_SUPERVISOR_JOURNAL_ROOT", raising=False)
    monkeypatch.setattr(verifier_retention, "_trusted_base", lambda path: path.lstat().st_dev)
    root, _retired, path, _previous, args, kwargs = _recreated(registry_fixture, monkeypatch)
    verifier, lock = _verifier_fixture(root, tmp_path, monkeypatch)
    inode = lock.stat().st_ino
    with monkeypatch.context() as patch:
        patch.setattr(
            verifier_storage.VerifierCacheLease, "reclaim",
            lambda self, candidate_root: {"state": "deferred_unsafe", "removed_trees": 0},
        )
        result = candidate_cleanup(*args, **kwargs)
    assert result.directory_removed
    before = path.read_bytes()
    inventory_kwargs = {
        "config_dir": kwargs["config_dir"], "journal_root": kwargs["journal_root"],
        "source_project": args[3],
    }
    observed = verifier_retention.inventory_verifier_retention(**inventory_kwargs)
    assert observed["scan_complete"] and not observed["deletion_authorized"]
    row, = observed["review_candidates"]
    assert row["tombstone_id"] == result.tombstone_id
    replay = {key: value for key, value in row.items()
              if key not in {"tombstone_id", "generated_tree_count"}}
    denied = []

    def refuse():
        denied.append(True)
        raise CandidateCloneError("WORKSPACE_CONTENDED", "new protected reference or audit unavailable")

    with pytest.raises(CandidateCloneError, match="new protected reference"):
        candidate_cleanup(**replay, **{**kwargs, "reference_guard": refuse})
    assert denied == [True]
    assert path.read_bytes() == before
    assert (verifier / ".venv" / "generated").is_file()
    assert lock.stat().st_ino == inode
    allowed = []
    retry = candidate_cleanup(**replay, **{**kwargs, "reference_guard": lambda: allowed.append(True)})
    assert allowed == [True]
    assert retry.already_cleaned and retry.verifier_cache_receipt_persisted
    assert retry.verifier_cache_cleanup == {"state": "reclaimed", "removed_trees": 1}
    assert not (verifier / ".venv").exists()
    assert lock.stat().st_ino == inode
    final = verifier_retention.inventory_verifier_retention(**inventory_kwargs)
    assert final["scan_complete"] and not final["review_candidates"]
    assert final["counts"] == {"no_generated_trees_observed": 1}
