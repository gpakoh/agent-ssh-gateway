"""Real Git regressions for exact default-base import into bundle candidates."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from app.workspace.registry import get_registry, reset_registry
from examples.mcp_server import agent_sources
from examples.mcp_server import control_plane_git as git
from examples.mcp_server.agent_paths import managed_source_bundle_path
from examples.mcp_server.candidate_clone import _project_id


def run(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(root, filename, body):
    (root / filename).write_text(body)
    run(root, "add", filename)
    run(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        filename,
    )
    return run(root, "rev-parse", "HEAD")


@pytest.fixture
def managed(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    source = workspace / "source"
    source.mkdir(parents=True)
    run(source, "init", "-q", "--initial-branch=main")
    base = commit(source, "README.md", "base\n")
    run(source, "remote", "add", "origin", "git@git.example.com:owner/repo.git")
    monkeypatch.setenv("MCP_AGENT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setenv("GITEA_TOKEN", "sensitive-test-token")
    bundle = Path(managed_source_bundle_path("source-project", base))
    bundle.parent.mkdir(parents=True)
    run(source, "bundle", "create", str(bundle), "refs/heads/main")
    feature = "fix/existing-work"
    project = _project_id("source-project", feature, base)
    root = workspace / ".mcp-candidate-clones" / project
    root.parent.mkdir()
    run(workspace, "clone", "-q", str(bundle), str(root))
    run(root, "checkout", "-qb", feature, base)
    head = commit(root, "feature.txt", "keep existing work\n")
    metadata = {
        "version": 1,
        "project_id": project,
        "source_project": "source-project",
        "branch": feature,
        "base_sha": base,
        "root": f".mcp-candidate-clones/{project}",
    }
    metadata_path = root / ".git" / "mcp-candidate-clone.json"
    metadata_path.write_text(json.dumps(metadata))
    config = tmp_path / "projects.yaml"
    config.write_text(
        f"version: 1\nregistry_root: {workspace}\nprojects:\n"
        "  source-project:\n    root: source\n    type: repository\n"
        f"  {project}:\n    root: .mcp-candidate-clones/{project}\n    type: candidate-clone\n"
    )
    reset_registry()
    get_registry(config)
    upstream = tmp_path / "upstream"
    run(tmp_path, "clone", "-q", str(source), str(upstream))
    run(upstream, "fetch", "-q", str(root), f"refs/heads/{feature}:refs/heads/{feature}")
    target = commit(upstream, "README.md", "new main\n")
    published = []

    def api(path, *, token):
        assert token == "sensitive-test-token"
        if path == "/user":
            return {"login": "owner"}
        if path == "/repos/owner/repo":
            return {"clone_url": "https://git.example.com/owner/repo.git", "default_branch": "main"}
        prefix = "/repos/owner/repo/branches/"
        assert path.startswith(prefix), path
        branch = unquote(path[len(prefix) :])
        return {"commit": {"id": run(upstream, "rev-parse", f"refs/heads/{branch}")}}

    def publish(source_root, expected, destination):
        assert source_root == source
        assert expected in {
            target, run(upstream, "rev-parse", f"refs/heads/{feature}")
        }
        published.append(expected)
        run(upstream, "update-ref", "refs/heads/source", expected)
        run(upstream, "bundle", "create", str(destination), "refs/heads/source")
        return SimpleNamespace(path=str(destination))

    monkeypatch.setattr(git, "_gitea_get", api)
    monkeypatch.setattr(agent_sources, "materialize_trusted_remote_bundle", publish)
    try:
        yield SimpleNamespace(
            root=root,
            project=project,
            source=source,
            upstream=upstream,
            base=base,
            head=head,
            target=target,
            feature=feature,
            metadata=metadata,
            metadata_path=metadata_path,
            published=published,
            publish=publish,
        )
    finally:
        reset_registry()


def fetch(m, expected=True, branch="main", remote="origin"):
    return git.git_fetch_ref_control_plane(
        m.project,
        remote=remote,
        branch=branch,
        expected_remote_head=m.target if expected is True else expected,
    )


def assert_preserved(m):
    assert run(m.root, "rev-parse", "HEAD") == m.head
    assert run(m.root, "branch", "--show-current") == m.feature
    assert run(m.root, "status", "--porcelain") == ""
    assert (m.root / "feature.txt").read_text() == "keep existing work\n"
    assert run(m.source, "rev-parse", "HEAD") == m.base
    assert run(m.source, "status", "--porcelain") == ""
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""


@pytest.mark.parametrize("stale_base", [False, True])
def test_exact_base_branch_reuses_real_managed_candidate(managed, monkeypatch, stale_base):
    import mcp_client_tools as tools

    m = managed
    assert fetch(m)["ok"]
    if stale_base:
        commit(m.upstream, "newer.txt", "advanced default\n")
    registry_before = m.metadata_path.read_bytes()
    origin_before = (m.root / ".git/config").read_bytes()
    original_head = m.head
    monkeypatch.setattr(tools, "_resolve_project", lambda project: m.root)

    class Client:
        def execute_project_script(self, project, script, timeout_s=30):
            assert project == m.project
            result = subprocess.run(
                ["sh"], input=script, cwd=m.root, capture_output=True,
                text=True, check=False, timeout=timeout_s,
            )
            return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}

    client = Client()
    state = tools._project_git_state(m.root)
    result = tools.git_create_branch(
        client, m.project, "fix/separate-delivery",
        base_branch="main", expected_base_head=m.target,
        expected_current_branch=m.feature, expected_current_head=original_head,
        expected_status_sha256=state["status_sha256"],
        expected_index_sha256=state["index_sha256"],
    )
    if stale_base:
        assert result["error"]["code"] == "HEAD_MISMATCH", result
        assert result["error"]["details"]["mutation_occurred"] is False
        assert run(m.root, "branch", "--list", "fix/separate-delivery") == ""
        assert_preserved(m)
    else:
        assert result.get("outcome") == "passed", result
        assert run(m.root, "rev-parse", "HEAD") == m.target
        assert run(m.root, "branch", "--show-current") == "fix/separate-delivery"
        assert run(m.root, "rev-parse", f"refs/heads/{m.feature}") == original_head
        assert not (m.root / "feature.txt").exists()
        separate_head = commit(m.root, "independent.txt", "separate scope\n")
        from examples.mcp_server.verified_workspace import verify_registered_delivery_workspace
        proof = verify_registered_delivery_workspace(
            project_root=m.root, expected_base_sha=m.target,
            expected_head_sha=separate_head, allowed_files=["independent.txt"],
        )
        assert proof["changed_files"] == ["independent.txt"]
        state = tools._project_git_state(m.root)
        restored = tools.git_switch_existing_branch(
            client, m.project, m.feature, "fix/separate-delivery",
            separate_head, original_head, state["status_sha256"], state["index_sha256"],
        )
        assert restored.get("outcome") == "passed", restored
        assert run(m.root, "rev-parse", "refs/heads/fix/separate-delivery") == separate_head
        assert_preserved(m)
    assert m.metadata_path.read_bytes() == registry_before
    assert (m.root / ".git/config").read_bytes() == origin_before
    assert m.published == [m.target]


def test_import_exact_main_preserves_existing_feature_and_origin(managed):
    m = managed
    config = (m.root / ".git/config").read_bytes()
    result = fetch(m)
    assert result["ok"], result
    receipt = result["result"]
    assert receipt["tracking_postcondition_reconciled"] is False
    assert receipt["job_id"] is None
    assert receipt["execution_duration_ms"] is None
    assert receipt["feature_head"] == m.head
    assert receipt["source_project"] == "source-project"
    assert receipt["owner"] == "owner" and receipt["repo"] == "repo"
    assert receipt["fetched_head"] == m.target
    assert run(m.root, "rev-parse", "refs/remotes/origin/main") == m.target
    assert (m.root / ".git/config").read_bytes() == config
    assert not (m.root / ".git/FETCH_HEAD").exists()
    assert "sensitive-test-token" not in str(result)
    assert_preserved(m)
    assert fetch(m)["ok"]  # repeat imports do not duplicate or rewrite history
    assert_preserved(m)


@pytest.mark.parametrize("expected", [None, "a" * 40])
def test_expected_base_is_mandatory_and_exact(managed, expected):
    result = fetch(managed, expected=expected)
    assert not result["ok"]
    assert result["error"]["code"] in {"INVALID_INPUT", "HEAD_MISMATCH"}
    assert managed.published == []
    assert_preserved(managed)


@pytest.mark.parametrize(
    "change", ["source_project", "base_sha", "branch", "root", "project_id", "version"]
)
def test_lineage_tampering_is_rejected_before_fetch(managed, change):
    managed.metadata[change] = 999 if change == "version" else "foreign"
    managed.metadata_path.write_text(json.dumps(managed.metadata))
    result = fetch(managed)
    assert not result["ok"]
    assert managed.published == []
    assert_preserved(managed)


def test_unrelated_local_bundle_is_not_a_trust_anchor(managed):
    run(managed.root, "remote", "set-url", "origin", "/tmp/unregistered.bundle")
    result = fetch(managed)
    assert not result["ok"] and result["error"]["code"] == "GIT_REMOTE_NOT_ALLOWED"
    assert not managed.published
    assert_preserved(managed)


def test_feature_import_requires_exact_remote_feature_sha(managed):
    # Supplying the main SHA while naming the feature is never sufficient.
    result = fetch(managed, branch=managed.feature)
    assert not result["ok"] and result["error"]["code"] == "HEAD_MISMATCH"
    assert not managed.published
    assert_preserved(managed)


def test_other_non_default_remote_branch_is_rejected(managed):
    result = fetch(managed, branch="unreviewed-remote-branch")
    assert not result["ok"] and result["error"]["code"] == "GIT_REMOTE_NOT_ALLOWED"
    assert not managed.published
    assert_preserved(managed)


def _advance_remote_feature(m):
    run(m.upstream, "checkout", "-q", m.feature)
    newer_head = commit(m.upstream, "remote-feature.txt", "reviewed remote work\n")
    run(m.upstream, "checkout", "-q", "main")
    return newer_head


def test_feature_fast_forward_import_does_not_touch_local_branch_or_origin(managed):
    m = managed
    remote_head = _advance_remote_feature(m)
    original_config = (m.root / ".git/config").read_bytes()
    original_index = (m.root / ".git/index").read_bytes()
    result = fetch(m, branch=m.feature, expected=remote_head)
    assert result["ok"], result
    receipt = result["result"]
    assert receipt["import_mode"] == "managed_candidate_feature_fast_forward"
    assert receipt["feature_head"] == m.head
    assert receipt["fetched_head"] == remote_head
    assert receipt["remote_head"] == remote_head
    assert receipt["local_ref"] == f"refs/remotes/origin/{m.feature}"
    assert run(m.root, "rev-parse", receipt["local_ref"]) == remote_head
    assert (m.root / ".git/config").read_bytes() == original_config
    assert (m.root / ".git/index").read_bytes() == original_index
    assert not (m.root / ".git/FETCH_HEAD").exists()
    assert "sensitive-test-token" not in str(result)
    assert_preserved(m)
    assert fetch(m, branch=m.feature, expected=remote_head)["ok"]
    # Existing Git refresh tool can now safely fast-forward from local to remote.
    run(m.root, "reset", "--keep", remote_head)
    assert run(m.root, "rev-parse", "HEAD") == remote_head
    assert (m.root / "remote-feature.txt").read_text() == "reviewed remote work\n"
    # The default-branch import no longer rejects feature-head mismatch.
    assert fetch(m)["ok"]
    assert run(m.root, "rev-parse", "refs/remotes/origin/main") == m.target


def test_feature_import_rejects_diverged_or_rewound_remote_head(managed):
    m = managed
    run(m.upstream, "checkout", "-qb", "alternate", m.base)
    diverged = commit(m.upstream, "alternate.txt", "forced unrelated remote change\n")
    run(m.upstream, "update-ref", f"refs/heads/{m.feature}", diverged)
    run(m.upstream, "checkout", "-q", "main")
    result = fetch(m, branch=m.feature, expected=diverged)
    assert not result["ok"]
    assert result["error"]["code"] == "GIT_NON_FAST_FORWARD"
    assert result["error"]["details"]["stage"] == "feature_fast_forward"
    assert git._read_ref(m.root, f"refs/remotes/origin/{m.feature}") is None
    assert_preserved(m)


def test_feature_import_rejects_changed_remote_lease_during_publication(managed, monkeypatch):
    m = managed
    remote_head = _advance_remote_feature(m)
    def racing_publish(*args):
        result = m.publish(*args)
        run(m.upstream, "checkout", "-q", m.feature)
        commit(m.upstream, "race.txt", "remote advanced again\n")
        run(m.upstream, "checkout", "-q", "main")
        return result

    monkeypatch.setattr(agent_sources, "materialize_trusted_remote_bundle", racing_publish)
    result = fetch(m, branch=m.feature, expected=remote_head)
    assert not result["ok"] and result["error"]["code"] == "HEAD_MISMATCH"
    assert git._read_ref(m.root, f"refs/remotes/origin/{m.feature}") is None
    assert_preserved(m)


def test_feature_import_rechecks_default_branch_lease(managed, monkeypatch):
    m = managed
    remote_head = _advance_remote_feature(m)

    def move_default_after_publication(*args):
        published = m.publish(*args)
        commit(m.upstream, "main-race.txt", "new default after preflight\n")
        return published

    monkeypatch.setattr(
        agent_sources, "materialize_trusted_remote_bundle", move_default_after_publication
    )
    result = fetch(m, branch=m.feature, expected=remote_head)
    assert not result["ok"] and result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["stage"] == "remote_lease_recheck"
    assert git._read_ref(m.root, f"refs/remotes/origin/{m.feature}") is None
    assert_preserved(m)


def test_feature_import_refuses_symbolic_tracking_alias(managed):
    m = managed
    remote_head = _advance_remote_feature(m)
    alias_target = "refs/heads/unrelated"
    run(m.root, "update-ref", alias_target, m.base)
    run(m.root, "symbolic-ref", f"refs/remotes/origin/{m.feature}", alias_target)
    result = fetch(m, branch=m.feature, expected=remote_head)
    assert not result["ok"] and result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert run(m.root, "rev-parse", alias_target) == m.base
    assert run(m.root, "symbolic-ref", f"refs/remotes/origin/{m.feature}") == alias_target
    assert m.published == []
    assert_preserved(m)


def test_feature_import_rejects_dirty_candidate_even_when_remote_fast_forward(managed):
    m = managed
    remote_head = _advance_remote_feature(m)
    (m.root / "unfinished.txt").write_text("uncommitted\n")
    result = fetch(m, branch=m.feature, expected=remote_head)
    assert not result["ok"] and result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert m.published == []
    assert git._read_ref(m.root, f"refs/remotes/origin/{m.feature}") is None


def test_dirty_candidate_is_rejected_without_publishing(managed):
    (managed.root / "untracked.txt").write_text("unfinished")
    result = fetch(managed)
    assert not result["ok"] and result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert not managed.published
    assert run(managed.root, "rev-parse", "HEAD") == managed.head


def test_default_import_preserves_clean_local_commits_ahead_of_remote_feature(managed):
    m = managed
    m.head = commit(m.root, "unpublished.txt", "preserve local feature work\n")
    original_index = (m.root / ".git/index").read_bytes()
    original_config = (m.root / ".git/config").read_bytes()

    result = fetch(m)

    assert result["ok"], result
    receipt = result["result"]
    assert receipt["remote_feature_head"] == run(m.upstream, "rev-parse", f"refs/heads/{m.feature}")
    assert receipt["feature_head_relation"] == "local_ahead"
    assert receipt["feature_head"] == m.head
    assert run(m.root, "rev-parse", "refs/remotes/origin/main") == m.target
    assert (m.root / "unpublished.txt").read_text() == "preserve local feature work\n"
    assert (m.root / ".git/index").read_bytes() == original_index
    assert (m.root / ".git/config").read_bytes() == original_config
    assert_preserved(m)
    assert fetch(m)["ok"]

    # Normal guarded merge can now combine the published main and all local work.
    run(
        m.root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "merge",
        "--no-edit",
        "refs/remotes/origin/main",
    )
    run(m.root, "merge-base", "--is-ancestor", m.head, "HEAD")
    run(m.root, "merge-base", "--is-ancestor", m.target, "HEAD")
    assert (m.root / "unpublished.txt").read_text() == "preserve local feature work\n"


@pytest.mark.parametrize("status", [404, 403, 500])
@pytest.mark.parametrize("feature_import", [False, True])
def test_missing_feature_lease_is_absence_aware(managed, monkeypatch, status, feature_import):
    import httpx

    m = managed
    original = git._gitea_get
    feature_path = "/repos/owner/repo/branches/fix%2Fexisting-work"

    def api(path, *, token):
        if path == feature_path:
            request = httpx.Request("GET", "https://git.example.com" + path)
            response = httpx.Response(status, request=request)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise RuntimeError("GIT_PUSH_FAILED") from exc
        return original(path, token=token)

    monkeypatch.setattr(git, "_gitea_get", api)
    result = fetch(m, branch=m.feature if feature_import else "main",
                   expected=m.head if feature_import else m.target)
    if status == 404 and not feature_import:
        assert result["ok"], result
        assert result["result"]["remote_feature_head"] is None
        assert result["result"]["feature_head_relation"] == "remote_feature_absent"
        assert git._read_ref(m.root, "refs/remotes/origin/main") == m.target
    else:
        assert not result["ok"], result
        assert m.published == []
        assert git._read_ref(m.root, "refs/remotes/origin/main") == m.base
        if status == 404:
            assert result["error"]["code"] == "SOURCE_REF_NOT_AVAILABLE"
    assert_preserved(m)


@pytest.mark.parametrize("initially_absent", [False, True])
def test_feature_presence_change_invalidates_default_import(managed, monkeypatch, initially_absent):
    import httpx

    m = managed
    original = git._gitea_get
    absent = initially_absent

    def api(path, *, token):
        if absent and path.endswith("/branches/fix%2Fexisting-work"):
            request = httpx.Request("GET", "https://git.example.com" + path)
            response = httpx.Response(404, request=request)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise RuntimeError("GIT_PUSH_FAILED") from exc
        return original(path, token=token)

    def publish(*args):
        nonlocal absent
        result = m.publish(*args)
        absent = not absent
        return result

    monkeypatch.setattr(git, "_gitea_get", api)
    monkeypatch.setattr(agent_sources, "materialize_trusted_remote_bundle", publish)
    result = fetch(m)
    assert not result["ok"], result
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["stage"] == "remote_lease_recheck"
    assert result["error"]["details"]["tracking_ref_update_attempted"] is False
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.base
    assert_preserved(m)


def test_default_import_rejects_divergent_remote_feature_even_if_local_clean(managed):
    m = managed
    m.head = commit(m.root, "unpublished.txt", "local commit\n")
    run(m.upstream, "checkout", "-qb", "alternate", m.base)
    diverged = commit(m.upstream, "divergent.txt", "different remote feature\n")
    run(m.upstream, "update-ref", f"refs/heads/{m.feature}", diverged)
    run(m.upstream, "checkout", "-q", "main")

    result = fetch(m)

    assert not result["ok"]
    assert result["error"]["code"] == "GIT_NON_FAST_FORWARD"
    assert result["error"]["details"]["stage"] == "remote_feature_ancestry"
    assert not m.published
    assert run(m.root, "rev-parse", "refs/remotes/origin/main") == m.base
    assert_preserved(m)


@pytest.mark.parametrize("race", ["remote_base", "remote_feature", "local_head", "tracking_ref"])
def test_races_do_not_overwrite_refs_or_existing_work(managed, monkeypatch, race):
    m = managed
    raced = None

    def publish(*args):
        nonlocal raced
        result = m.publish(*args)
        if race == "remote_base":
            raced = commit(m.upstream, "other.txt", "other")
        elif race == "remote_feature":
            run(m.upstream, "update-ref", f"refs/heads/{m.feature}", m.base)
        elif race == "local_head":
            raced = commit(m.root, "other.txt", "other")
        else:
            raced = m.head
            run(m.root, "update-ref", "refs/remotes/origin/main", m.head)
        return result

    monkeypatch.setattr(agent_sources, "materialize_trusted_remote_bundle", publish)
    result = fetch(m)
    assert not result["ok"], result
    assert result["error"]["code"] in {"HEAD_MISMATCH", "WORKSPACE_CONTENDED"}
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""
    assert run(m.root, "rev-parse", "HEAD") == (raced if race == "local_head" else m.head)
    tracking = git._read_ref(m.root, "refs/remotes/origin/main")
    assert tracking == (m.head if race == "tracking_ref" else m.base)
    # origin/main from the initial bundle stays at base on all rejected imports.


@pytest.mark.parametrize("failure", ["publisher", "partial_fetch", "fetch_timeout", "wrong_commit"])
def test_failed_import_leaves_no_staging_ref_or_tracking_advance(managed, monkeypatch, failure):
    m = managed
    original = git._run_git

    def broken(argv, *, cwd, env=None, timeout=60):
        if len(argv) > 1 and argv[1] == "fetch":
            staging = argv[-1].split(":", 1)[1]
            original(["git", "update-ref", staging, m.head], cwd=cwd)
            if failure == "fetch_timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if failure == "wrong_commit":
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", "sensitive-test-token")
        return original(argv, cwd=cwd, env=env, timeout=timeout)

    if failure == "publisher":

        def fail(*args):
            raise agent_sources.ManagedSourceBundleError("sensitive-test-token")

        monkeypatch.setattr(agent_sources, "materialize_trusted_remote_bundle", fail)
    else:
        monkeypatch.setattr(git, "_run_git", broken)
    result = fetch(m)
    assert not result["ok"]
    assert "sensitive-test-token" not in str(result)
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.base
    assert_preserved(m)


def test_import_can_be_explicitly_merged_without_losing_existing_history(managed):
    m = managed
    assert fetch(m)["ok"]
    assert_preserved(m)
    run(
        m.root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "merge",
        "--no-edit",
        "refs/remotes/origin/main",
    )
    run(m.root, "merge-base", "--is-ancestor", m.head, "HEAD")
    run(m.root, "merge-base", "--is-ancestor", m.target, "HEAD")
    assert (m.root / "README.md").read_text() == "new main\n"
    assert (m.root / "feature.txt").read_text() == "keep existing work\n"


def test_atomic_publish_rejects_feature_commit_race(managed, monkeypatch):
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish
    changed = []

    def raced(*args):
        changed.append(commit(m.root, "last-second.txt", "preserve this"))
        return original(*args)

    monkeypatch.setattr(fetcher, "_publish", raced)
    result = fetch(m)
    assert not result["ok"] and result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.base
    assert run(m.root, "rev-parse", "HEAD") == changed[0]
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""


@pytest.mark.parametrize("other_writer", [False, True])
def test_postpublish_race_restores_only_its_own_exact_ref(managed, monkeypatch, other_writer):
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish

    def raced(*args):
        result = original(*args)
        assert result
        if other_writer:
            run(m.root, "update-ref", "refs/remotes/origin/main", m.head)
        else:
            (m.root / "unfinished.txt").write_text("preserve external work")
        return result

    monkeypatch.setattr(fetcher, "_publish", raced)
    result = fetch(m)
    assert not result["ok"]
    assert git._read_ref(m.root, "refs/remotes/origin/main") == (m.head if other_writer else m.base)
    assert run(m.root, "rev-parse", "HEAD") == m.head
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""


def test_removed_source_registration_fails_closed(managed, monkeypatch):
    from app.workspace.policy import WorkspacePolicyError

    registry = get_registry()
    original = registry.project_info

    def info(project):
        if project == "source-project":
            raise WorkspacePolicyError("unregistered source")
        return original(project)

    monkeypatch.setattr(registry, "project_info", info)
    result = fetch(managed)
    assert not result["ok"] and result["error"]["code"] == "GIT_REMOTE_NOT_ALLOWED"
    assert not managed.published
    assert_preserved(managed)


@pytest.mark.parametrize("base", [True, {}, []])
def test_malformed_metadata_is_typed_failure(managed, base):
    managed.metadata["base_sha"] = base
    managed.metadata_path.write_text(json.dumps(managed.metadata))
    result = fetch(managed)
    assert not result["ok"]
    assert not managed.published
    assert_preserved(managed)


def test_two_concurrent_imports_preserve_one_feature_history(managed):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: fetch(managed), range(2)))
    assert all(result["ok"] for result in results), results
    assert git._read_ref(managed.root, "refs/remotes/origin/main") == managed.target
    assert_preserved(managed)


def test_candidate_git_receives_no_transport_credentials_and_keeps_indexes(managed, monkeypatch):
    m = managed
    candidate_index = (m.root / ".git/index").read_bytes()
    source_index = (m.source / ".git/index").read_bytes()
    original = subprocess.run
    environments = []

    def observed(argv, *args, **kwargs):
        if Path(kwargs.get("cwd", ".")) == m.root:
            environment = kwargs.get("env")
            assert isinstance(environment, dict)
            assert "GITEA_TOKEN" not in environment
            assert "GIT_PASSWORD" not in environment
            assert "GIT_ASKPASS" not in environment
            assert "sensitive-test-token" not in str(environment)
            assert "sensitive-test-token" not in str(argv)
            environments.append(environment)
        return original(argv, *args, **kwargs)

    with monkeypatch.context() as scope:
        scope.setattr(subprocess, "run", observed)
        result = fetch(m)
    assert result["ok"], result
    assert environments
    assert (m.root / ".git/index").read_bytes() == candidate_index
    assert (m.source / ".git/index").read_bytes() == source_index
    assert_preserved(m)


@pytest.mark.parametrize("race", [False, True])
def test_symbolic_tracking_ref_never_updates_a_local_branch(managed, monkeypatch, race):
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    other = "refs/heads/independent-work"
    tracking = "refs/remotes/origin/main"
    run(m.root, "update-ref", other, m.base)
    if race:
        original = fetcher._publish

        def aliased(*args):
            run(m.root, "symbolic-ref", tracking, other)
            return original(*args)

        monkeypatch.setattr(fetcher, "_publish", aliased)
    else:
        run(m.root, "symbolic-ref", tracking, other)
    result = fetch(m)
    assert run(m.root, "rev-parse", other) == m.base
    assert not result["ok"]
    assert run(m.root, "rev-parse", "HEAD") == m.head


def test_temporary_ref_cleanup_does_not_delete_a_symbolic_target(managed, monkeypatch):
    m = managed
    other = "refs/heads/independent-work"
    original = git._run_git

    def aliased(argv, *, cwd, env=None, timeout=60):
        result = original(argv, cwd=cwd, env=env, timeout=timeout)
        if len(argv) > 1 and argv[1] == "fetch":
            staging = argv[-1].split(":", 1)[1]
            run(m.root, "update-ref", other, m.target)
            run(m.root, "symbolic-ref", staging, other)
        return result

    monkeypatch.setattr(git, "_run_git", aliased)
    assert fetch(m)["ok"]
    assert run(m.root, "rev-parse", other) == m.target
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""


def test_rollback_preserves_a_concurrent_symbolic_tracking_ref(managed, monkeypatch):
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish
    other = "refs/heads/independent-work"
    tracking = "refs/remotes/origin/main"

    def aliased(*args):
        result = original(*args)
        assert result
        run(m.root, "update-ref", other, m.target)
        run(m.root, "symbolic-ref", tracking, other)
        (m.root / "unfinished.txt").write_text("external work")
        return result

    monkeypatch.setattr(fetcher, "_publish", aliased)
    assert not fetch(m)["ok"]
    assert run(m.root, "rev-parse", other) == m.target
    assert run(m.root, "symbolic-ref", tracking) == other


@pytest.mark.parametrize("postpublish_race", [False, True])
def test_import_missing_tracking_ref_and_exact_rollback(managed, monkeypatch, postpublish_race):
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    tracking = "refs/remotes/origin/main"
    run(m.root, "update-ref", "refs/remotes/origin/source", m.base)
    run(m.root, "update-ref", "-d", tracking)
    assert git._read_ref(m.root, tracking) is None
    if postpublish_race:
        original = fetcher._publish

        def dirty(*args):
            result = original(*args)
            assert result
            (m.root / "external.txt").write_text("preserve external work")
            return result

        monkeypatch.setattr(fetcher, "_publish", dirty)
    result = fetch(m)
    if postpublish_race:
        assert not result["ok"], result
        assert git._read_ref(m.root, tracking) is None
        assert (m.root / "external.txt").read_text() == "preserve external work"
    else:
        assert result["ok"], result
        assert result["result"]["previous_head"] is None
        assert git._read_ref(m.root, tracking) == m.target
    assert git._read_ref(m.root, "refs/remotes/origin/source") == m.base
    assert run(m.root, "rev-parse", "HEAD") == m.head
    assert run(m.root, "for-each-ref", "refs/mcp-fetch") == ""


def test_lost_update_ref_ack_after_commit_is_reconciled_without_retry(managed, monkeypatch):
    """The update-ref transaction can commit even if its exit status is lost."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish
    calls = 0

    def committed_but_reported_failure(*args):
        nonlocal calls
        calls += 1
        assert original(*args)  # the exact CAS really committed
        return False  # caller loses the commit acknowledgment

    monkeypatch.setattr(fetcher, "_publish", committed_but_reported_failure)
    result = fetch(m)
    assert result["ok"], result
    assert calls == 1  # no blind second update-ref
    assert result["result"]["remote_head"] == m.target
    assert result["result"]["tracking_postcondition_reconciled"] is True
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.target
    assert_preserved(m)


