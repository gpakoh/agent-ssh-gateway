"""MCP adapter tests for admin-only supervisor integration tools."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import inspect
from pathlib import Path

import pytest

from examples.mcp_server.candidate_clone import CandidateCloneError
from examples.mcp_server.mcp_infra.adapters import remote, supervisor
from examples.mcp_server.supervisor_integration import RecoveryResult


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _Registry:
    def __init__(self, roots: dict[str, Path]):
        self.roots = roots

    def project_info(self, project: str):
        root = self.roots.get(project)
        if root is None:
            raise ValueError("unknown project")
        return {"project_id": project, "root": str(root)}


@pytest.fixture
def immediate_run_tool(monkeypatch):
    def _run_tool(*, tool, title, fn, success_text):
        del tool, title, success_text
        return fn()

    monkeypatch.setattr(supervisor, "run_tool", _run_tool)


@pytest.fixture
def immediate_run_tool_async(monkeypatch):
    async def _run_tool_async(*, tool, title, fn, success_text):
        del tool, title, success_text
        return await fn()

    monkeypatch.setattr(supervisor, "run_tool_async", _run_tool_async)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(supervisor, "_get_workspace_registry", lambda: _Registry({"demo": root}))
    journal_base = tmp_path / "journals"
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(journal_base))
    return root, journal_base


def test_public_signatures_do_not_expose_roots():
    integrate = inspect.signature(supervisor.supervisor_integrate_file)
    assert list(integrate.parameters) == [
        "project",
        "relative_path",
        "expected_sha256",
        "new_content",
    ]
    recover = inspect.signature(supervisor.supervisor_recover_integrations)
    assert list(recover.parameters) == ["project"]
    assert "journal_root" not in integrate.parameters
    assert "project_root" not in integrate.parameters


def test_journal_namespace_is_server_controlled_and_project_specific(tmp_path, monkeypatch):
    base = tmp_path / "journal-base"
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(base))
    p1 = tmp_path / "one"
    p2 = tmp_path / "two"
    p1.mkdir()
    p2.mkdir()

    j1 = supervisor._journal_root_for_project("one", p1)
    j2 = supervisor._journal_root_for_project("two", p2)

    assert j1.parent == base.resolve()
    assert j2.parent == base.resolve()
    assert j1 != j2
    assert len(j1.name) == 64
    int(j1.name, 16)
    assert p1.resolve() not in j1.parents
    assert p2.resolve() not in j2.parents


def test_relative_journal_configuration_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", "relative/journals")
    project_root = tmp_path / "project"
    project_root.mkdir()
    with pytest.raises(ValueError, match="absolute"):
        supervisor._journal_root_for_project("demo", project_root)


def test_journal_configuration_inside_checkout_fails_closed(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.setenv(
        "MCP_SUPERVISOR_JOURNAL_ROOT",
        str(project_root / ".private-journals"),
    )
    with pytest.raises(ValueError, match="outside"):
        supervisor._journal_root_for_project("demo", project_root)


def test_integrate_changes_existing_file_without_leaking_host_path(
    project, immediate_run_tool
):
    root, journal_base = project
    target = root / "config.txt"
    original = b"old\n"
    target.write_bytes(original)

    result = supervisor.supervisor_integrate_file(
        "demo",
        "config.txt",
        _sha(original),
        "new\n",
    )

    assert result["ok"] is True
    assert target.read_text(encoding="utf-8") == "new\n"
    assert result["result"] == {
        "project": "demo",
        "path": "config.txt",
        "original_hash": _sha(original),
        "new_hash": _sha(b"new\n"),
    }
    assert str(root) not in repr(result)
    assert str(journal_base) not in repr(result)


def test_candidate_supervisor_adapters_return_retryable_contention(
    tmp_path, monkeypatch, immediate_run_tool
):
    from app.workspace.maintenance import candidate_directory_admission
    from examples.mcp_server import supervisor_integration as si

    root = tmp_path / ".mcp-candidate-clones" / "candidate"
    root.mkdir(parents=True)
    target = root / "config.txt"
    target.write_bytes(b"old")
    monkeypatch.setattr(supervisor, "_get_workspace_registry", lambda: _Registry({"demo": root}))
    monkeypatch.setenv("MCP_SUPERVISOR_JOURNAL_ROOT", str(tmp_path / "journals"))
    journals = supervisor._journal_root_for_project("demo", root)
    with candidate_directory_admission(root, exclusive=True):
        result = supervisor.supervisor_integrate_file("demo", "config.txt", _sha(b"old"), "new")
        assert not result["ok"]
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert result["error"]["retryable"] is True
        assert target.read_bytes() == b"old"
        assert not journals.exists()

    journal, backup, *_ = si._prepare_journal(
        journals, root.resolve(), "config.txt", target, target.stat(), b"old", _sha(b"new")
    )
    target.write_bytes(b"partial")
    with candidate_directory_admission(root, exclusive=True):
        result = supervisor.supervisor_recover_integrations("demo")
        assert not result["ok"]
        assert result["error"]["code"] == "WORKSPACE_CONTENDED"
        assert result["error"]["retryable"] is True
        assert target.read_bytes() == b"partial"
        assert journal.exists() and backup.exists()
    result = supervisor.supervisor_recover_integrations("demo")
    assert result["ok"], result
    assert target.read_bytes() == b"old"


def test_hash_mismatch_is_canonical_and_path_safe(project, immediate_run_tool):
    root, journal_base = project
    target = root / "config.txt"
    target.write_text("old\n", encoding="utf-8")

    result = supervisor.supervisor_integrate_file(
        "demo",
        "config.txt",
        _sha(b"different"),
        "new\n",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is False
    assert str(root) not in repr(result)
    assert str(journal_base) not in repr(result)
    assert target.read_text(encoding="utf-8") == "old\n"


def test_unknown_project_fails_closed(monkeypatch, immediate_run_tool):
    monkeypatch.setattr(supervisor, "_get_workspace_registry", lambda: _Registry({}))

    result = supervisor.supervisor_integrate_file(
        "missing",
        "config.txt",
        _sha(b"old"),
        "new",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "PROJECT_NOT_FOUND"
    assert result["error"]["retryable"] is False


def test_integrate_readonly_filesystem_is_canonical_and_path_safe(
    project, immediate_run_tool, monkeypatch
):
    root, journal_base = project

    def _raise(*_args, **_kwargs):
        raise OSError(errno.EROFS, "Read-only file system", str(root / "config.txt"))

    monkeypatch.setattr(supervisor, "integrate_file", _raise)

    result = supervisor.supervisor_integrate_file(
        "demo",
        "config.txt",
        _sha(b"old"),
        "new",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_READONLY"
    assert result["error"]["retryable"] is False
    assert result["error"]["hint"]
    assert str(root) not in repr(result)
    assert str(journal_base) not in repr(result)


def test_integrate_permission_error_is_canonical_and_path_safe(
    project, immediate_run_tool, monkeypatch
):
    root, journal_base = project

    def _raise(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(root / "config.txt"))

    monkeypatch.setattr(supervisor, "integrate_file", _raise)

    result = supervisor.supervisor_integrate_file(
        "demo",
        "config.txt",
        _sha(b"old"),
        "new",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert result["error"]["retryable"] is False
    assert result["error"]["hint"]
    assert str(root) not in repr(result)
    assert str(journal_base) not in repr(result)


def test_non_text_content_is_rejected(project, immediate_run_tool):
    result = supervisor.supervisor_integrate_file(
        "demo",
        "config.txt",
        _sha(b"old"),
        b"bytes are not MCP text",  # type: ignore[arg-type]
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


def test_recovery_serializes_without_raw_error_or_paths(
    project, immediate_run_tool, monkeypatch
):
    root, journal_base = project
    monkeypatch.setattr(
        supervisor,
        "recover_pending",
        lambda project_root, journal_root: [
            RecoveryResult(
                relative_path="a.txt",
                status="restored",
                journal_retained=False,
            ),
            RecoveryResult(
                relative_path="b.txt",
                status="error",
                journal_retained=True,
                error=f"unsafe target {root}/b.txt journal {journal_root}",
            ),
        ],
    )

    result = supervisor.supervisor_recover_integrations("demo")

    assert result["ok"] is True
    assert result["result"]["project"] == "demo"
    assert result["result"]["count"] == 2
    assert result["result"]["recoveries"] == [
        {
            "path": "a.txt",
            "status": "restored",
            "journal_retained": False,
        },
        {
            "path": "b.txt",
            "status": "error",
            "journal_retained": True,
            "error": "Manual intervention is required for this recovery entry.",
        },
    ]
    assert str(root) not in repr(result)
    assert str(journal_base) not in repr(result)


def test_recovery_unknown_project_fails_closed(monkeypatch, immediate_run_tool):
    monkeypatch.setattr(supervisor, "_get_workspace_registry", lambda: _Registry({}))
    result = supervisor.supervisor_recover_integrations("missing")
    assert result["ok"] is False
    assert result["error"]["code"] == "PROJECT_NOT_FOUND"


def test_prepare_candidate_clone_preserves_typed_remote_state_error(
    tmp_path, immediate_run_tool, monkeypatch
):
    config_dir = tmp_path / "registry"
    config_dir.mkdir()
    journal_root = tmp_path / "journals"
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        supervisor,
        "_journal_root_for_project",
        lambda _project, _root: journal_root,
    )

    def _raise(*_args, **_kwargs):
        raise supervisor.CandidateCloneError(
            "SOURCE_REMOTE_STATE_UNKNOWN",
            "trusted remote state is unknown; refusing local base-ref fallback",
            retryable=True,
            details={
                "base_ref": "main",
                "remote_status": "unknown",
                "recovery_action": "refresh_or_restore_trusted_remote_access",
            },
        )

    monkeypatch.setattr(supervisor, "_prepare_candidate_clone", _raise)

    result = supervisor.prepare_candidate_clone("demo", "candidate/demo", "main")

    assert result["ok"] is False
    assert result["error"]["code"] == "SOURCE_REMOTE_STATE_UNKNOWN"
    assert result["error"]["retryable"] is True
    assert result["error"]["details"] == {
        "base_ref": "main",
        "remote_status": "unknown",
        "recovery_action": "refresh_or_restore_trusted_remote_access",
    }


class _CleanupReceipt:
    def as_dict(self) -> dict[str, object]:
        return {
            "project_id": "candidate-demo",
            "removed": True,
            "already_absent": False,
        }


class _AuditLogger:
    def __init__(self, *, fail_required: bool = False) -> None:
        self.fail_required = fail_required
        self.required = []
        self.success = []

    def append_required(self, event) -> None:
        if self.fail_required:
            raise supervisor.AuditWriteError("audit unavailable")
        self.required.append(event)

    def append(self, event) -> None:
        self.success.append(event)


class _PullClient:
    def __init__(self, pages=None, error: Exception | None = None, closed_pages=None) -> None:
        self.pages = pages or {1: []}
        self.closed_pages = closed_pages or {1: []}
        self.error = error
        self.calls: list[int] = []
        self.closed_calls: list[int] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def list_pull_requests(self, _owner, _repo, *, state, limit, page):
        assert limit == 50
        if self.error is not None:
            raise self.error
        if state == "open":
            self.calls.append(page)
            return self.pages.get(page, [])
        assert state == "closed"
        self.closed_calls.append(page)
        return self.closed_pages.get(page, [])


def _same_repo_pr(number: int, *, ref: str, sha: str) -> dict[str, object]:
    return {
        "number": number,
        "head": {
            "ref": ref,
            "sha": sha,
            "repo": {"full_name": "gpakoh/agent-ssh-gateway"},
        },
    }


def _merged_same_repo_pr(number: int, *, ref: str, sha: str) -> dict[str, object]:
    pr = _same_repo_pr(number, ref=ref, sha=sha)
    pr["state"] = "closed"
    pr["merged"] = True
    pr["merge_commit_sha"] = "c" * 40
    return pr


def _foreign_pr(number: int, *, ref: str, sha: str) -> dict[str, object]:
    return {
        "number": number,
        "head": {
            "ref": ref,
            "sha": sha,
            "repo": {"full_name": "other/fork"},
        },
    }


def _configure_cleanup_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    client: _PullClient,
    audit: _AuditLogger,
    guard_calls: list[str],
) -> None:
    source_root = tmp_path / "source"
    source_root.mkdir()
    config_dir = tmp_path / "registry"
    config_dir.mkdir()
    monkeypatch.setattr(
        supervisor,
        "_get_workspace_registry",
        lambda: _Registry({"demo": source_root}),
    )
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        supervisor,
        "_journal_root_for_project",
        lambda _project, _root: tmp_path / "journals",
    )
    monkeypatch.setattr(
        supervisor,
        "_resolve_trusted_remote",
        lambda _root: (
            "gpakoh",
            "https://git.xloud.ru/gpakoh/agent-ssh-gateway.git",
            "managed-token",
        ),
    )
    monkeypatch.setattr(
        supervisor,
        "_parse_gitea_remote",
        lambda _url: ("git.xloud.ru", "gpakoh", "agent-ssh-gateway"),
    )
    monkeypatch.setattr(remote, "_server_gitea_client", lambda: (lambda _token: client))
    monkeypatch.setattr(
        supervisor,
        "server_attr",
        lambda name: (lambda: audit)
        if name == "get_audit_logger"
        else (_ for _ in ()).throw(AssertionError(name)),
    )
    monkeypatch.setattr(supervisor, "_reset_project_registry_caches", lambda: True)

    def _cleanup(
        project_id,
        expected_head_sha,
        expected_branch,
        expected_source_project,
        preserved_ref,
        *,
        config_dir,
        journal_root,
        reference_guard,
        delivery_guard=None,
        abandon_unmodified=False,
        equivalent_merge=None,
        tree_equivalent=None,
        retired_preservation_observer=None,
    ):
        assert callable(retired_preservation_observer) == (preserved_ref is not None)
        if abandon_unmodified:
            guard_calls.append("abandon")
        if equivalent_merge is not None:
            guard_calls.append("equivalent_merge")
        if tree_equivalent is not None:
            guard_calls.append("tree_equivalent")
        del project_id, expected_head_sha, expected_branch, expected_source_project
        del preserved_ref, config_dir, journal_root
        if delivery_guard is not None:
            delivery_guard()
            delivery_guard()
        guard_calls.append("first")
        reference_guard()
        guard_calls.append("second")
        reference_guard()
        guard_calls.append("third")
        reference_guard()
        return _CleanupReceipt()

    monkeypatch.setattr(supervisor, "_candidate_cleanup", _cleanup)


async def test_candidate_cleanup_accepts_exact_merged_pr_delivery_without_archive(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    client = _PullClient(
        closed_pages={1: [_merged_same_repo_pr(28, ref="candidate/demo", sha=head)]}
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is True
    assert client.closed_calls == [1, 1]
    assert client.calls == [1, 1, 1]
    assert guard_calls == ["first", "second", "third"]
    assert len(audit.required) == 1
    assert audit.required[0].metadata["preservation_mode"] == "merged_pull_request"
    assert audit.required[0].metadata["delivery_pull_number"] == 28
    assert audit.required[0].metadata["delivery_merge_commit_sha"] == "c" * 40


async def test_candidate_cleanup_abandons_only_with_explicit_opt_in(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls
    )
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo", abandon_unmodified=True
    )
    assert result["ok"] is True
    assert client.closed_calls == []
    assert client.calls == [1, 1, 1]
    assert guard_calls == ["abandon", "first", "second", "third"]
    assert len(audit.required) == 1
    assert audit.required[0].metadata["preservation_mode"] == "abandon_unmodified"


async def test_candidate_cleanup_equivalent_merge_keeps_reference_and_audit_guards(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )
    owner_loop = asyncio.get_running_loop()
    fleet_calls = []

    class IdleFleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            fleet_calls.append(True)
            return {"counts": {"live": 0}, "leases": []}

    async def get_fleet():
        return IdleFleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    proof = {
        "base_sha": "b" * 40, "tree_sha": "c" * 40, "other_parent_sha": "d" * 40,
        "reason": "Owner approved discarding the redundant local merge.",
    }
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo", equivalent_merge=proof,
    )
    assert result["ok"] is True
    assert client.closed_calls == []
    assert client.calls == [1, 1, 1]
    assert guard_calls == ["equivalent_merge", "first", "second", "third"]
    assert len(audit.required) == 1
    assert audit.required[0].metadata["preservation_mode"] == "equivalent_merge"
    assert audit.required[0].metadata["equivalent_merge"] == proof
    assert audit.required[0].metadata["fleet_idle_verified"] is True
    assert fleet_calls == [True, True, True]


@pytest.mark.parametrize("snapshot", [
    None,
    {"counts": {"live": 1}, "leases": [{"task_id": "unresolved"}]},
    {"counts": {}, "leases": []},
])
async def test_candidate_cleanup_equivalent_merge_requires_idle_fleet(
    tmp_path, immediate_run_tool_async, monkeypatch, snapshot,
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )

    class Fleet:
        async def fleet_status(self, **kwargs):
            return snapshot

    async def get_fleet():
        return None if snapshot is None else Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        equivalent_merge={
            "base_sha": "b" * 40, "tree_sha": "c" * 40, "other_parent_sha": "d" * 40,
            "reason": "Owner approved discarding the redundant local merge.",
        },
    )
    assert result["ok"] is False
    assert result["error"]["code"] in {"CHECK_FAILED", "WORKSPACE_CONTENDED"}
    assert audit.required == []
    assert guard_calls == ["equivalent_merge", "first"]


async def test_candidate_cleanup_tree_equivalent_keeps_reference_and_audit_guards(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )
    owner_loop = asyncio.get_running_loop()
    fleet_calls = []

    class IdleFleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            fleet_calls.append(True)
            return {"counts": {"live": 0}, "leases": []}

    async def get_fleet():
        return IdleFleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    proof = {
        "base_sha": "b" * 40, "tree_sha": "c" * 40,
        "reason": "Owner approved discarding the no-op tree-equivalent commit.",
    }
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo", tree_equivalent=proof,
    )
    assert result["ok"] is True
    assert client.closed_calls == []
    assert client.calls == [1, 1, 1]
    assert guard_calls == ["tree_equivalent", "first", "second", "third"]
    assert len(audit.required) == 1
    assert audit.required[0].metadata["preservation_mode"] == "tree_equivalent"
    assert audit.required[0].metadata["tree_equivalent"] == proof
    assert audit.required[0].metadata["fleet_idle_verified"] is True
    assert fleet_calls == [True, True, True]


@pytest.mark.parametrize("snapshot", [
    None,
    {"counts": {"live": 1}, "leases": [{"task_id": "unresolved"}]},
    {"counts": {}, "leases": []},
])
async def test_candidate_cleanup_tree_equivalent_requires_idle_fleet(
    tmp_path, immediate_run_tool_async, monkeypatch, snapshot,
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )

    class Fleet:
        async def fleet_status(self, **kwargs):
            return snapshot

    async def get_fleet():
        return None if snapshot is None else Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        tree_equivalent={
            "base_sha": "b" * 40, "tree_sha": "c" * 40,
            "reason": "Owner approved discarding the no-op tree-equivalent commit.",
        },
    )
    assert result["ok"] is False
    assert result["error"]["code"] in {"CHECK_FAILED", "WORKSPACE_CONTENDED"}
    assert audit.required == []
    assert guard_calls == ["tree_equivalent", "first"]


@pytest.mark.parametrize("extra", [
    {"abandon_unmodified": True},
    {"preserved_ref": "archive/candidate-tree-equivalent"},
    {"equivalent_merge": {
        "base_sha": "b" * 40, "tree_sha": "c" * 40, "other_parent_sha": "d" * 40,
        "reason": "Owner approved discarding the redundant local merge commit.",
    }},
    {"tree_equivalent": {"reason": "not enough evidence"}},
])
async def test_candidate_cleanup_rejects_invalid_tree_equivalent_mode(
    tmp_path, immediate_run_tool_async, monkeypatch, extra,
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )
    proof = {
        "base_sha": "b" * 40, "tree_sha": "c" * 40,
        "reason": "Owner approved discarding the no-op tree-equivalent commit.",
    }
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        **{"tree_equivalent": proof, **extra},
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert audit.required == []
    assert client.calls == []
    assert guard_calls == []


@pytest.mark.parametrize("extra", [
    {"abandon_unmodified": True},
    {"preserved_ref": "archive/candidate-redundant"},
    {"equivalent_merge": {"reason": "not enough evidence"}},
])
async def test_candidate_cleanup_rejects_invalid_equivalent_merge_mode(
    tmp_path, immediate_run_tool_async, monkeypatch, extra,
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )
    proof = {
        "base_sha": "b" * 40, "tree_sha": "c" * 40, "other_parent_sha": "d" * 40,
        "reason": "Owner approved discarding the redundant local merge.",
    }
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        **{"equivalent_merge": proof, **extra},
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert audit.required == []
    assert client.calls == []
    assert guard_calls == []


async def test_candidate_cleanup_rejects_archive_and_abandon_combination(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls
    )
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        preserved_ref="archive/candidate-demo", abandon_unmodified=True,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert audit.required == []
    assert client.calls == []
    assert guard_calls == []


async def test_candidate_cleanup_rejects_closed_unmerged_pr_without_archive(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    closed_unmerged = _same_repo_pr(29, ref="candidate/demo", sha=head)
    closed_unmerged["state"] = "closed"
    closed_unmerged["merged"] = False
    client = _PullClient(closed_pages={1: [closed_unmerged]})
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"] == {
        "reference_check": "gitea_merged_pull_request",
        "closed_unmerged_pull_numbers": [29],
    }
    assert client.closed_calls == [1]
    assert client.calls == []
    assert guard_calls == []
    assert audit.required == []


async def test_candidate_cleanup_accepts_exact_merged_gitea_synthetic_pr_head(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    client = _PullClient(
        closed_pages={1: [_merged_same_repo_pr(608, ref="refs/pull/608/head", sha=head)]}
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is True
    assert client.closed_calls == [1, 1]
    assert client.calls == [1, 1, 1]
    assert guard_calls == ["first", "second", "third"]
    assert len(audit.required) == 1
    assert audit.required[0].metadata["preservation_mode"] == "merged_pull_request"
    assert audit.required[0].metadata["delivery_pull_number"] == 608
    assert audit.required[0].metadata["delivery_merge_commit_sha"] == "c" * 40


def _merged_synthetic_head_wrong_pr_number(head: str) -> dict[str, object]:
    return _merged_same_repo_pr(609, ref="refs/pull/608/head", sha=head)


def _merged_synthetic_head_merge_ref(head: str) -> dict[str, object]:
    return _merged_same_repo_pr(608, ref="refs/pull/608/merge", sha=head)


def _merged_unrelated_head_ref(head: str) -> dict[str, object]:
    return _merged_same_repo_pr(608, ref="unrelated/feature", sha=head)


def _merged_synthetic_head_mismatched_sha(head: str) -> dict[str, object]:
    return _merged_same_repo_pr(608, ref="refs/pull/608/head", sha="b" * 40)


def _unmerged_synthetic_head(head: str) -> dict[str, object]:
    pr = _same_repo_pr(608, ref="refs/pull/608/head", sha=head)
    pr["state"] = "closed"
    pr["merged"] = False
    return pr


def _foreign_synthetic_head(head: str) -> dict[str, object]:
    return _foreign_pr(608, ref="refs/pull/608/head", sha=head)


def _unknown_repo_synthetic_head(head: str) -> dict[str, object]:
    return {"number": 608, "head": {"ref": "refs/pull/608/head", "sha": head}}


@pytest.mark.parametrize(
    ("pull_request_factory", "expected_details", "expected_retryable"),
    [
        (
            _merged_synthetic_head_wrong_pr_number,
            {"reference_check": "gitea_merged_pull_request"},
            False,
        ),
        (
            _merged_synthetic_head_merge_ref,
            {"reference_check": "gitea_merged_pull_request"},
            False,
        ),
        (
            _merged_unrelated_head_ref,
            {"reference_check": "gitea_merged_pull_request"},
            False,
        ),
        (
            _merged_synthetic_head_mismatched_sha,
            {"reference_check": "gitea_merged_pull_request"},
            False,
        ),
        (
            _unmerged_synthetic_head,
            {
                "reference_check": "gitea_merged_pull_request",
                "closed_unmerged_pull_numbers": [608],
            },
            False,
        ),
        (
            _foreign_synthetic_head,
            {"reference_check": "gitea_merged_pull_request"},
            False,
        ),
        (
            _unknown_repo_synthetic_head,
            {"reference_check": "gitea_merged_pull_request", "pull_number": 608},
            True,
        ),
    ],
    ids=[
        "wrong-pr-number",
        "pull-merge-ref",
        "unrelated-head-ref",
        "mismatched-sha",
        "unmerged",
        "foreign-repo",
        "unknown-repo",
    ],
)
async def test_candidate_cleanup_fails_closed_without_synthetic_head_delivery_proof(
    tmp_path,
    immediate_run_tool_async,
    monkeypatch,
    pull_request_factory,
    expected_details,
    expected_retryable,
):
    head = "a" * 40
    client = _PullClient(closed_pages={1: [pull_request_factory(head)]})
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is expected_retryable
    assert result["error"]["details"] == expected_details
    assert client.closed_calls == [1]
    assert client.calls == []
    assert guard_calls == []
    assert audit.required == []


async def test_candidate_cleanup_uses_fresh_guard_twice_and_required_audit_once(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    client = _PullClient(
        {1: [_foreign_pr(7, ref="candidate/demo", sha=head)]}
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is True
    assert result["result"]["removed"] is True
    assert result["result"]["cache_reset"] is True
    assert guard_calls == ["first", "second", "third"]
    assert client.calls == [1, 1, 1]
    assert len(audit.required) == 1
    assert len(audit.success) == 1
    assert (
        audit.required[0].metadata["correlation_id"]
        == audit.success[0].metadata["correlation_id"]
    )


async def test_retired_preservation_evidence_is_in_required_audit_before_cache_replay(
    tmp_path, immediate_run_tool_async, monkeypatch,
):
    client = _PullClient()
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[],
    )
    evidence = {"default_branch": "master", "default_head": "b" * 40}

    def replay(*args, reference_guard, retired_preservation_observer, **kwargs):
        assert args[4] == "archive/candidate-demo"
        assert not audit.required
        retired_preservation_observer(evidence)
        reference_guard()
        assert len(audit.required) == 1
        assert audit.required[0].metadata["retired_preservation"] == evidence
        assert audit.required[0].metadata["preserved_ref"] == args[4]
        return _CleanupReceipt()

    monkeypatch.setattr(supervisor, "_candidate_cleanup", replay)
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo", "archive/candidate-demo",
    )
    assert result["ok"] is True
    assert audit.success[0].metadata["retired_preservation"] == evidence


@pytest.mark.parametrize("state,persisted", [("deferred_journal", False), ("reclaimed", False), ("reclaimed", True)])
async def test_candidate_cleanup_reports_cache_receipt_persistence(
    tmp_path, immediate_run_tool_async, monkeypatch, state, persisted,
):
    client = _PullClient()
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[],
    )
    cache = {"state": state, "removed_trees": int(state == "reclaimed")}
    monkeypatch.setattr(
        _CleanupReceipt, "as_dict",
        lambda self: {
            "project_id": "candidate-demo", "removed": True,
            "verifier_cache_cleanup": cache,
            "verifier_cache_receipt_persisted": persisted,
        },
    )
    result = await supervisor.candidate_cleanup(
        "candidate-demo", "a" * 40, "candidate/demo", "demo", "archive/candidate-demo",
    )
    assert result["ok"] is True
    assert result["result"]["verifier_cache_receipt_persisted"] is persisted
    assert audit.success[0].metadata["verifier_cache_cleanup"] == cache
    assert audit.success[0].metadata["verifier_cache_receipt_persisted"] is persisted
    assert bool(result["meta"]["warnings"]) is (not persisted)


async def test_candidate_cleanup_allows_independent_pr_branch_sharing_base_sha(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    """An unrelated PR branch sharing immutable HEAD cannot block a clean clone."""
    head = "a" * 40
    client = _PullClient({1: [_same_repo_pr(51, ref="security/other-work", sha=head)]})
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=guard_calls,
    )
    result = await supervisor.candidate_cleanup(
        "candidate-demo", head, "candidate/demo", "demo", abandon_unmodified=True,
    )
    assert result["ok"] is True
    assert guard_calls == ["abandon", "first", "second", "third"]
    assert client.calls == [1, 1, 1]
    assert len(audit.required) == 1


@pytest.mark.parametrize(
    ("ref", "sha", "reference_type"),
    [
        ("candidate/demo", "b" * 40, "branch"),
        ("", "a" * 40, "head_sha"),
        ("refs/pull/42/head", "a" * 40, "head_sha"),
    ],
)
async def test_candidate_cleanup_blocks_open_same_repo_pr_reference(
    tmp_path,
    immediate_run_tool_async,
    monkeypatch,
    ref,
    sha,
    reference_type,
):
    head = "a" * 40
    client = _PullClient({1: [_same_repo_pr(42, ref=ref, sha=sha)]})
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["retryable"] is True
    assert result["error"]["details"] == {
        "reference_check": "gitea_open_pull_requests",
        "pull_number": 42,
        "reference_type": reference_type,
    }
    assert guard_calls == ["first"]
    assert audit.required == []


async def test_candidate_cleanup_scans_later_open_pr_pages_before_mutation(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    first_page = [
        _foreign_pr(index, ref=f"fork/{index}", sha=f"{index:040x}")
        for index in range(1, 51)
    ]
    client = _PullClient(
        {
            1: first_page,
            2: [_same_repo_pr(77, ref="candidate/demo", sha=head)],
        }
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["pull_number"] == 77
    assert client.calls == [1, 2]
    assert audit.required == []


async def test_candidate_cleanup_fails_closed_on_matching_pr_with_unknown_repo(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    head = "a" * 40
    client = _PullClient(
        {1: [{"number": 9, "head": {"ref": "candidate/demo", "sha": head}}]}
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        head,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["pull_number"] == 9
    assert audit.required == []


async def test_candidate_cleanup_remote_reference_failure_is_typed_and_non_mutating(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient(error=TimeoutError("remote timeout"))
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        "a" * 40,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "CHECK_FAILED"
    assert result["error"]["retryable"] is True
    assert result["error"]["details"]["reference_check"] == "gitea_open_pull_requests"
    assert audit.required == []


async def test_candidate_cleanup_audit_failure_blocks_before_core_mutation(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger(fail_required=True)
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )

    result = await supervisor.candidate_cleanup(
        "candidate-demo",
        "a" * 40,
        "candidate/demo",
        "demo",
        "archive/candidate-demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert result["error"]["retryable"] is True
    assert guard_calls == ["first"]
    assert audit.success == []


class _AdoptReceipt:
    def as_dict(self) -> dict[str, object]:
        return {
            "project_id": "candidate-demo",
            "source_project": "demo",
            "branch": "candidate/demo",
            "head": "a" * 40,
            "already_adopted": False,
            "lineage_reconstructed": True,
        }


async def test_candidate_adopt_allows_live_open_pr_because_adoption_is_nondestructive(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient(
        {1: [_same_repo_pr(91, ref="candidate/demo", sha="a" * 40)]}
    )
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )
    captured: dict[str, object] = {}

    def _adopt(
        project_id,
        expected_head_sha,
        expected_branch,
        expected_source_project,
        *,
        config_dir,
        journal_root,
        reference_guard,
        bundle_delivery_guard,
    ):
        captured.update(
            project_id=project_id,
            head=expected_head_sha,
            branch=expected_branch,
            source=expected_source_project,
            config_dir=config_dir,
            journal_root=journal_root,
        )
        reference_guard()
        return _AdoptReceipt()

    monkeypatch.setattr(supervisor, "_adopt_candidate_lineage", _adopt)

    result = await supervisor.candidate_adopt(
        "candidate-demo",
        "a" * 40,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is True
    assert result["result"]["lineage_reconstructed"] is True
    assert captured["project_id"] == "candidate-demo"
    assert captured["head"] == "a" * 40
    assert captured["branch"] == "candidate/demo"
    assert captured["source"] == "demo"
    assert client.calls == []


@pytest.mark.parametrize("damage", ["none", "wrong_branch", "wrong_base", "divergent", "moved"])
async def test_delivered_bundle_guard_requires_current_default_ancestry(
    tmp_path, monkeypatch, damage,
):
    head = "a" * 40
    merge = "c" * 40
    pr = _merged_same_repo_pr(28, ref="refs/pull/28/head", sha=head)
    pr["head"]["label"] = "candidate/demo" if damage != "wrong_branch" else "other"
    pr["base"] = {"ref": "main" if damage != "wrong_base" else "other"}

    class Client(_PullClient):
        reads = 0

        async def get_pull_request(self, owner, repo, number):
            assert number == 28
            return pr

        async def get_repo(self, owner, repo):
            return {"default_branch": "main"}

        async def get_branch(self, owner, repo, name):
            assert name == "main"
            self.reads += 1
            return {"commit": {"id": "d" * 40 if damage == "moved" and self.reads > 1 else merge}}

        async def compare_commits(self, owner, repo, *, base, head):
            return {"total_commits": 1 if base == "a" * 40 or damage == "divergent" else 0}

    client = Client(closed_pages={1: [pr]})
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=_AuditLogger(), guard_calls=[],
    )
    args = dict(
        token="fixture", owner="gpakoh", repo="agent-ssh-gateway",
        expected_branch="candidate/demo", expected_head_sha=head,
    )
    if damage == "none":
        await supervisor._require_delivered_bundle_pr(**args)
        assert client.reads == 2
    else:
        with pytest.raises(supervisor.CandidateCloneError):
            await supervisor._require_delivered_bundle_pr(**args)


async def test_candidate_orphan_finalize_uses_fresh_reference_guard_and_required_audit(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    base = "a" * 40
    client = _PullClient()
    audit = _AuditLogger()
    guard_calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=client,
        audit=audit,
        guard_calls=guard_calls,
    )
    captured: dict[str, object] = {}

    def _finalize(
        project_id,
        expected_base_sha,
        expected_branch,
        expected_source_project,
        *,
        config_dir,
        journal_root,
        reference_guard,
    ):
        captured.update(
            project_id=project_id,
            base=expected_base_sha,
            branch=expected_branch,
            source=expected_source_project,
            config_dir=config_dir,
            journal_root=journal_root,
        )
        reference_guard()
        reference_guard()
        return _CleanupReceipt()

    monkeypatch.setattr(supervisor, "_candidate_orphan_finalize", _finalize)

    result = await supervisor.candidate_orphan_finalize(
        "candidate-demo",
        base,
        "candidate/demo",
        "demo",
    )

    assert result["ok"] is True
    assert captured["project_id"] == "candidate-demo"
    assert captured["base"] == base
    assert captured["branch"] == "candidate/demo"
    assert captured["source"] == "demo"
    assert client.calls == [1, 1]
    assert len(audit.required) == 1
    assert audit.required[0].tool == "candidate_orphan_finalize"
    assert audit.required[0].metadata["recovery_mode"] == (
        "delivered_base_subset_without_git_metadata"
    )
    assert len(audit.success) == 1


async def test_candidate_discard_adapter_requires_exact_ref_and_durable_audit(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger()
    calls: list[str] = []
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=calls
    )

    def _discard(
        project_id, source_project, branch, head, relative_path, sha, size, *,
        config_dir, journal_root, reference_guard,
    ):
        assert (project_id, source_project, branch, head) == (
            "candidate-demo", "demo", "candidate/demo", "a" * 40
        )
        assert relative_path == "scratch.txt"
        assert sha == "b" * 64
        assert size == 9
        assert config_dir == tmp_path / "registry"
        assert journal_root == tmp_path / "journals"
        reference_guard()
        reference_guard()
        return {"discarded": True, "archive_id": "c" * 64}

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_file", _discard)
    result = await supervisor.candidate_discard_untracked_file(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "scratch.txt", "b" * 64, 9,
    )
    assert result["ok"] is True
    assert result["result"]["discarded"] is True
    assert len(audit.required) == 1
    assert len(audit.success) == 1
    assert audit.required[0].metadata["path_sha256"] == hashlib.sha256(b"scratch.txt").hexdigest()
    assert "scratch.txt" not in repr(audit.required[0].metadata)
    assert client.calls == [1, 1]


async def test_candidate_discard_adapter_audit_failure_blocks_mutation(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient()
    audit = _AuditLogger(fail_required=True)
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[]
    )

    def _discard(*_args, reference_guard, **_kwargs):
        reference_guard()
        raise AssertionError("must not pass required audit")

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_file", _discard)
    result = await supervisor.candidate_discard_untracked_file(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "scratch.txt", "b" * 64, 9,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert audit.success == []
    assert client.calls == [1]


async def test_candidate_discard_adapter_blocks_open_pr_before_archive(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    client = _PullClient(
        pages={1: [_same_repo_pr(39, ref="candidate/demo", sha="a" * 40)]}
    )
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[]
    )

    def _discard(*_args, reference_guard, **_kwargs):
        reference_guard()
        raise AssertionError("must not archive when PR remains open")

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_file", _discard)
    result = await supervisor.candidate_discard_untracked_file(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "scratch.txt", "b" * 64, 9,
    )
    assert result["ok"] is False
    assert audit.required == []
    assert audit.success == []


@pytest.mark.parametrize("fleet_state", ["idle", "active", "unavailable", "unknown", "late"])
async def test_candidate_discard_legacy_plan_requires_authoritative_idle_fleet(
    tmp_path, immediate_run_tool_async, monkeypatch, fleet_state
):
    client = _PullClient()
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[]
    )
    calls = []

    class Fleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            calls.append(True)
            if fleet_state == "unknown":
                return {"counts": {}, "leases": []}
            if fleet_state == "active" or (fleet_state == "late" and len(calls) == 2):
                return {"counts": {"live": 1}, "leases": [{"state": "live"}]}
            return {"counts": {"live": 0}, "leases": []}

    owner_loop = asyncio.get_running_loop()

    async def get_fleet():
        return None if fleet_state == "unavailable" else Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)

    def _discard(*_args, reference_guard, **_kwargs):
        reference_guard()
        reference_guard()
        return {"discarded": True, "archive_id": "c" * 64}

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_file", _discard)
    result = await supervisor.candidate_discard_untracked_file(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        ".ai-bridge/current-plan.md", "b" * 64, 9,
    )
    if fleet_state == "idle":
        assert result["ok"] is True
        assert calls == [True, True]
        assert len(audit.required) == len(audit.success) == 1
    else:
        assert result["ok"] is False
        assert result["error"]["code"] == (
            "CHECK_FAILED" if fleet_state == "unavailable" else "WORKSPACE_CONTENDED"
        )
        assert len(audit.required) == (1 if fleet_state == "late" else 0)
        assert audit.success == []


@pytest.mark.parametrize("failure", [
    None, "ack", "head", "base", "foreign", "closed", "duplicate", "missing",
    "branch_tip", "fleet", "audit", "late",
])
async def test_active_delivery_plan_adapter_proves_exact_pr_and_idle_fleet(
    tmp_path, immediate_run_tool_async, monkeypatch, failure,
):
    pr = _same_repo_pr(176, ref="candidate/demo", sha="b" * 40)
    pr.update(state="open", merged=False, base={
        "ref": "master", "sha": "c" * 40,
        "repo": {"full_name": "gpakoh/agent-ssh-gateway"},
    })
    if failure == "head":
        pr["head"]["sha"] = "d" * 40
    if failure == "base":
        pr["base"]["sha"] = "d" * 40
    if failure == "foreign":
        pr["head"]["repo"] = {"full_name": "other/fork"}
    if failure == "closed":
        pr["state"] = "closed"
    rows = [] if failure == "missing" else [pr]
    if failure == "duplicate":
        rows.append(_same_repo_pr(177, ref="candidate/demo", sha="b" * 40))

    class Client(_PullClient):
        async def get_pull_request(self, owner, repo, pull_number):
            assert (owner, repo, pull_number) == ("gpakoh", "agent-ssh-gateway", 176)
            return pr

        async def get_branch(self, owner, repo, branch):
            assert (owner, repo) == ("gpakoh", "agent-ssh-gateway")
            sha = "b" * 40 if branch == "candidate/demo" else "c" * 40
            return {"name": branch, "commit": {"id": "d" * 40 if failure == "branch_tip" else sha}}

    client = Client(pages={1: rows})
    audit = _AuditLogger(fail_required=failure == "audit")
    _configure_cleanup_adapter(tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[])
    owner_loop = asyncio.get_running_loop()
    fleet_checks = []

    class Fleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            fleet_checks.append(True)
            active = failure == "fleet" or (failure == "late" and len(fleet_checks) == 3)
            return {"counts": {"live": int(active)}, "leases": []}

    async def get_fleet():
        return Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)

    def preserve(*args, reference_guard, **kwargs):
        assert args == ("candidate-demo", "demo", "candidate/demo", "a" * 40,
                        "d" * 64, "e" * 64, "f" * 64, 9, 176, "b" * 40, "c" * 40, "master")
        for _ in range(3):
            reference_guard()
        return {"preserved": True, "archive_id": "1" * 64, "operation_id": "2" * 64}

    monkeypatch.setattr(supervisor, "_preserve_active_delivery_plan", preserve)
    result = await supervisor.candidate_preserve_delivery_plan(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "d" * 64, "e" * 64, "f" * 64, 9, 176, "b" * 40, "c" * 40, "master",
        acknowledge=failure != "ack",
    )
    if failure is None:
        assert result["ok"] is True
        assert result["result"]["preserved"] is True
        assert client.calls == [1, 1, 1]
        assert fleet_checks == [True, True, True]
        assert len(audit.required) == len(audit.success) == 1
        assert audit.required[0].metadata["pull_number"] == 176
    else:
        assert result["ok"] is False
        assert not audit.success
        if failure not in {"late", "audit"}:
            assert not audit.required


async def test_delivery_plan_receipt_only_skips_remote_fleet_and_mutation_audit(
    tmp_path, immediate_run_tool_async, monkeypatch,
):
    client = _PullClient(pages={})
    audit = _AuditLogger(fail_required=True)
    _configure_cleanup_adapter(tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[])

    def forbidden(*args, **kwargs):
        pytest.fail("historical observation must not prove remote state or write audit intent")

    monkeypatch.setattr(supervisor, "_resolve_trusted_remote", forbidden)
    monkeypatch.setattr(supervisor, "get_fleet_runtime", forbidden)
    monkeypatch.setattr(supervisor, "server_attr", forbidden)

    def observe(*args, reference_guard, receipt_only, **kwargs):
        assert receipt_only is True
        assert args == ("candidate-demo", "demo", "candidate/demo", "a" * 40,
                        "d" * 64, "e" * 64, "f" * 64, 9, 176, "b" * 40, "c" * 40, "master")
        return {"outcome": "partial_or_unknown", "receipt_only": True, "authorizes_mutation": False}

    monkeypatch.setattr(supervisor, "_preserve_active_delivery_plan", observe)
    result = await supervisor.candidate_preserve_delivery_plan(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "d" * 64, "e" * 64, "f" * 64, 9, 176, "b" * 40, "c" * 40, "master",
        receipt_only=True,
    )
    assert result["ok"] is True
    assert result["result"]["outcome"] == "partial_or_unknown"
    assert result["result"]["authorizes_mutation"] is False
    assert not client.calls
    assert not audit.required
    assert not audit.success


def test_verifier_retention_adapter_resolves_server_roots(project, immediate_run_tool, monkeypatch):
    root, _ = project
    config_dir = root / "registry"
    config_dir.mkdir()
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    observed = {"scan_complete": True, "deletion_authorized": False, "review_candidates": []}
    calls = []

    def inventory(**kwargs):
        calls.append(kwargs)
        return observed

    monkeypatch.setattr(supervisor, "inventory_verifier_retention", inventory)
    result = supervisor.candidate_verifier_retention_inventory(
        "demo", max_rows=7, after_project_id="candidate-prev",
    )
    assert result["ok"] and result["result"] == observed
    assert calls == [{
        "config_dir": config_dir,
        "journal_root": supervisor._journal_root_for_project("workspace-registry", config_dir),
        "source_project": "demo", "max_rows": 7, "after_project_id": "candidate-prev",
    }]
    assert str(root) not in repr(result)
    missing = supervisor.candidate_verifier_retention_inventory("missing")
    assert missing["error"]["code"] == "PROJECT_NOT_FOUND" and len(calls) == 1


def test_register_all_registers_exactly_expected_tools(monkeypatch):
    registered: list[str] = []

    def _register(name):
        def _decorator(fn):
            registered.append(name)
            return fn

        return _decorator

    monkeypatch.setattr(supervisor, "register_tool", _register)
    monkeypatch.setattr(supervisor, "instrumented", lambda name: (lambda fn: fn))

    supervisor.register_all()

    assert registered == [
        "supervisor_repair_project_git_metadata",
        "supervisor_integrate_file",
        "supervisor_recover_integrations",
        "supervisor_register_project",
        "supervisor_reconcile_candidate_registry",
        "supervisor_unregister_project",
        "prepare_candidate_clone",
        "candidate_preparation_status",
        "candidate_preparation_cancel",
        "candidate_adopt",
        "candidate_reconcile_lineage",
        "candidate_archive_terminal_legacy_handoff",
        "candidate_cleanup",
        "candidate_discard_untracked_file",
        "candidate_preserve_delivery_plan",
        "candidate_discard_untracked_files",
        "candidate_cleanup_abort_legacy_prepared",
        "candidate_verifier_retention_inventory",
        "candidate_orphan_finalize",
    ]



def test_register_project_readonly_filesystem_is_canonical_and_path_safe(
    tmp_path, immediate_run_tool, monkeypatch
):
    config_dir = tmp_path / "registry"
    config_dir.mkdir()
    journal_root = tmp_path / "journals"
    monkeypatch.setattr(supervisor, "_resolve_registry_config_dir", lambda: config_dir)
    monkeypatch.setattr(supervisor, "_journal_root_for_project", lambda _project, _root: journal_root)

    def _raise(**_kwargs):
        raise OSError(errno.EROFS, "Read-only file system", str(config_dir / "projects.yaml"))

    monkeypatch.setattr(supervisor, "register_project", _raise)

    result = supervisor.supervisor_register_project("new-project", "new-project")

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_READONLY"
    assert result["error"]["hint"]
    assert str(config_dir) not in repr(result)
    assert str(journal_root) not in repr(result)


def test_register_project_signature_does_not_expose_server_paths():
    signature = inspect.signature(supervisor.supervisor_register_project)
    assert list(signature.parameters) == [
        "project_id",
        "root",
        "project_type",
        "description",
        "tags",
        "parent",
        "persist_to_source",
        "root_selector",
    ]
    assert "registry_path" not in signature.parameters
    assert "config_dir" not in signature.parameters
    assert "journal_root" not in signature.parameters
    assert "project_root" not in signature.parameters


@pytest.mark.parametrize("fault", ["none", "open-pr", "audit", "late-pr"])
async def test_candidate_batch_adapter_requires_exact_refs_and_durable_audit(
    tmp_path, immediate_run_tool_async, monkeypatch, fault,
):
    client = _PullClient(
        pages={1: [_same_repo_pr(39, ref="candidate/demo", sha="a" * 40)]}
        if fault == "open-pr" else {}
    )
    audit = _AuditLogger(fail_required=fault == "audit")
    _configure_cleanup_adapter(
        tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[]
    )
    files = [
        {"relative_path": "first.tgz", "expected_sha256": "b" * 64, "expected_size": 7},
        {"relative_path": "second.tgz", "expected_sha256": "c" * 64, "expected_size": 4658602},
    ]

    def discard(project_id, source_project, branch, head, index, status, batch, *,
                config_dir, journal_root, reference_guard):
        assert (project_id, source_project, branch, head) == (
            "candidate-demo", "demo", "candidate/demo", "a" * 40,
        )
        assert index == "d" * 64 and status == "e" * 64 and batch == files
        assert config_dir == tmp_path / "registry"
        assert journal_root == tmp_path / "journals"
        reference_guard()
        if fault == "late-pr":
            client.pages[1] = [_same_repo_pr(40, ref="candidate/demo", sha="f" * 40)]
        reference_guard()
        reference_guard()
        return {"discarded": True, "operation_id": "f" * 64}

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_files", discard)
    result = await supervisor.candidate_discard_untracked_files(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "d" * 64, "e" * 64, files,
    )
    if fault == "none":
        assert result["ok"] is True
        assert len(audit.required) == len(audit.success) == 1
        assert client.calls == [1, 1, 1]
        metadata = audit.required[0].metadata
        assert metadata["expected_index_sha256"] == "d" * 64
        assert metadata["expected_status_sha256"] == "e" * 64
        assert metadata["file_count"] == 2
        assert sorted(record["expected_size"] for record in metadata["files"]) == [7, 4658602]
        assert "first.tgz" not in repr(metadata) and "second.tgz" not in repr(metadata)
    else:
        assert result["ok"] is False
        assert not audit.success
        assert len(audit.required) == (1 if fault == "late-pr" else 0)


@pytest.mark.parametrize("fault", [
    "none", "ack", "wrong-head", "wrong-base", "foreign", "duplicate", "missing",
    "branch-tip", "fleet", "late-pr", "late-fleet", "audit",
])
async def test_candidate_batch_preserves_only_exact_active_delivery_pr(
    tmp_path, immediate_run_tool_async, monkeypatch, fault,
):
    pr = _same_repo_pr(528, ref="candidate/demo", sha="b" * 40)
    pr.update(state="open", merged=False, base={
        "ref": "master", "sha": "c" * 40,
        "repo": {"full_name": "gpakoh/agent-ssh-gateway"},
    })
    if fault == "wrong-head":
        pr["head"]["sha"] = "d" * 40
    if fault == "wrong-base":
        pr["base"]["sha"] = "d" * 40
    if fault == "foreign":
        pr["head"]["repo"] = {"full_name": "other/fork"}
    rows = [] if fault == "missing" else [pr]
    if fault == "duplicate":
        rows.append(_same_repo_pr(529, ref="candidate/demo", sha="b" * 40))

    class Client(_PullClient):
        async def get_pull_request(self, owner, repo, pull_number):
            assert (owner, repo, pull_number) == ("gpakoh", "agent-ssh-gateway", 528)
            return pr

        async def get_branch(self, owner, repo, branch):
            assert (owner, repo) == ("gpakoh", "agent-ssh-gateway")
            sha = "b" * 40 if branch == "candidate/demo" else "c" * 40
            return {"name": branch, "commit": {"id": "d" * 40 if fault == "branch-tip" else sha}}

    client = Client(pages={1: rows})
    audit = _AuditLogger(fail_required=fault == "audit")
    _configure_cleanup_adapter(tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[])
    owner_loop = asyncio.get_running_loop()
    fleet_checks = []

    class Fleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            fleet_checks.append(True)
            active = fault == "fleet" or (fault == "late-fleet" and len(fleet_checks) == 3)
            return {"counts": {"live": int(active)}, "leases": []}

    async def get_fleet():
        return Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    contract = {
        "acknowledge": fault != "ack", "pull_number": 528,
        "head_sha": "b" * 40, "base_sha": "c" * 40, "base_branch": "master",
    }
    files = [
        {"relative_path": "first.tgz", "expected_sha256": "b" * 64, "expected_size": 7},
        {"relative_path": "second.tgz", "expected_sha256": "c" * 64, "expected_size": 4658602},
    ]

    def discard(*args, reference_guard, delivery_pr, **kwargs):
        assert delivery_pr == contract
        for step in range(3):
            if fault == "late-pr" and step == 2:
                pr["head"]["sha"] = "d" * 40
            reference_guard()
        return {"discarded": True, "operation_id": "f" * 64}

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_files", discard)
    result = await supervisor.candidate_discard_untracked_files(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "d" * 64, "e" * 64, files, delivery_pr=contract,
    )
    if fault == "none":
        assert result["ok"] is True
        assert client.calls == [1, 1, 1]
        assert fleet_checks == [True, True, True]
        assert len(audit.required) == len(audit.success) == 1
        assert audit.required[0].metadata["delivery_pr"] == contract
    else:
        assert result["ok"] is False
        assert not audit.success
        if fault not in {"late-pr", "late-fleet", "audit"}:
            assert not audit.required


@pytest.mark.parametrize("fault", [
    "none", "ack", "wrong-head", "wrong-base", "foreign", "duplicate", "missing",
    "branch-tip", "fleet", "late-pr", "late-fleet", "audit",
])
async def test_candidate_single_file_preserves_only_exact_active_delivery_pr(
    tmp_path, immediate_run_tool_async, monkeypatch, fault,
):
    pr = _same_repo_pr(311, ref="candidate/demo", sha="b" * 40)
    pr.update(state="open", merged=False, base={
        "ref": "master", "sha": "c" * 40,
        "repo": {"full_name": "gpakoh/agent-ssh-gateway"},
    })
    if fault == "wrong-head":
        pr["head"]["sha"] = "d" * 40
    if fault == "wrong-base":
        pr["base"]["sha"] = "d" * 40
    if fault == "foreign":
        pr["head"]["repo"] = {"full_name": "other/fork"}
    rows = [] if fault == "missing" else [pr]
    if fault == "duplicate":
        rows.append(_same_repo_pr(312, ref="candidate/demo", sha="b" * 40))

    class Client(_PullClient):
        async def get_pull_request(self, owner, repo, pull_number):
            assert (owner, repo, pull_number) == ("gpakoh", "agent-ssh-gateway", 311)
            return pr

        async def get_branch(self, owner, repo, branch):
            assert (owner, repo) == ("gpakoh", "agent-ssh-gateway")
            sha = "b" * 40 if branch == "candidate/demo" else "c" * 40
            return {"name": branch, "commit": {"id": "d" * 40 if fault == "branch-tip" else sha}}

    client = Client(pages={1: rows})
    audit = _AuditLogger(fail_required=fault == "audit")
    _configure_cleanup_adapter(tmp_path, monkeypatch, client=client, audit=audit, guard_calls=[])
    owner_loop = asyncio.get_running_loop()
    fleet_checks = []

    class Fleet:
        async def fleet_status(self, **kwargs):
            assert asyncio.get_running_loop() is owner_loop
            fleet_checks.append(True)
            active = fault == "fleet" or (fault == "late-fleet" and len(fleet_checks) == 2)
            return {"counts": {"live": int(active)}, "leases": []}

    async def get_fleet():
        return Fleet()

    monkeypatch.setattr(supervisor, "get_fleet_runtime", get_fleet)
    contract = {
        "acknowledge": fault != "ack", "pull_number": 311,
        "head_sha": "b" * 40, "base_sha": "c" * 40, "base_branch": "master",
    }

    def discard(*args, reference_guard, delivery_pr, **kwargs):
        assert delivery_pr == contract
        for step in range(2):
            if fault == "late-pr" and step == 1:
                pr["head"]["sha"] = "d" * 40
            reference_guard()
        return {"discarded": True, "archive_id": "c" * 64}

    monkeypatch.setattr(supervisor, "_discard_untracked_candidate_file", discard)
    result = await supervisor.candidate_discard_untracked_file(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
        "public/images/probe.png", "b" * 64, 116, delivery_pr=contract,
    )
    if fault == "none":
        assert result["ok"] is True
        assert client.calls == [1, 1]
        assert fleet_checks == [True, True]
        assert len(audit.required) == len(audit.success) == 1
        assert audit.required[0].metadata["delivery_pr"] == contract
    else:
        assert result["ok"] is False
        assert not audit.success
        if fault not in {"late-pr", "late-fleet", "audit"}:
            assert not audit.required
class _ReconcileReceipt:
    def as_dict(self) -> dict[str, object]:
        return {
            "project_id": "candidate-demo",
            "source_project": "demo",
            "branch": "candidate/demo",
            "head": "a" * 40,
            "already_reconciled": False,
            "reconciled_from_metadata_version": 1,
            "conflicting_metadata_keys": ["branch", "head"],
        }


async def test_candidate_reconcile_lineage_writes_intent_audit_before_mutation(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=_PullClient({}),
        audit=audit,
        guard_calls=[],
    )
    calls: list[str] = []
    monkeypatch.setattr(
        supervisor,
        "_summarize_candidate_lineage_for_reconcile",
        lambda *a, **k: {"metadata_present": True, "metadata_version": 1, "branch": "old", "head": "b" * 40},
    )

    def _reconcile(*args, **kwargs):
        calls.append("mutate")
        return _ReconcileReceipt()

    monkeypatch.setattr(supervisor, "_reconcile_candidate_lineage", _reconcile)

    result = await supervisor.candidate_reconcile_lineage(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
    )

    assert result["ok"] is True
    assert calls == ["mutate"]
    assert len(audit.required) == 1
    event = audit.required[0]
    assert event.event_type == "mcp.candidate_lineage_reconcile_intent"
    assert event.metadata["project_id"] == "candidate-demo"
    assert event.metadata["expected_head_sha"] == "a" * 40
    assert event.metadata["expected_branch"] == "candidate/demo"
    assert event.metadata["prior_metadata_summary"]["metadata_version"] == 1
    assert str(tmp_path) not in str(event.metadata)
    assert audit.success[-1].event_type == "mcp.candidate_lineage_reconcile_success"


async def test_candidate_reconcile_lineage_refuses_when_audit_unavailable(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    audit = _AuditLogger()
    def _boom(_event):
        from examples.mcp_server.mcp_audit import AuditWriteError
        raise AuditWriteError('disk full')
    audit.append_required = _boom
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=_PullClient({}),
        audit=audit,
        guard_calls=[],
    )
    monkeypatch.setattr(
        supervisor,
        "_summarize_candidate_lineage_for_reconcile",
        lambda *a, **k: {"metadata_present": True, "metadata_version": 1},
    )
    called = False

    def _reconcile(*args, **kwargs):
        nonlocal called
        called = True
        return _ReconcileReceipt()

    monkeypatch.setattr(supervisor, "_reconcile_candidate_lineage", _reconcile)

    result = await supervisor.candidate_reconcile_lineage(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert called is False
    assert audit.success == []


async def test_candidate_reconcile_lineage_returns_core_conflict_without_mutation_side_effects(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=_PullClient({}),
        audit=audit,
        guard_calls=[],
    )
    monkeypatch.setattr(
        supervisor,
        "_summarize_candidate_lineage_for_reconcile",
        lambda *a, **k: {"metadata_present": True, "metadata_version": 1},
    )

    def _reconcile(*args, **kwargs):
        raise CandidateCloneError(
            "WORKSPACE_CONTENDED",
            "candidate clone metadata conflicts with proven identity",
            details={"conflicting_metadata_keys": ["project_id"], "metadata_version": 1},
        )

    monkeypatch.setattr(supervisor, "_reconcile_candidate_lineage", _reconcile)

    result = await supervisor.candidate_reconcile_lineage(
        "candidate-demo", "a" * 40, "candidate/demo", "demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["conflicting_metadata_keys"] == ["project_id"]
    assert len(audit.required) == 1
    assert audit.success[-1].event_type == "mcp.candidate_lineage_reconcile_failure"

async def test_candidate_reconcile_lineage_rejects_unbounded_inputs_before_audit(
    tmp_path, immediate_run_tool_async, monkeypatch
):
    audit = _AuditLogger()
    _configure_cleanup_adapter(
        tmp_path,
        monkeypatch,
        client=_PullClient({}),
        audit=audit,
        guard_calls=[],
    )

    result = await supervisor.candidate_reconcile_lineage(
        "candidate-demo",
        "a" * 40,
        "b" * 162,
        "demo",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert audit.required == []
    assert audit.success == []
