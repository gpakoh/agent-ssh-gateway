from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import verifier_overlay_release as release

overlay = release.overlay
SSHD_REPO = "registry.invalid/sshd"
MCP_REPO = "registry.invalid/mcp"
BASE = SSHD_REPO + "@sha256:" + "a" * 64
NEW_BASE = SSHD_REPO + "@sha256:" + "b" * 64
MCP = MCP_REPO + "@sha256:" + "c" * 64
IMAGE = "sha256:" + "d" * 64
BASE_ID = "sha256:" + "e" * 64
MCP_ID = "sha256:" + "f" * 64
SHA = "1" * 40
PINS = (IMAGE, BASE)
DEPLOY = Path(__file__).resolve().parents[1] / "scripts/deploy-from-registry.sh"


@pytest.fixture
def live(monkeypatch):
    state = {"sshd_image": BASE, "mcp_server_image": MCP, "deploy_sha": SHA}
    environment = {
        "BUILD_SHA": SHA,
        "MCP_VERIFIER_IMAGE": BASE,
        **dict(zip(overlay.PIN_KEYS, PINS, strict=True)),
    }
    containers = {
        overlay.OAUTH: {"Id": "oauth", "Image": MCP_ID, "Config": {"Env": []}},
        **{name: {"Id": name, "Image": BASE_ID, "Config": {"Image": BASE}} for name in overlay.SERVICES[2:]},
    }
    images = {
        BASE: {"Id": BASE_ID, "RepoDigests": [BASE]},
        MCP: {"Id": MCP_ID, "RepoDigests": [MCP]},
        IMAGE: {"Id": IMAGE},
    }
    probes = []
    calls = []

    def inspect(kind, name):
        if kind == "image":
            return images[name].copy()
        row = containers[name].copy()
        if name == overlay.OAUTH:
            row["Config"] = {"Env": [f"{k}={v}" for k, v in environment.items()]}
        return row

    def probe(*args):
        probes.append(args)

    monkeypatch.setattr(release, "_state", lambda _: state.copy())
    monkeypatch.setattr(overlay, "_inspect", inspect)
    monkeypatch.setattr(overlay, "_probe_overlay", probe)
    monkeypatch.setattr(overlay, "_run", lambda argv, **_: calls.append(argv) or "")
    for key in overlay.PIN_KEYS:
        monkeypatch.delenv(key, raising=False)
    return state, environment, containers, images, probes, calls


@pytest.mark.parametrize("new_base,desired", [(BASE, PINS), (NEW_BASE, release.DISABLED)])
def test_release_carries_only_exact_compatible_pins(live, new_base, desired):
    assert release.release_plan("/state", new_base, MCP_REPO, SSHD_REPO) == (PINS, desired)
    assert live[4] == [(IMAGE, BASE, BASE_ID)]


def test_disabled_and_initial_release_never_probe_overlay(live, monkeypatch):
    for key in overlay.PIN_KEYS:
        live[1][key] = ""
    assert release.release_plan("/state", BASE, MCP_REPO, SSHD_REPO) == (release.DISABLED,) * 2
    monkeypatch.setattr(release, "_state", lambda _: None)
    monkeypatch.setattr(overlay, "_inspect", lambda *_: pytest.fail("unexpected Docker probe"))
    assert release.release_plan("/state", BASE, MCP_REPO, SSHD_REPO) == (release.DISABLED,) * 2
    assert live[4] == []


@pytest.mark.parametrize("defect", ["malformed", "stale", "mcp-image", "sha", "base",
                                  "executor", "image-digest", "ambient", "new-ref"])
