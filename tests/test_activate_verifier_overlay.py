from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from scripts import activate_verifier_overlay as activation

BASE = "registry.invalid/sshd@sha256:" + "a" * 64
IMAGE = "sha256:" + "b" * 64
SHA = "c" * 40


@pytest.mark.parametrize("image,base,valid", [
    (IMAGE, "a" * 64, True),
    ("disabled", "a" * 64, True),
    ("image:latest", "a" * 64, False),
    (IMAGE, "", False),
    (IMAGE, "sha256:" + "a" * 64, False),
    ("", "a" * 64, False),
])
def test_exact_activation_inputs(image, base, valid):
    if valid:
        assert activation.activation_pins(image, base, BASE) == (
            ("", "") if image == "disabled" else (image, BASE)
        )
    else:
        with pytest.raises(activation.ActivationError):
            activation.activation_pins(image, base, BASE)


def test_manual_overlay_job_cannot_fall_through_to_build():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["overlay_image_id"]["default"] == ""
    assert inputs["overlay_base_digest"]["default"] == ""
    jobs = workflow["jobs"]
    assert "!inputs.overlay_image_id && !inputs.overlay_base_digest" in jobs["build-and-push"]["if"]
    job = jobs["activate-verifier-overlay"]
    assert job["needs"] == ["scope"]
    assert "(inputs.overlay_image_id || inputs.overlay_base_digest)" in job["if"]
    assert "inputs.expected_sha == github.sha" in job["if"]
    assert all(mount.endswith(":ro") for mount in job["container"]["volumes"])
    assert job["steps"][-1]["run"] == "bash scripts/deploy-from-registry.sh --activate-verifier-overlay"
    script = (root / "scripts/deploy-from-registry.sh").read_text()
    boundary = script.index("python3 -m scripts.activate_verifier_overlay")
    assert boundary < script.index('docker pull "$GATEWAY_REPO:$DEPLOY_TAG"')
    assert "exit $?" in script[boundary:script.index('docker pull "$GATEWAY_REPO:$DEPLOY_TAG"')]


def _registry_base_compose(root):
    """The exact BASE_COMPOSE value deploy-from-registry.sh passes in."""
    import re

    text = (root / "scripts" / "deploy-from-registry.sh").read_text(encoding="utf-8")
    match = re.search(r'^BASE_COMPOSE="([^"]+)"$', text, re.MULTILINE)
    assert match, "BASE_COMPOSE assignment not found in deploy-from-registry.sh"
    return match.group(1).replace("$ROOT", str(root))


@pytest.mark.parametrize("compose", [
    # Exact BASE_COMPOSE from scripts/deploy-from-registry.sh (issue #1297
    # pin): --project-directory must be accepted, not fail closed.
    _registry_base_compose(Path(__file__).resolve().parents[1]),
    "docker compose -p web-ssh-gateway -f docker/docker-compose.yml",
    "docker compose --project-directory /checkout/docker -p web-ssh-gateway -f docker/docker-compose.yml",
])
def test_compose_prefix_validation_accepts_pinned_forms(compose):
    assert activation.validate_compose_prefix(compose) == shlex.split(compose)


@pytest.mark.parametrize("compose", [
    "docker compose -p other -f docker/docker-compose.yml",
    "docker compose -p web-ssh-gateway -f docker/other.yml",
    "docker compose -p web-ssh-gateway -f docker/docker-compose.yml -f docker/extra.yml",
    "docker compose --project-directory -p web-ssh-gateway -f docker/docker-compose.yml",
    "docker compose --project-directory /checkout/docker -p web-ssh-gateway",
    "docker compose --project-directory /checkout/docker --project-directory /other -p web-ssh-gateway -f docker/docker-compose.yml",
    "podman compose -p web-ssh-gateway -f docker/docker-compose.yml",
    "docker compose -p web-ssh-gateway -f docker/docker-compose.yml extra",
    "",
    "docker compose",
])
def test_compose_prefix_validation_rejects_nonstandard(compose):
    with pytest.raises(activation.ActivationError):
        activation.validate_compose_prefix(compose)


def test_refuse_stale_base():
    with pytest.raises(activation.ActivationError):
        activation.activation_pins(IMAGE, "d" * 64, BASE)


