"""Exact manual release admission and unchanged push/PR trust boundaries."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import ci_manual_release_guard as guard


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "master")
    git(source, "config", "user.name", "Fixture")
    git(source, "config", "user.email", "fixture@example.invalid")
    (source / "file").write_text("initial")
    git(source, "add", "file")
    git(source, "commit", "-qm", "initial")
    sha = git(source, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(source), str(checkout))
    env = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_SHA": sha,
        "MANUAL_RELEASE_EXPECTED_SHA": sha,
        "GITHUB_SERVER_URL": "https://git.example.invalid",
    }
    return source, checkout, env


def test_exact_master_event_and_checkout_pass_both_gates(repo):
    _, checkout, env = repo
    assert guard.validate(checkout, env, tracking_only=True) == env["GITHUB_SHA"]
    assert guard.validate(checkout, env) == env["GITHUB_SHA"]


@pytest.mark.parametrize(("key", "value"), [
    ("GITHUB_EVENT_NAME", "pull_request"),
    ("GITHUB_EVENT_NAME", "push"),
    ("GITHUB_REF", "refs/heads/feature"),
    ("GITHUB_REF", "refs/tags/master"),
    ("GITHUB_SERVER_URL", "https://github.com"),
    ("GITHUB_SERVER_URL", ""),
    ("MANUAL_RELEASE_EXPECTED_SHA", ""),
    ("MANUAL_RELEASE_EXPECTED_SHA", "A" * 40),
    ("MANUAL_RELEASE_EXPECTED_SHA", "a" * 40),
    ("MANUAL_RELEASE_EXPECTED_SHA", "master"),
    ("GITHUB_SHA", "b" * 40),
])
def test_untrusted_event_ref_and_expected_revision_refused(repo, key, value):
    _, checkout, env = repo
    with pytest.raises(ValueError, match="exact Gitea master"):
        guard.validate(checkout, {**env, key: value})


def test_live_master_advance_refuses_stale_dispatch(repo):
    source, checkout, env = repo
    (source / "file").write_text("advanced")
    git(source, "commit", "-qam", "advance")
    # Initial scope snapshot is not the final mutation-boundary check.
    assert guard.validate(checkout, env, tracking_only=True) == env["GITHUB_SHA"]
    with pytest.raises(ValueError, match="master changed"):
        guard.validate(checkout, env)
    git(checkout, "fetch", "-q", "origin")
    with pytest.raises(ValueError, match="master changed"):
        guard.validate(checkout, env, tracking_only=True)


def test_wrong_checkout_and_unavailable_remote_refuse(repo):
    source, checkout, env = repo
    git(checkout, "remote", "set-url", "origin", str(source / "absent"))
    with pytest.raises(ValueError, match="Git evidence unavailable"):
        guard.validate(checkout, env)
    git(checkout, "config", "user.name", "Fixture")
    git(checkout, "config", "user.email", "fixture@example.invalid")
    (checkout / "file").write_text("local")
    git(checkout, "commit", "-qam", "local")
    with pytest.raises(ValueError, match="checkout differs"):
        guard.validate(checkout, env, tracking_only=True)


def test_workflow_uses_same_serialized_release_pipeline_and_rechecks_before_mutations():
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
    )
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"expected_sha", "overlay_image_id", "overlay_base_digest"}
    for name in ("overlay_image_id", "overlay_base_digest"):
        assert inputs[name]["type"] == "string"
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == ""
    assert inputs["expected_sha"]["type"] == "string"
    assert inputs["expected_sha"]["required"] is True
    assert workflow["concurrency"]["group"] == "${{ github.workflow }}-${{ github.ref }}"
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.ref != 'refs/heads/master' }}"
    jobs = workflow["jobs"]
    assert jobs["build-and-push"]["needs"] == ["scope"]
    assert jobs["deploy"]["needs"] == ["build-and-push"]
    assert jobs["host-smoke"]["needs"] == ["deploy"]
    for job in ("build-and-push", "deploy", "host-smoke"):
        condition = jobs[job]["if"]
        assert "github.event_name == 'push'" in condition
        assert "github.event_name == 'workflow_dispatch'" in condition
        assert "github.ref == 'refs/heads/master'" in condition
        assert "inputs.expected_sha == github.sha" in condition
        assert "github.server_url != 'https://github.com'" in condition
    scope = jobs["scope"]["steps"]
    admission = next(s for s in scope if s.get("name") == "Admit exact manual release")
    assert admission["if"] == "github.event_name == 'workflow_dispatch'"
    assert admission["env"] == {"MANUAL_RELEASE_EXPECTED_SHA": "${{ inputs.expected_sha }}"}
    assert admission["run"] == "python3 scripts/ci_manual_release_guard.py --tracking-only"
    for job, boundary, mutation in (
        ("build-and-push", "Recheck manual release master before registry access",
         "Log in to the Gitea container registry"),
        ("build-and-push", "Recheck manual release master before publishing images",
         "Push web-ssh-gateway image"),
        ("deploy", "Recheck manual release master before registry access",
         "Log in to the Gitea container registry"),
        ("deploy", "Recheck manual release master before production deployment",
         "Deploy, smoke-test, roll back on failure"),
    ):
        steps = jobs[job]["steps"]
        names = [s.get("name") for s in steps]
        assert names.index(boundary) < names.index(mutation)
        step = steps[names.index(boundary)]
        assert step["if"] == "github.event_name == 'workflow_dispatch'"
        assert step["run"] == "python3 scripts/ci_manual_release_guard.py"
        assert step["env"] == admission["env"]
    for step in jobs["build-and-push"]["steps"]:
        if step.get("name", "").startswith("Push ") or step.get("name") == "Log in to the Gitea container registry":
            assert "pull_request" not in step["if"]
            assert "github.ref == 'refs/heads/master'" in step["if"]
            assert "inputs.expected_sha == github.sha" in step["if"]