def test_untrusted_or_incompatible_observations_refused(live, monkeypatch, defect):
    state, env, containers, images, _, _ = live
    new_base = BASE
    if defect == "malformed":
        env[overlay.PIN_KEYS[0]] = "floating:latest"
    elif defect == "stale":
        env[overlay.PIN_KEYS[1]] = NEW_BASE
    elif defect == "mcp-image":
        containers[overlay.OAUTH]["Image"] = BASE_ID
    elif defect == "sha":
        env["BUILD_SHA"] = "2" * 40
    elif defect == "base":
        env["MCP_VERIFIER_IMAGE"] = NEW_BASE
    elif defect == "executor":
        containers[overlay.SERVICES[3]]["Image"] = MCP_ID
    elif defect == "image-digest":
        images[BASE]["RepoDigests"] = []
    elif defect == "ambient":
        monkeypatch.setenv(overlay.PIN_KEYS[0], "other:latest")
    elif defect == "new-ref":
        new_base = SSHD_REPO + ":latest"
    with pytest.raises(overlay.ActivationError):
        release.release_plan("/state", new_base, MCP_REPO, SSHD_REPO)


@pytest.mark.parametrize("defect", ["oauth-generation", "executor-generation", "lkg", "probe"])
def test_plan_refuses_changed_or_unavailable_qualification(live, monkeypatch, defect):
    state, _, containers, _, _, _ = live

    def probe(*_):
        if defect == "oauth-generation":
            containers[overlay.OAUTH]["Id"] = "replaced"
        elif defect == "executor-generation":
            containers[overlay.SERVICES[3]]["Image"] = MCP_ID
        elif defect == "lkg":
            state["deploy_sha"] = "2" * 40
        else:
            raise overlay.ActivationError("qualification failed")

    monkeypatch.setattr(overlay, "_probe_overlay", probe)
    with pytest.raises(overlay.ActivationError):
        release.release_plan("/state", BASE, MCP_REPO, SSHD_REPO)


@pytest.mark.parametrize("enabled", [True, False])
def test_postdeploy_accepts_effective_pins_and_checks_selector(live, enabled):
    pins = PINS if enabled else release.DISABLED
    live[1].update(dict(zip(overlay.PIN_KEYS, pins, strict=True)))
    release.verify_release(BASE, pins)
    if enabled:
        call, = live[5]
        assert call[:5] == ["docker", "exec", overlay.OAUTH, "python3", "-B"]
        assert call[-2:] == list(PINS)
    else:
        assert live[5] == []


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("query_env", ["MCP_POSTGRES_QUERY_DSN", "MCP_POSTGRES_QUERY_DSN="])
def test_release_accepts_observed_optional_query_env(live, monkeypatch, enabled, query_env):
    # CI32005: Compose emitted the bare optional key in Docker Config.Env,
    # including after rollback. It is not a malformed overlay pin.
    pins = PINS if enabled else release.DISABLED
    live[1].update(dict(zip(overlay.PIN_KEYS, pins, strict=True)))
    original = overlay._inspect

    def inspect(kind, name):
        row = original(kind, name)
        if kind == "container" and name == overlay.OAUTH:
            row["Config"]["Env"].append(query_env)
        return row

    monkeypatch.setattr(overlay, "_inspect", inspect)
    parsed = overlay._env(inspect("container", overlay.OAUTH))
    if query_env.endswith("="):
        assert parsed["MCP_POSTGRES_QUERY_DSN"] == ""
    else:
        assert "MCP_POSTGRES_QUERY_DSN" not in parsed
    assert release.release_plan("/state", BASE, MCP_REPO, SSHD_REPO) == (pins, pins)
    release.verify_release(BASE, pins)


@pytest.mark.parametrize("entries", [
    ["MCP_VERIFIER_IMAGE"],
    ["MCP_VERIFIER_OVERLAY_IMAGE"],
    ["UNKNOWN_BARE_KEY"],
    ["MCP_POSTGRES_QUERY_DSN", "MCP_POSTGRES_QUERY_DSN="],
    ["MCP_POSTGRES_QUERY_DSN=", "MCP_POSTGRES_QUERY_DSN"],
    ["BUILD_SHA=a", "BUILD_SHA=b"],
    ["MCP_POSTGRES_QUERY_DSN", "MCP_POSTGRES_QUERY_DSN"],
    ["=malformed"],
    [None],
])
def test_release_env_refuses_ambiguous_or_unrecognized_evidence(entries):
    with pytest.raises(overlay.ActivationError, match="invalid Docker environment evidence"):
        overlay._env({"Config": {"Env": entries}})