@pytest.mark.parametrize("failure", ["none", "preflight", "apply", "smoke", "rollback", "rollback-guard", "bad-evidence", "ambiguous"])
def test_activation_transaction_never_rebuilds_or_retries(failure):
    previous = ("", "")
    desired = (IMAGE, BASE)
    calls = []

    def prepare():
        calls.append("preflight")
        if failure == "preflight":
            raise activation.ActivationError("drift")

    def apply(pins):
        calls.append(("up", pins))
        if failure == "apply" and pins == desired:
            raise activation.ActivationError("compose failure")
        if failure == "ambiguous" and pins == desired:
            raise activation.ActivationUncertain("timeout")

    def verify(pins):
        calls.append(("verify", pins))
        if failure in {"smoke", "rollback", "rollback-guard"} and pins == desired:
            raise activation.ActivationError("health failure")
        if failure == "bad-evidence" and pins == desired:
            raise KeyError("missing private field")
        if failure == "rollback" and pins == previous:
            raise activation.ActivationError("rollback health failure")

    def rollback_guard():
        calls.append("rollback_guard")
        if failure == "rollback-guard":
            raise activation.ActivationError("other generation changed")

    if failure == "none":
        activation.activate_transaction(previous, desired, prepare, apply, verify, rollback_guard)
        assert calls == ["preflight", ("up", desired), ("verify", desired)]
    else:
        with pytest.raises(activation.ActivationError):
            activation.activate_transaction(previous, desired, prepare, apply, verify, rollback_guard)
        if failure == "preflight":
            assert calls == ["preflight"]
        elif failure == "ambiguous":
            assert calls == ["preflight", ("up", desired)]
        elif failure == "rollback-guard":
            assert calls == ["preflight", ("up", desired), ("verify", desired), "rollback_guard"]
        else:
            assert calls[-3:] == ["rollback_guard", ("up", previous), ("verify", previous)]


@pytest.mark.parametrize("scenario", ["enable", "disable", "idempotent", "baseline-drift", "other-drift", "smoke-failure"])
def test_full_activation_changes_only_oauth(monkeypatch, scenario):
    from argparse import Namespace

    gateway = "registry.invalid/gateway@sha256:" + "d" * 64
    mcp = "registry.invalid/mcp@sha256:" + "e" * 64
    refs = dict(zip((*activation.SERVICES, activation.OAUTH),
                    (gateway, mcp, BASE, BASE, mcp), strict=True))
    images = {ref: "sha256:" + letter * 64
              for ref, letter in ((gateway, "1"), (mcp, "2"), (BASE, "3"))}
    state = {"gateway_image": gateway, "mcp_server_image": mcp, "sshd_image": BASE,
             "deploy_sha": SHA, "deployed_at": "fixture"}
    pins = (IMAGE, BASE) if scenario in {"disable", "idempotent"} else ("", "")
    generation = 0
    calls = []

    def config_hash(pair):
        return ("7" if pair[0] else "8") * 64

    def inspect(kind, name):
        if kind == "image":
            return {"Id": images[name], "RepoDigests": [name]}
        env = ["BUILD_SHA=" + SHA]
        if name == activation.OAUTH:
            env.append("MCP_VERIFIER_IMAGE=" + BASE)
            env.extend(key + "=" + value for key, value in zip(activation.PIN_KEYS, pins, strict=True))
        identity = name + (str(generation) if name == activation.OAUTH else "")
        if scenario == "other-drift" and generation and name == activation.SERVICES[0]:
            identity += "-changed"
        return {"Id": identity, "Image": images[refs[name]],
                "State": {"Status": "running", "Health": {"Status": "healthy"}},
                "Config": {"Env": env, "Labels": {"com.docker.compose.config-hash":
                    "9" * 64 if scenario == "baseline-drift" else config_hash(pins)}}}

    def run(argv, *, env=None, **kwargs):
        nonlocal pins, generation
        calls.append(tuple(argv))
        if "config" in argv:
            return activation.OAUTH + " " + config_hash(tuple(env[k] for k in activation.PIN_KEYS))
        if "up" in argv:
            assert argv[-7:] == ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "mcp-oauth"]
            assert kwargs["mutation"] is True
            pins = tuple(env[k] for k in activation.PIN_KEYS)
            assert env["SSH_GATEWAY_SSHD_IMAGE"] == BASE
            assert env["MCP_SERVER_IMAGE"] == mcp
            generation += 1
        elif argv[-1] == "scripts/mcp_oauth_black_box_smoke.py" and scenario == "smoke-failure" and generation == 1:
            raise activation.ActivationError("smoke failed")
        return ""

    monkeypatch.setattr(activation, "_lkg", lambda _path: state.copy())
    monkeypatch.setattr(activation, "_inspect", inspect)
    monkeypatch.setattr(activation, "_run", run)
    monkeypatch.setattr(activation, "_probe_overlay", lambda *_args: None)
    monkeypatch.setattr(activation.ci_manual_release_guard, "validate", lambda *_args: SHA)
    args = Namespace(state_dir="/state", expected_sha=SHA, image="disabled" if scenario == "disable" else IMAGE,
                     base_digest="a" * 64,
                     compose="docker compose --project-directory /checkout/docker -p web-ssh-gateway -f docker/docker-compose.yml",
                     gateway_repo="registry.invalid/gateway", mcp_repo="registry.invalid/mcp",
                     sshd_repo="registry.invalid/sshd")
    if scenario in {"baseline-drift", "other-drift", "smoke-failure"}:
        with pytest.raises(activation.ActivationError):
            activation.activate(args)
    else:
        activation.activate(args)
    writes = [call for call in calls if "up" in call]
    assert len(writes) == {"enable": 1, "disable": 1, "idempotent": 0, "baseline-drift": 0,
                           "other-drift": 1, "smoke-failure": 2}[scenario]
    assert all("build" not in call and "pull" not in call for call in calls)
    if scenario in {"disable", "baseline-drift", "smoke-failure"}:
        assert pins == ("", "")
    else:
        assert pins == (IMAGE, BASE)

