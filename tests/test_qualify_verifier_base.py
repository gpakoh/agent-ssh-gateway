from __future__ import annotations

import json
import subprocess

import pytest

from scripts import deploy_state
from scripts import qualify_verifier_base as qualifier

DIGEST = "a" * 64
BASE = qualifier.REPOSITORY + "@sha256:" + DIGEST
IMAGE = "sha256:" + "b" * 64
STATE = {
    "gateway_image": "gateway",
    "mcp_server_image": "mcp",
    "sshd_image": BASE,
    "deploy_sha": "c" * 40,
    "deployed_at": "2026-12-14T12:00:00Z",
}


def _rows(image=IMAGE, base=BASE, health="healthy", second_generation="e" * 64):
    return "\n".join(
        f"/{name} {generation} {image} {base} running {health}"
        for name, generation in zip(qualifier.SERVICES, ("d" * 64, second_generation), strict=True)
    )


def test_pr_selects_exact_current_base_and_rechecks_state_and_generations():
    reads = []
    calls = []

    def read():
        reads.append(True)
        return STATE.copy()

    def run(argv):
        calls.append(argv)
        if argv[1] == "image":
            assert argv[-1] == BASE
            return IMAGE + " " + json.dumps([BASE])
        assert argv[1] == "container"
        assert tuple(argv[-2:]) == qualifier.SERVICES
        return _rows()

    assert qualifier.select_base("pull_request", "", read_state=read, run=run) == BASE
    assert len(reads) == 3
    assert [argv[1] for argv in calls] == ["image", "container", "image", "container"]


@pytest.mark.parametrize("damage", [
    "wrong_repo", "mutable_ref", "bad_sha", "state_drift", "image_drift",
    "no_repo_digest", "wrong_config", "wrong_image", "unhealthy",
    "duplicate_generation", "generation_drift", "missing_executor",
    "malformed_output", "daemon_error", "timeout",
])
def test_pr_refuses_untrusted_or_changed_base(damage):
    state = STATE.copy()
    reads = 0
    images = 0
    snapshots = 0

    def read():
        nonlocal reads
        reads += 1
        value = state.copy()
        if damage == "wrong_repo":
            value["sshd_image"] = "elsewhere/sshd@sha256:" + DIGEST
        elif damage == "mutable_ref":
            value["sshd_image"] = qualifier.REPOSITORY + ":latest"
        elif damage == "bad_sha":
            value["deploy_sha"] = "master"
        elif damage == "state_drift" and reads > 1:
            value["deploy_sha"] = "f" * 40
        return value

    def run(argv):
        nonlocal images, snapshots
        if damage == "daemon_error":
            raise subprocess.CalledProcessError(1, argv)
        if damage == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        if argv[1] == "image":
            images += 1
            if damage == "malformed_output":
                return "unexpected"
            image = "sha256:" + "f" * 64 if damage == "image_drift" and images > 1 else IMAGE
            return image + " " + json.dumps([] if damage == "no_repo_digest" else [BASE])
        snapshots += 1
        if damage == "wrong_config":
            return _rows(base=qualifier.REPOSITORY + ":latest")
        if damage == "wrong_image":
            return _rows(image="sha256:" + "f" * 64)
        if damage == "unhealthy":
            return _rows(health="starting")
        if damage == "duplicate_generation":
            return _rows(second_generation="d" * 64)
        if damage == "generation_drift" and snapshots > 1:
            return _rows(second_generation="f" * 64)
        if damage == "missing_executor":
            return _rows().splitlines()[0]
        return _rows()

    with pytest.raises((ValueError, subprocess.SubprocessError)):
        qualifier.select_base("pull_request", "", read_state=read, run=run)


@pytest.mark.parametrize("event,digest", [
    ("workflow_dispatch", ""), ("workflow_dispatch", "latest"),
    ("workflow_dispatch", "sha256:" + DIGEST), ("workflow_dispatch", "A" * 64),
    ("pull_request", DIGEST), ("push", ""),
])
def test_no_implicit_or_untrusted_manual_base(event, digest):
    def forbidden(*_args):
        pytest.fail("invalid inputs must not touch state or Docker")

    with pytest.raises(ValueError):
        qualifier.select_base(event, digest, read_state=forbidden, run=forbidden)


def test_manual_requires_explicit_local_digest_without_touching_live_state():
    def forbidden():
        pytest.fail("manual qualification of previously admitted digest must not depend on live state")

    def run(argv):
        assert argv == [
            "docker", "image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", BASE,
        ]
        return IMAGE + " " + json.dumps([BASE])

    assert qualifier.select_base("workflow_dispatch", DIGEST, read_state=forbidden, run=run) == BASE
    with pytest.raises(ValueError, match="registry digest"):
        qualifier.select_base(
            "workflow_dispatch", DIGEST, read_state=forbidden, run=lambda _: IMAGE + " []",
        )


def test_read_state_requires_private_admitted_receipt(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setattr(qualifier, "STATE_DIR", str(state_dir))
    with pytest.raises(ValueError, match="admitted deployment"):
        qualifier._read_state()
    fd = deploy_state._directory(str(state_dir))
    try:
        deploy_state._write(fd, STATE)
    finally:
        qualifier.os.close(fd)
    assert qualifier._read_state() == STATE
    (state_dir / deploy_state.NAME).chmod(0o644)
    with pytest.raises(deploy_state.UntrustedState):
        qualifier._read_state()


def test_docker_warning_is_not_admission_evidence(monkeypatch):
    def run(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 0, "valid-looking-output", "private diagnostic")

    monkeypatch.setattr(qualifier.subprocess, "run", run)
    with pytest.raises(ValueError, match="unexpected Docker diagnostic"):
        qualifier._run(["docker", "image", "inspect", BASE])