def test_lost_update_ref_timeout_after_commit_is_reconciled(managed, monkeypatch):
    """An ambiguous TimeoutExpired is decided by the exact durable ref state."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish
    calls = 0

    def committed_but_timed_out(*args):
        nonlocal calls
        calls += 1
        assert original(*args)
        raise subprocess.TimeoutExpired(cmd=["git", "update-ref"], timeout=30)

    monkeypatch.setattr(fetcher, "_publish", committed_but_timed_out)
    result = fetch(m)
    assert result["ok"], result
    assert calls == 1
    assert result["result"]["tracking_postcondition_reconciled"] is True
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.target
    assert_preserved(m)


def test_failed_update_ref_without_commit_is_not_mistaken_for_success(managed, monkeypatch):
    """A definitive non-commit leaves the old ref and the caller gets an error."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    before = git._read_ref(m.root, "refs/remotes/origin/main")
    calls = 0

    def never_committed(*_args):
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr(fetcher, "_publish", never_committed)
    result = fetch(m)
    assert not result["ok"]
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert calls == 1
    assert git._read_ref(m.root, "refs/remotes/origin/main") == before
    assert_preserved(m)


def test_ambiguous_update_ref_with_nonmatching_tracking_ref_fails_closed(
    managed, monkeypatch
):
    """Do not report success or overwrite a concurrent, nonmatching ref."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    other = git._read_ref(m.root, "refs/remotes/origin/main")
    assert other == m.base

    def mismatched_commit(*_args):
        run(m.root, "update-ref", "refs/remotes/origin/main", m.head)
        return False

    monkeypatch.setattr(fetcher, "_publish", mismatched_commit)
    result = fetch(m)
    assert not result["ok"]
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.head
    assert_preserved(m)


def test_lost_ack_with_remote_lease_drift_does_not_claim_success(managed, monkeypatch):
    """A committed local ref is not enough when the Gitea lease has changed."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original = fetcher._publish
    calls = 0

    def committed_with_remote_move(*args):
        nonlocal calls
        calls += 1
        assert original(*args)
        commit(m.upstream, "later.txt", "remote default branch advanced\n")
        return False

    monkeypatch.setattr(fetcher, "_publish", committed_with_remote_move)
    result = fetch(m)
    assert not result["ok"]
    assert result["error"]["code"] == "HEAD_MISMATCH"
    assert result["error"]["details"]["stage"] == "tracking_reconciliation"
    assert result["error"]["details"]["tracking_ref_update_attempted"] is True
    assert calls == 1
    # Preserve the already-committed exact ref; no speculative rollback/replay.
    assert git._read_ref(m.root, "refs/remotes/origin/main") == m.target
    assert_preserved(m)


def test_publish_oserror_before_commit_preserves_previous_tracking_ref(
    managed, monkeypatch
):
    """A failed command cannot be retried blindly when no commit is proven."""
    from examples.mcp_server import candidate_fetch as fetcher

    m = managed
    original_ref = git._read_ref(m.root, "refs/remotes/origin/main")
    calls = 0

    def failed_before_commit(*_args):
        nonlocal calls
        calls += 1
        raise OSError("lost child process before commit")

    monkeypatch.setattr(fetcher, "_publish", failed_before_commit)
    result = fetch(m)
    assert not result["ok"]
    assert result["error"]["code"] == "WORKSPACE_CONTENDED"
    assert result["error"]["details"]["stage"] == "tracking_reconciliation"
    assert calls == 1
    assert git._read_ref(m.root, "refs/remotes/origin/main") == original_ref
    assert_preserved(m)
