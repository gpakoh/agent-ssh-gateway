from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest

from app.workspace.registry import reset_registry
from examples.mcp_server import candidate_clone as module
from examples.mcp_server.candidate_clone import (
    CandidateCloneError,
    adopt_candidate_lineage,
    reconcile_candidate_lineage,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def lineage_fixture(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source"
    base = _init_repo(source)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "projects.yaml").write_text(
        "version: 1\n"
        f"registry_root: {workspace}\n\n"
        "projects:\n"
        "  source-project:\n"
        "    root: source\n"
        "    type: repository\n"
        "    description: source project\n"
        "    tags: [source]\n",
        encoding="utf-8",
    )
    journal_root = tmp_path / "journals"
    reset_registry()
    try:
        yield workspace, source, config_dir, journal_root, base
    finally:
        reset_registry()


def _legacy_clone(workspace: Path, source: Path, project_id: str, branch: str) -> Path:
    candidates = workspace / ".mcp-candidate-clones"
    candidates.mkdir(parents=True, exist_ok=True)
    candidate = candidates / project_id
    _git(candidates, "clone", "-q", str(source), str(candidate))
    _git(candidate, "config", "user.name", "Test")
    _git(candidate, "config", "user.email", "test@example.invalid")
    _git(candidate, "branch", "-M", branch)
    return candidate


def _same_repo_identity(monkeypatch: pytest.MonkeyPatch, source: Path, candidate: Path) -> None:
    trusted = "https://trusted.invalid/gpakoh/agent-ssh-gateway.git"

    def resolve(root: Path) -> tuple[str, str, str]:
        resolved = root.resolve()
        assert resolved in {source.resolve(), candidate.resolve()}
        return "fixture-user", trusted, "unused-test-token"

    monkeypatch.setattr(module, "_resolve_trusted_remote", resolve)


def _idle_guard() -> None:
    return None


def test_adopt_candidate_lineage_records_current_facts_without_inventing_history(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    project_id = "candidate-legacy-adopt"
    branch = "fix/legacy-adopt"
    candidate = _legacy_clone(workspace, source, project_id, branch)
    _same_repo_identity(monkeypatch, source, candidate)
    registry_before = (config_dir / "projects.yaml").read_bytes()

    adopted = adopt_candidate_lineage(
        project_id,
        base,
        branch,
        "source-project",
        config_dir=config_dir,
        journal_root=journal_root,
        reference_guard=_idle_guard,
    )

    assert adopted.already_adopted is False
    assert adopted.lineage_reconstructed is True
    assert _git(candidate, "rev-parse", "HEAD") == base
    assert _git(candidate, "rev-parse", "--abbrev-ref", "HEAD") == branch
    metadata = json.loads((candidate / ".git" / "mcp-candidate-clone.json").read_text())
    assert metadata == {
        "version": 2,
        "project_id": project_id,
        "source_project": "source-project",
        "branch": branch,
        "head": base,
        "root": f".mcp-candidate-clones/{project_id}",
        "lineage_reconstructed": True,
        "historical_provenance": {"kind": "unknown", "base_ref": None, "base_sha": None},
    }
    assert (config_dir / "projects.yaml").read_bytes() == registry_before

    repeated = adopt_candidate_lineage(
        project_id,
        base,
        branch,
        "source-project",
        config_dir=config_dir,
        journal_root=journal_root,
        reference_guard=_idle_guard,
    )
    assert repeated.already_adopted is True
    assert (config_dir / "projects.yaml").read_bytes() == registry_before


def test_adopt_candidate_lineage_rejects_wrong_head_and_dirty_candidate(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    project_id = "candidate-legacy-adopt-guard"
    branch = "fix/legacy-adopt-guard"
    candidate = _legacy_clone(workspace, source, project_id, branch)
    _same_repo_identity(monkeypatch, source, candidate)

    with pytest.raises(CandidateCloneError) as wrong_head:
        adopt_candidate_lineage(
            project_id,
            "f" * 40,
            branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert wrong_head.value.code == "WORKSPACE_CONTENDED"
    assert not (candidate / ".git" / "mcp-candidate-clone.json").exists()

    (candidate / "dirty.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(CandidateCloneError) as dirty:
        adopt_candidate_lineage(
            project_id,
            base,
            branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert dirty.value.code == "WORKSPACE_CONTENDED"
    assert not (candidate / ".git" / "mcp-candidate-clone.json").exists()


@pytest.mark.parametrize("damage", [
    "none", "wrong_origin", "wrong_registry", "missing_delivery",
    "foreign_remote", "dirty", "extra_ref", "ignored", "unreachable", "moved_during_proof",
])
def test_adopt_delivered_managed_bundle_without_creation_record(
    lineage_fixture, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    from examples.mcp_server.agent_paths import managed_source_bundle_path
    from examples.mcp_server.agent_sources import ManagedSourceBundleError

    workspace, source, config_dir, journal_root, base = lineage_fixture
    branch = "fix/managed-bundle"
    project = "source-project"
    project_id = module._project_id(project, branch, base)
    monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", str(workspace.parent / "bundles"))
    bundle = Path(managed_source_bundle_path(project, base))
    bundle.parent.mkdir(parents=True)
    _git(source, "bundle", "create", str(bundle), "--all")
    candidate = _legacy_clone(workspace, bundle, project_id, branch)
    (candidate / "README.md").write_text("delivered change\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-qm", "delivered")
    head = _git(candidate, "rev-parse", "HEAD")
    registry = config_dir / "projects.yaml"
    registry.write_text(
        registry.read_text(encoding="utf-8")
        + f"  {project_id}:\n"
        + f"    root: .mcp-candidate-clones/{project_id}\n"
        + ("    type: git-source\n" if damage == "wrong_registry" else "    type: candidate-clone\n"),
        encoding="utf-8",
    )
    reset_registry()

    def resolve(root: Path) -> tuple[str, str, str]:
        if root == source:
            return "fixture-user", "https://trusted.invalid/source.git", "unused"
        if damage == "foreign_remote":
            return "fixture-user", "https://trusted.invalid/foreign.git", "unused"
        raise ManagedSourceBundleError("not a remote repository")

    monkeypatch.setattr(module, "_resolve_trusted_remote", resolve)
    if damage == "wrong_origin":
        _git(candidate, "remote", "set-url", "origin", str(bundle) + ".other")
    elif damage == "dirty":
        (candidate / "README.md").write_text("uncommitted", encoding="utf-8")
    elif damage == "extra_ref":
        _git(candidate, "branch", "keep-local")
    elif damage == "ignored":
        (candidate / ".git" / "info" / "exclude").write_text("local.tmp\n")
        (candidate / "local.tmp").write_text("preserve")
    elif damage == "unreachable":
        (candidate / "README.md").write_text("not delivered", encoding="utf-8")
        _git(candidate, "add", "README.md")
        _git(candidate, "commit", "-qm", "local only")
        _git(candidate, "reset", "--hard", head)

    observed = []

    def delivery() -> None:
        observed.append(head)
        if damage == "missing_delivery":
            raise CandidateCloneError("CHECK_FAILED", "no exact delivered PR")
        if damage == "moved_during_proof":
            _git(candidate, "checkout", "--detach", head)

    args = dict(
        config_dir=config_dir, journal_root=journal_root,
        reference_guard=_idle_guard, bundle_delivery_guard=delivery,
    )
    metadata_path = candidate / ".git" / "mcp-candidate-clone.json"
    before = registry.read_bytes()
    if damage != "none":
        with pytest.raises(CandidateCloneError):
            adopt_candidate_lineage(project_id, head, branch, project, **args)
        assert not metadata_path.exists()
    else:
        first = adopt_candidate_lineage(project_id, head, branch, project, **args)
        assert first.lineage_reconstructed and not first.already_adopted
        metadata = json.loads(metadata_path.read_text())
        assert metadata["historical_provenance"] == {
            "kind": "unknown", "base_ref": None, "base_sha": None,
        }
        assert metadata["recovery_mode"] == "delivered_managed_bundle"
        repeated = adopt_candidate_lineage(project_id, head, branch, project, **args)
        assert repeated.already_adopted
        assert observed == [head, head]
        _git(candidate, "branch", "new-local")
        monkeypatch.setenv("MCP_VERIFIER_ROOT", str(workspace.parent / "absent-verifier"))
        cleanup_args = dict(
            config_dir=config_dir, journal_root=journal_root,
            reference_guard=_idle_guard, delivery_guard=delivery,
        )
        with pytest.raises(CandidateCloneError):
            module.candidate_cleanup(project_id, head, branch, project, None, **cleanup_args)
        assert registry.read_bytes() == before
        assert candidate.exists()
        _git(candidate, "branch", "-D", "new-local")
        result = module.candidate_cleanup(project_id, head, branch, project, None, **cleanup_args)
        assert result.registry_removed and result.directory_removed
        assert not candidate.exists()
        assert not module._registry_has_candidate(config_dir, project_id)
        assert bundle.is_file() and source.is_dir()
        return
    assert registry.read_bytes() == before
    assert _git(candidate, "rev-parse", "HEAD") == head


def test_abort_legacy_prepared_cleanup_archives_only_journal(
    lineage_fixture,
) -> None:
    workspace, _source, config_dir, journal_root, head = lineage_fixture
    project_id = "legacy-git-source"
    branch = "fix/legacy-git-source"
    legacy_root = f".candidates/{project_id}"
    legacy = workspace / legacy_root
    legacy.mkdir(parents=True)
    marker = legacy / "unmodified.txt"
    marker.write_text("preserve me", encoding="utf-8")
    registry = config_dir / "projects.yaml"
    registry.write_text(
        registry.read_text(encoding="utf-8")
        + f"  {project_id}:\n"
        + f"    root: {legacy_root}\n"
        + "    type: git-source\n",
        encoding="utf-8",
    )
    before = registry.read_bytes()
    path, _ = module._cleanup_tombstone_path(journal_root, project_id)
    module._write_cleanup_tombstone(path, {
        "version": 1, "project_id": project_id, "source_project": "source-project",
        "branch": branch, "head": head, "preserved_ref": None,
        "registry_root": f".mcp-candidate-clones/{project_id}", "phase": "prepared",
    })
    kwargs = dict(
        project_id=project_id, expected_head_sha=head, expected_branch=branch,
        expected_source_project="source-project", expected_legacy_root=legacy_root,
        config_dir=config_dir, journal_root=journal_root,
    )
    preview = module.abort_legacy_prepared_cleanup(**kwargs)
    assert preview["outcome"] == "eligible"
    assert preview["journal_removed"] is False
    assert path.exists()

    with pytest.raises(CandidateCloneError) as no_lease:
        module.abort_legacy_prepared_cleanup(
            **kwargs, apply=True, reason="Operator approved exact journal recovery",
            reference_guard=lambda: None,
        )
    assert no_lease.value.code == "INVALID_INPUT"
    assert path.exists()

    with pytest.raises(CandidateCloneError) as stale:
        module.abort_legacy_prepared_cleanup(
            **kwargs, apply=True, expected_tombstone_sha256="0" * 64,
            reason="Operator approved exact journal recovery",
            reference_guard=lambda: None,
        )
    assert stale.value.code == "WORKSPACE_CONTENDED"
    assert path.exists()

    def audit_unavailable() -> None:
        raise CandidateCloneError("AUDIT_UNAVAILABLE", "audit is unavailable")

    with pytest.raises(CandidateCloneError) as no_audit:
        module.abort_legacy_prepared_cleanup(
            **kwargs, apply=True,
            expected_tombstone_sha256=preview["tombstone_sha256"],
            reason="Operator approved exact journal recovery",
            reference_guard=audit_unavailable,
        )
    assert no_audit.value.code == "AUDIT_UNAVAILABLE"
    assert path.exists()

    finished = module.abort_legacy_prepared_cleanup(
        **kwargs, apply=True,
        expected_tombstone_sha256=preview["tombstone_sha256"],
        reason="Operator approved exact journal recovery",
        reference_guard=lambda: None,
    )
    assert finished["outcome"] == "archived"
    assert finished["journal_removed"] is True
    assert not path.exists()
    assert len(list(path.parent.glob(f"{path.stem}.legacy-aborted-*.json"))) == 1
    assert registry.read_bytes() == before
    assert marker.read_text(encoding="utf-8") == "preserve me"

    # A lost response after archival must be independently reconcilable by an
    # exact prior lease, without another mutation, registry change or cleanup.
    archive = path.parent / finished["archive_name"]
    archive_before = archive.read_bytes()
    verified = module.abort_legacy_prepared_cleanup(
        **kwargs, expected_tombstone_sha256=preview["tombstone_sha256"],
    )
    assert verified["outcome"] == "archived_verified"
    assert verified["active_journal_present"] is False
    assert verified["archive_name"] == archive.name
    assert verified["journal_removed"] is True
    assert verified["registry_mutated"] is False
    assert verified["legacy_files_mutated"] is False
    assert archive.read_bytes() == archive_before
    assert registry.read_bytes() == before
    assert marker.read_text(encoding="utf-8") == "preserve me"

    with pytest.raises(CandidateCloneError) as unleased:
        module.abort_legacy_prepared_cleanup(**kwargs)
    assert unleased.value.code == "PROJECT_NOT_FOUND"
    with pytest.raises(CandidateCloneError) as bad_lease:
        module.abort_legacy_prepared_cleanup(**kwargs, expected_tombstone_sha256="not-a-sha")
    assert bad_lease.value.code == "INVALID_INPUT"
    with pytest.raises(CandidateCloneError) as bad_type:
        module.abort_legacy_prepared_cleanup(**kwargs, expected_tombstone_sha256=17)
    assert bad_type.value.code == "INVALID_INPUT"
    with pytest.raises(CandidateCloneError) as repeat_apply:
        module.abort_legacy_prepared_cleanup(
            **kwargs, apply=True,
            expected_tombstone_sha256=preview["tombstone_sha256"],
            reason="Do not run archive mutation twice",
            reference_guard=lambda: None,
        )
    assert repeat_apply.value.code == "PROJECT_NOT_FOUND"
    with pytest.raises(CandidateCloneError) as wrong_lease:
        module.abort_legacy_prepared_cleanup(
            **kwargs, expected_tombstone_sha256="0" * 64,
        )
    assert wrong_lease.value.code == "WORKSPACE_CONTENDED"

    # Ambiguous duplicate archives, corrupted bytes and a symlink may not
    # masquerade as authenticated evidence of successful journal recovery.
    duplicate = archive.with_name(
        f"{path.stem}.legacy-aborted-{preview['tombstone_sha256'][:12]}-"
        + "a" * 20 + ".json"
    )
    duplicate.write_bytes(archive_before)
    with pytest.raises(CandidateCloneError) as duplicates:
        module.abort_legacy_prepared_cleanup(
            **kwargs, expected_tombstone_sha256=preview["tombstone_sha256"],
        )
    assert duplicates.value.code == "WORKSPACE_CONTENDED"
    duplicate.unlink()
    archive.write_bytes(archive_before + b" ")
    with pytest.raises(CandidateCloneError) as changed:
        module.abort_legacy_prepared_cleanup(
            **kwargs, expected_tombstone_sha256=preview["tombstone_sha256"],
        )
    assert changed.value.code == "WORKSPACE_CONTENDED"
    archive.unlink()
    archive.symlink_to(marker)
    with pytest.raises(CandidateCloneError) as symlink:
        module.abort_legacy_prepared_cleanup(
            **kwargs, expected_tombstone_sha256=preview["tombstone_sha256"],
        )
    assert symlink.value.code == "WORKSPACE_CONTENDED"
    assert marker.read_text(encoding="utf-8") == "preserve me"


def test_abort_legacy_prepared_cleanup_rejects_other_phase_and_managed_registry(
    lineage_fixture,
) -> None:
    workspace, _source, config_dir, journal_root, head = lineage_fixture
    project_id = "legacy-fail-closed"
    branch = "fix/legacy-fail-closed"
    legacy_root = f".candidates/{project_id}"
    (workspace / legacy_root).mkdir(parents=True)
    registry = config_dir / "projects.yaml"
    registry.write_text(
        registry.read_text(encoding="utf-8")
        + f"  {project_id}:\n"
        + f"    root: {legacy_root}\n"
        + "    type: git-source\n",
        encoding="utf-8",
    )
    path, _ = module._cleanup_tombstone_path(journal_root, project_id)
    record = {
        "version": 1, "project_id": project_id, "source_project": "source-project",
        "branch": branch, "head": head, "preserved_ref": None,
        "registry_root": f".mcp-candidate-clones/{project_id}",
        "phase": "registry_removed",
    }
    module._write_cleanup_tombstone(path, record)
    kwargs = dict(
        project_id=project_id, expected_head_sha=head, expected_branch=branch,
        expected_source_project="source-project", expected_legacy_root=legacy_root,
        config_dir=config_dir, journal_root=journal_root,
    )
    with pytest.raises(CandidateCloneError) as partial:
        module.abort_legacy_prepared_cleanup(**kwargs)
    assert partial.value.code == "WORKSPACE_CONTENDED"
    assert path.exists()

    record["phase"] = "prepared"
    module._write_cleanup_tombstone(path, record)
    registry.write_text(
        registry.read_text(encoding="utf-8").replace(
            "type: git-source", "type: candidate-clone",
        ),
        encoding="utf-8",
    )
    with pytest.raises(CandidateCloneError) as wrong_owner:
        module.abort_legacy_prepared_cleanup(**kwargs)
    assert wrong_owner.value.code == "WORKSPACE_CONTENDED"
    assert path.exists()


def test_adopt_candidate_lineage_refuses_existing_cleanup_transaction(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    project_id = "candidate-legacy-adopt-cleanup-race"
    branch = "fix/legacy-adopt-cleanup-race"
    candidate = _legacy_clone(workspace, source, project_id, branch)
    _same_repo_identity(monkeypatch, source, candidate)
    tombstone_path, _ = module._cleanup_tombstone_path(journal_root, project_id)
    module._write_cleanup_tombstone(
        tombstone_path,
        {"version": 2, "phase": "prepared", "project_id": project_id},
    )

    with pytest.raises(CandidateCloneError) as caught:
        adopt_candidate_lineage(
            project_id,
            base,
            branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert caught.value.code == "WORKSPACE_CONTENDED"
    assert caught.value.details == {
        "project_id": project_id,
        "recovery_action": "resume_candidate_cleanup",
    }
    assert not (candidate / ".git" / "mcp-candidate-clone.json").exists()


def _stale_v1_metadata(
    candidate: Path, *,
    project_id: str, source_project: str, branch: str, base_sha: str, head: str,
    extra: dict | None = None,
) -> Path:
    path = candidate / ".git" / "mcp-candidate-clone.json"
    record = {
        "version": 1,
        "project_id": project_id,
        "source_project": source_project,
        "branch": branch,
        "base_ref": branch,
        "base_sha": base_sha,
        "head": head,
        "root": f".mcp-candidate-clones/{project_id}",
    }
    if extra:
        record.update(extra)
    path.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _reconcile_ready_candidate(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
    *,
    extra: dict | None = None,
):
    workspace, source, config_dir, journal_root, base = lineage_fixture
    old_branch = "quart-pin-ollama-0.40.25-rc0"
    project_id = module._project_id("source-project", old_branch, base)
    new_branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, new_branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    meta = _stale_v1_metadata(
        candidate,
        project_id=project_id,
        source_project="source-project",
        branch=old_branch,
        base_sha=base,
        head=base,
        extra=extra,
    )
    _same_repo_identity(monkeypatch, source, candidate)
    return workspace, source, config_dir, journal_root, base, old_branch, project_id, new_branch, candidate, head, meta


def test_adopt_candidate_lineage_refuses_conflicting_v1_metadata_with_safe_details(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    project_id = module._project_id("source-project", "quart-pin-ollama-0.40.25-rc0", base)
    branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    meta = _stale_v1_metadata(
        candidate,
        project_id=project_id,
        source_project="source-project",
        branch="quart-pin-ollama-0.40.25-rc0",
        base_sha=base,
        head=base,
    )
    before = meta.read_bytes()
    _same_repo_identity(monkeypatch, source, candidate)

    with pytest.raises(CandidateCloneError) as exc:
        adopt_candidate_lineage(
            project_id,
            head,
            branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert exc.value.details["conflicting_metadata_keys"] == ["branch", "head"]
    assert exc.value.details["metadata_version"] == 1
    assert exc.value.details["recovery_action"] == "candidate_reconcile_lineage"
    assert "base_sha" not in str(exc.value.details)
    assert str(candidate) not in str(exc.value.details)
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_repairs_stale_branch_head_and_preserves_old_v1(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    old_branch = "quart-pin-ollama-0.40.25-rc0"
    project_id = module._project_id("source-project", old_branch, base)
    new_branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, new_branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    old = _stale_v1_metadata(
        candidate,
        project_id=project_id,
        source_project="source-project",
        branch=old_branch,
        base_sha=base,
        head=base,
    ).read_text(encoding="utf-8")
    _same_repo_identity(monkeypatch, source, candidate)

    receipt = reconcile_candidate_lineage(
        project_id,
        head,
        new_branch,
        "source-project",
        config_dir=config_dir,
        journal_root=journal_root,
        reference_guard=_idle_guard,
    )

    assert receipt.already_reconciled is False
    assert receipt.reconciled_from_metadata_version == 1
    assert receipt.conflicting_metadata_keys == ("branch", "head")
    metadata = json.loads((candidate / ".git" / "mcp-candidate-clone.json").read_text())
    assert metadata["version"] == 2
    assert metadata["project_id"] == project_id
    assert metadata["source_project"] == "source-project"
    assert metadata["branch"] == new_branch
    assert metadata["head"] == head
    assert metadata["root"] == f".mcp-candidate-clones/{project_id}"
    assert metadata["lineage_reconstructed"] is True
    assert metadata["historical_provenance"] == {"kind": "unknown", "base_ref": None, "base_sha": None}
    assert metadata["reconciled_conflicting_keys"] == ["branch", "head"]
    assert metadata["reconciled_creation_metadata"] == json.loads(old)
    assert "base_sha" not in {k for k in metadata if k != "reconciled_creation_metadata"}

    with pytest.raises(CandidateCloneError) as repeated:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert repeated.value.code == "WORKSPACE_CONTENDED"
    assert repeated.value.details["metadata_version"] == 2


@pytest.mark.parametrize("field,value", [
    ("project_id", "candidate-other"),
    ("source_project", "other-source"),
    ("root", ".mcp-candidate-clones/other"),
])
def test_reconcile_candidate_lineage_rejects_immutable_identity_conflicts(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    old_branch = "quart-pin-ollama-0.40.25-rc0"
    project_id = module._project_id("source-project", old_branch, base)
    new_branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, new_branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    record = {
        "version": 1,
        "project_id": project_id,
        "source_project": "source-project",
        "branch": old_branch,
        "base_ref": old_branch,
        "base_sha": base,
        "head": base,
        "root": f".mcp-candidate-clones/{project_id}",
    }
    record[field] = value
    meta = candidate / ".git" / "mcp-candidate-clone.json"
    meta.write_text(json.dumps(record), encoding="utf-8")
    before = meta.read_bytes()
    _same_repo_identity(monkeypatch, source, candidate)

    with pytest.raises(CandidateCloneError) as exc:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert field in exc.value.details["conflicting_metadata_keys"]
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_rejects_bad_base_binding_and_tombstone(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    old_branch = "quart-pin-ollama-0.40.25-rc0"
    project_id = module._project_id("source-project", old_branch, base)
    new_branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, new_branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    meta = _stale_v1_metadata(
        candidate,
        project_id=project_id,
        source_project="source-project",
        branch=old_branch,
        base_sha="0" * 40,
        head=base,
    )
    before = meta.read_bytes()
    _same_repo_identity(monkeypatch, source, candidate)

    with pytest.raises(CandidateCloneError) as bad:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert bad.value.code == "WORKSPACE_CONTENDED"
    assert meta.read_bytes() == before

    # restore valid record then block by tombstone
    _stale_v1_metadata(candidate, project_id=project_id, source_project="source-project", branch=old_branch, base_sha=base, head=base)
    tombstone, _ = module._cleanup_tombstone_path(journal_root, project_id)
    tombstone.parent.mkdir(parents=True, exist_ok=True)
    tombstone.write_text('{"phase":"prepared"}', encoding="utf-8")
    with pytest.raises(CandidateCloneError) as blocked:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert blocked.value.code == "WORKSPACE_CONTENDED"
    assert blocked.value.details["recovery_action"] == "resume_candidate_cleanup"


def test_reconcile_candidate_lineage_rejects_dirty_and_v2_non_reconstructed(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, source, config_dir, journal_root, base = lineage_fixture
    old_branch = "quart-pin-ollama-0.40.25-rc0"
    project_id = module._project_id("source-project", old_branch, base)
    new_branch = "refactor/shared-rag-librarians-20261220"
    candidate = _legacy_clone(workspace, source, project_id, new_branch)
    (candidate / "README.md").write_text("moved\n", encoding="utf-8")
    _git(candidate, "add", "README.md")
    _git(candidate, "commit", "-q", "-m", "moved")
    head = _git(candidate, "rev-parse", "HEAD")
    _stale_v1_metadata(candidate, project_id=project_id, source_project="source-project", branch=old_branch, base_sha=base, head=base)
    _same_repo_identity(monkeypatch, source, candidate)
    (candidate / "dirty.txt").write_text("dirty\n", encoding="utf-8")

    with pytest.raises(CandidateCloneError) as dirty:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert dirty.value.code == "WORKSPACE_CONTENDED"

    (candidate / "dirty.txt").unlink()
    meta = candidate / ".git" / "mcp-candidate-clone.json"
    meta.write_text(json.dumps({
        "version": 2,
        "project_id": project_id,
        "source_project": "source-project",
        "branch": new_branch,
        "head": head,
        "root": f".mcp-candidate-clones/{project_id}",
        "lineage_reconstructed": False,
        "historical_provenance": {"kind": "unknown", "base_ref": None, "base_sha": None},
    }), encoding="utf-8")
    before = meta.read_bytes()
    with pytest.raises(CandidateCloneError) as v2:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )
    assert v2.value.code == "WORKSPACE_CONTENDED"
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_preserves_complete_v1_metadata_with_extension_fields(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra = {
        "base_ref": "",
        "created_by": "operator@example.invalid",
        "optional_notes": None,
        "extended": {
            "flags": [True, False, 0, 2.5],
            "tags": ["legacy", "branch-reuse", "юникод"],
            "nested": {"reason": "intentional reuse", "count": 7},
        },
        "empty_list": [],
    }
    (
        workspace, _source, config_dir, _journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch, extra=extra)
    original = json.loads(meta.read_text(encoding="utf-8"))
    before = meta.read_bytes()

    receipt = reconcile_candidate_lineage(
        project_id,
        head,
        new_branch,
        "source-project",
        config_dir=config_dir,
        journal_root=_journal_root,
        reference_guard=_idle_guard,
    )

    assert receipt.reconciled_from_metadata_version == 1
    metadata = json.loads(meta.read_text(encoding="utf-8"))
    assert metadata["reconciled_creation_metadata"] == original
    assert metadata["reconciled_creation_metadata"]["base_ref"] == ""
    assert metadata["reconciled_creation_metadata"]["extended"] == extra["extended"]
    assert metadata["reconciled_creation_metadata"]["optional_notes"] is None
    assert "base_sha" not in {k for k in metadata if k != "reconciled_creation_metadata"}
    assert "extended" not in {k for k in metadata if k != "reconciled_creation_metadata"}
    assert meta.read_bytes() != before

    summary = module.summarize_candidate_lineage_for_reconcile(
        project_id,
        config_dir=config_dir,
        expected_source_project="source-project",
    )
    assert summary["metadata_version"] == 2
    assert summary["has_reconciled_creation_metadata"] is True
    assert "created_by" not in str(summary)
    assert "extended" not in str(summary)


def _malformed_metadata_payloads(record: dict) -> list[str]:
    invalid_base = {**record, "base_sha": "HEAD"}
    bool_version = {**record, "version": True}
    padded_branch = {**record, "branch": f" {record['branch']} "}
    big_int = {**record, "extra": {"value": 2**60}}
    long_string = {**record, "extra": {"blob": "x" * 5000}}
    deep = {**record, "extra": {}}
    cursor = deep["extra"]
    for _ in range(12):
        cursor["next"] = {}
        cursor = cursor["next"]
    wide = {**record, "extra": {f"key-{i}": i for i in range(100)}}
    return [
        "{not-json",
        "[]",
        json.dumps(bool_version),
        json.dumps({**record, "version": 3}),
        json.dumps(invalid_base),
        json.dumps(padded_branch),
        json.dumps(record).replace(f'"base_sha": "{record["base_sha"]}"', '"base_sha": NaN'),
        json.dumps(big_int),
        json.dumps(long_string),
        json.dumps(deep),
        json.dumps(wide),
    ]


def test_reconcile_candidate_lineage_rejects_metadata_symlink_without_following_it(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (
        workspace, _source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    outside = tmp_path / "outside-metadata.json"
    outside.write_bytes(meta.read_bytes())
    meta.unlink()
    meta.symlink_to(outside)
    before = outside.read_bytes()

    with pytest.raises(CandidateCloneError) as exc:
        reconcile_candidate_lineage(
            project_id, head, new_branch, "source-project",
            config_dir=config_dir, journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert outside.read_bytes() == before


def test_reconcile_lineage_summary_rejects_symlinked_git_directory(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (
        workspace, _source, config_dir, _journal_root, _base,
        _old_branch, project_id, _new_branch, candidate, _head, _meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    git_dir = candidate / ".git"
    moved_git_dir = tmp_path / "moved-git-dir"
    git_dir.rename(moved_git_dir)
    git_dir.symlink_to(moved_git_dir, target_is_directory=True)

    with pytest.raises(CandidateCloneError) as exc:
        module.summarize_candidate_lineage_for_reconcile(
            project_id,
            config_dir=config_dir,
            expected_source_project="source-project",
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"


def test_reconcile_lineage_summary_rejects_source_project_mismatch(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        workspace, _source, config_dir, _journal_root, _base,
        _old_branch, project_id, _new_branch, _candidate, _head, _meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)

    with pytest.raises(CandidateCloneError) as exc:
        module.summarize_candidate_lineage_for_reconcile(
            project_id,
            config_dir=config_dir,
            expected_source_project="different-project",
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"


@pytest.mark.parametrize("payload_index", range(11))
def test_reconcile_candidate_lineage_rejects_malformed_metadata(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
    payload_index: int,
) -> None:
    (
        workspace, _source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    record = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(_malformed_metadata_payloads(record)[payload_index], encoding="utf-8")
    before = meta.read_bytes()

    with pytest.raises(CandidateCloneError) as exc:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_rejects_detached_head(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        workspace, _source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    _git(candidate, "checkout", "-q", "--detach", "HEAD")
    before = meta.read_bytes()

    with pytest.raises(CandidateCloneError) as exc:
        reconcile_candidate_lineage(
            project_id,
            head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert "detached" in exc.value.message
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_rejects_active_evidence(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        workspace, _source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    bridge = candidate / ".ai-bridge"
    bridge.mkdir()
    (bridge / "current-plan.md").write_text("active work\n", encoding="utf-8")
    _git(candidate, "add", ".ai-bridge/current-plan.md")
    _git(candidate, "commit", "-q", "-m", "active evidence")
    evidence_head = _git(candidate, "rev-parse", "HEAD")
    before = meta.read_bytes()

    with pytest.raises(CandidateCloneError) as exc:
        reconcile_candidate_lineage(
            project_id,
            evidence_head,
            new_branch,
            "source-project",
            config_dir=config_dir,
            journal_root=journal_root,
            reference_guard=_idle_guard,
        )

    assert exc.value.code == "WORKSPACE_CONTENDED"
    assert "active" in exc.value.message
    assert meta.read_bytes() == before


def test_reconcile_candidate_lineage_honors_lineage_lock_and_serializes_concurrent_calls(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        workspace, _source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)
    original = json.loads(meta.read_text(encoding="utf-8"))
    monkeypatch.setattr(module, "_LINEAGE_LOCK_TIMEOUT_S", 0.2)
    outcomes: list[object] = []

    with module._lineage_lock(workspace, "source-project", new_branch):
        def _blocked() -> None:
            try:
                reconcile_candidate_lineage(
                    project_id, head, new_branch, "source-project",
                    config_dir=config_dir, journal_root=journal_root,
                    reference_guard=_idle_guard,
                )
                outcomes.append("unexpected-success")
            except CandidateCloneError as exc:
                outcomes.append(exc.code)

        worker = threading.Thread(target=_blocked)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert outcomes == ["CANDIDATE_LOCK_TIMEOUT"]
        assert json.loads(meta.read_text(encoding="utf-8")) == original

    monkeypatch.setattr(module, "_LINEAGE_LOCK_TIMEOUT_S", 30.0)
    barrier = threading.Barrier(2)
    concurrent: list[object] = []

    def _attempt() -> None:
        barrier.wait(timeout=10)
        try:
            receipt = reconcile_candidate_lineage(
                project_id, head, new_branch, "source-project",
                config_dir=config_dir, journal_root=journal_root,
                reference_guard=_idle_guard,
            )
            concurrent.append(receipt.as_dict())
        except CandidateCloneError as exc:
            concurrent.append(exc.code)

    threads = [threading.Thread(target=_attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()
    assert len(concurrent) == 2
    successes = [item for item in concurrent if isinstance(item, dict)]
    failures = [item for item in concurrent if item == "WORKSPACE_CONTENDED"]
    assert len(successes) == 1 and len(failures) == 1
    metadata = json.loads(meta.read_text(encoding="utf-8"))
    assert metadata["version"] == 2
    assert metadata["reconciled_creation_metadata"] == original


def test_reconciled_v2_metadata_remains_subject_to_cleanup_guards(
    lineage_fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        workspace, source, config_dir, journal_root, _base,
        _old_branch, project_id, new_branch, candidate, head, _meta,
    ) = _reconcile_ready_candidate(lineage_fixture, monkeypatch)

    reconcile_candidate_lineage(
        project_id, head, new_branch, "source-project",
        config_dir=config_dir, journal_root=journal_root,
        reference_guard=_idle_guard,
    )

    class _RegistryStub:
        def project_info(self, name: str) -> dict[str, object]:
            if name == "source-project":
                return {"project_id": name, "type": "repository", "root": str(source)}
            if name == project_id:
                return {"project_id": name, "type": "candidate-clone", "root": str(candidate)}
            return {}

    projection = module._resume_candidate_lineage(
        _RegistryStub(), candidate.parent, project_id,
    )
    assert projection == {
        "project_id": project_id,
        "source_project": "source-project",
        "recorded_branch": new_branch,
        "creation_base_sha": None,
        "lineage_reconstructed": True,
        "adoption_head_sha": head,
        "historical_provenance": "unknown",
    }
    module._verify_candidate_clean(
        candidate,
        project_id=project_id,
        source_project="source-project",
        branch=new_branch,
        head_sha=head,
        expected_registry_root=f".mcp-candidate-clones/{project_id}",
    )
    with pytest.raises(CandidateCloneError) as stale_branch:
        module._verify_candidate_clean(
            candidate,
            project_id=project_id,
            source_project="source-project",
            branch=_old_branch,
            head_sha=head,
            expected_registry_root=f".mcp-candidate-clones/{project_id}",
        )
    assert stale_branch.value.code == "WORKSPACE_CONTENDED"
    with pytest.raises(CandidateCloneError) as abandonment:
        module._require_unmodified_abandonment(
            candidate, expected_head_sha=head, expected_branch=new_branch,
        )
    assert abandonment.value.code == "WORKSPACE_CONTENDED"