@pytest.mark.parametrize("defect", ["pins", "base", "image", "executor", "selector", "generation"])
def test_postdeploy_refuses_drift(live, monkeypatch, defect):
    _, env, containers, images, _, _ = live
    if defect == "pins":
        env[overlay.PIN_KEYS[0]] = ""
    elif defect == "base":
        env["MCP_VERIFIER_IMAGE"] = NEW_BASE
    elif defect == "image":
        images[IMAGE]["Id"] = BASE_ID
    elif defect == "executor":
        containers[overlay.SERVICES[3]]["Image"] = MCP_ID
    elif defect == "selector":
        def fail(*_, **__):
            raise overlay.ActivationError("selector failed")
        monkeypatch.setattr(overlay, "_run", fail)
    elif defect == "generation":
        def replace(*_, **__):
            containers[overlay.OAUTH]["Id"] = "replaced"
            return ""
        monkeypatch.setattr(overlay, "_run", replace)
    with pytest.raises(overlay.ActivationError):
        release.verify_release(BASE, PINS)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("defect", ["executor-id", "base-digest", "executor-ref"])
def test_release_requires_exact_executor_even_without_overlay(live, enabled, defect):
    _, env, containers, images, _, _ = live
    pins = PINS if enabled else release.DISABLED
    env.update(dict(zip(overlay.PIN_KEYS, pins, strict=True)))
    if defect == "executor-id":
        containers[overlay.SERVICES[3]]["Image"] = MCP_ID
    elif defect == "base-digest":
        images[BASE]["RepoDigests"] = []
    else:
        containers[overlay.SERVICES[3]]["Config"]["Image"] = NEW_BASE
    with pytest.raises(overlay.ActivationError):
        release.verify_release(BASE, pins)


@pytest.mark.parametrize("enabled", [True, False])
def test_real_bash_deploy_function_overrides_ambient_pins(enabled):
    source = DEPLOY.read_text()
    function = "deploy_services() {" + source.split("deploy_services() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    shell = """
set -euo pipefail
COMPOSE=fake-compose
export MCP_VERIFIER_OVERLAY_IMAGE=stale-image MCP_VERIFIER_OVERLAY_BASE=stale-base
DEPLOY_OVERLAY_IMAGE="$1"
DEPLOY_OVERLAY_BASE="$2"
run_compose_up() {
    if [ "${@: -1}" = mcp-oauth ]; then
        printf '%s|%s|%s\\n' "$MCP_VERIFIER_OVERLAY_IMAGE" "$MCP_VERIFIER_OVERLAY_BASE" "$SSH_GATEWAY_SSHD_IMAGE"
    fi
}
""" + function + 'deploy_services gateway mcp "$3"\n'
    pair = PINS if enabled else release.DISABLED
    base = BASE if enabled else NEW_BASE
    result = subprocess.run(["bash", "-c", shell, "--", *pair, base],
                            capture_output=True, text=True, check=True, timeout=10)
    assert result.stdout.strip() == "|".join((*pair, base))


def test_ordinary_deploy_and_rollback_gate_state_acceptance():
    text = DEPLOY.read_text()
    plan = text.index("OVERLAY_PLAN=$(python3 -m scripts.verifier_overlay_release plan")
    deploy = text.index('if ! deploy_services "$NEW_GATEWAY_IMAGE"')
    accept = text.index('if verify_overlay_release "$NEW_EXECUTOR_IMAGE"')
    record = text.index('write_state "$NEW_GATEWAY_IMAGE"')
    rollback = text.index('if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE"')
    restored = text.index('DEPLOY_OVERLAY_IMAGE="${PREVIOUS_OVERLAY_IMAGE#-}"')
    check = text.index('if ! verify_overlay_release "$PREVIOUS_SSHD_IMAGE"')
    assert plan < deploy < accept < record < restored < rollback < check
    assert check < text.index('log "Rollback OK', check)
