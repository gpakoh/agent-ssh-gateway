import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker" / "docker-compose.yml"
DEPLOY = ROOT / "scripts" / "deploy-from-registry.sh"


def _extract_bash_function(text: str, name: str) -> str:
    return f"{name}() {{\n" + text.split(f"{name}() {{", 1)[1].split("\n}\n", 1)[0] + "\n}\n"


@pytest.mark.parametrize("defect", ["none", "wrong-id", "bad-ref", "foreign-ref", "missing-id", "inspect-failed"])
def test_executor_build_binding_before_deploy(defect: str) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    binding = _extract_bash_function(text, "verify_executor_build_binding")
    assert text.index('verify_executor_build_binding "$NEW_EXECUTOR_IMAGE"') < text.index("OVERLAY_PLAN=")
    assert text.index('readonly CI_EXPECTED_EXECUTOR_ID=') < text.index("source docker/.env")
    expected = "sha256:" + "a" * 64
    repo = "registry.invalid/gpakoh/ssh-gateway-sshd"
    ref = repo + "@sha256:" + "b" * 64
    if defect == "bad-ref":
        ref = repo + ":latest"
    elif defect == "foreign-ref":
        ref = ref.replace("registry.invalid", "registryXinvalid")
    script = """
set -euo pipefail
SSHD_REPO="$1"
log() { printf '%s\\n' "$*"; }
docker() {
    test "$1" = image && test "$2" = inspect && test "$5" = "$2_ref"
    [ "$DEFECT" != inspect-failed ] || return 1
    printf '%s\\n' "$OBSERVED"
}
""".replace("$2_ref", "$EXPECTED_REF") + binding + 'verify_executor_build_binding "$2" "$3"\n'
    result = subprocess.run(
        ["bash", "-c", script, "--", repo, ref, "" if defect == "missing-id" else expected],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "DEFECT": defect,
            "EXPECTED_REF": ref,
            "OBSERVED": "sha256:" + "c" * 64 if defect == "wrong-id" else expected,
        },
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == (0 if defect == "none" else 1), result.stdout + result.stderr


def test_sshd_and_candidate_verifier_share_pinned_node22_toolchain() -> None:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = compose["services"]
    image = "${SSH_GATEWAY_SSHD_IMAGE:-web-ssh-gateway-sshd:latest}"
    assert services["sshd"]["image"] == image
    assert services["agent-sshd"]["image"] == image
    assert f"MCP_VERIFIER_IMAGE={image}" in services["mcp-oauth"]["environment"]

    dockerfile = (ROOT / "docker" / "sshd" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert dockerfile.splitlines()[0] == "FROM alpine:3.22.7"
    assert "ARG NODEJS_APK_VERSION=22.23.5-r0" in dockerfile
    assert "ARG NPM_APK_VERSION=11.6.4-r0" in dockerfile
    assert '"nodejs=${NODEJS_APK_VERSION}"' in dockerfile
    assert '"npm=${NPM_APK_VERSION}"' in dockerfile
    assert """test "$(node -p 'process.versions.node.split(".")[0]')" = "22" """ in dockerfile
    assert "npm --version" in dockerfile


def test_sshd_executor_is_a_versioned_deploy_artifact() -> None:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    sshd = compose["services"]["sshd"]
    assert sshd["image"] == "${SSH_GATEWAY_SSHD_IMAGE:-web-ssh-gateway-sshd:latest}"
    assert sshd["deploy"]["resources"]["limits"]["memory"] == "16G"

    text = DEPLOY.read_text(encoding="utf-8")
    assert 'docker pull "$SSHD_REPO:$DEPLOY_TAG"' in text
    assert 'NEW_EXECUTOR_IMAGE=$(repo_digest "$SSHD_REPO:$DEPLOY_TAG")' in text
    assert 'deploy_services "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE" "$NEW_EXECUTOR_IMAGE"' in text
    assert 'write_state "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE" "$NEW_EXECUTOR_IMAGE"' in text
    assert 'deploy_services "$PREVIOUS_GATEWAY_IMAGE" "$PREVIOUS_MCP_IMAGE" "$PREVIOUS_SSHD_IMAGE"' in text


def test_sshd_rollout_cannot_be_skipped_when_only_compose_config_changed() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "Up to date — nothing to deploy." not in text
    assert 'wait_docker_health "ssh-gateway-sshd" ssh-gateway-sshd 120' in text
    assert "{{.HostConfig.Memory}}" in text
    assert "17179869184" in text


def test_first_rollout_raw_image_id_is_bound_to_the_actual_running_executor() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert 'local ref="$1" expected_running_id="$2"' in text
    assert '[ "$ref" = "$expected_running_id" ]' in text
    assert 'validate_sshd_image_ref "$PREVIOUS_SSHD_IMAGE" "$RUNNING_SSHD_ID"' in text
    assert 'python3 "$ROOT/scripts/deploy_state.py" write "$STATE_DIR" "$1" "$2" "$3" "$DEPLOY_TAG"' in text

@pytest.mark.parametrize("target", ["mcp-server", "mcp-oauth", ""])
@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
def test_deploy_services_fail_closed_on_each_compose_up(target, fail_at) -> None:
    deploy_fn = _extract_bash_function(DEPLOY.read_text(encoding="utf-8"), "deploy_services")
    script = """
set -euo pipefail
COMPOSE=fake-compose
PRIVATE_MCP_TARGET_OWNER="$1"
FAIL_AT="$2"
calls=0
run_compose_up() {
    calls=$((calls + 1))
    printf '%s\\n' "${@: -1}"
    if [ "$calls" -eq "$FAIL_AT" ]; then
        return 37
    fi
}
""" + deploy_fn + """
rc=0
deploy_services gateway mcp sshd || rc=$?
exit "$rc"
"""
    result = subprocess.run(
        ["bash", "-c", script, "--", target, str(fail_at)],
        capture_output=True, text=True, check=False, timeout=10,
    )
    order = ["web-ssh-gateway", "agent-sshd", "mcp-server", "mcp-oauth"]
    if target == "mcp-server":
        order[-2:] = ["mcp-oauth", "mcp-server"]
    assert result.returncode == 37
    assert result.stdout.splitlines() == order[:fail_at]


def test_compose_retry_is_bounded_to_exact_stop_exit_event_failure() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    helper = text.split("run_compose_up() {", 1)[1].split("\n}", 1)[0]
    classifier = text.split("is_transient_compose_failure() {", 1)[1].split("\n}", 1)[0]

    assert 'local max_attempts=2' in helper
    assert 'output=$("$@" 2>&1) || rc=$?' in helper
    assert 'is_transient_compose_failure "$output"' in helper
    assert 'return "$rc"' in helper
    assert '"cannot stop container"' in classifier
    assert '"tried to kill container, but did not receive an exit event"' in classifier


def test_initial_service_deploy_failure_reaches_rollback_path() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    initial = 'if ! deploy_services "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE" "$NEW_EXECUTOR_IMAGE"; then'
    assert initial in text
    assert "DEPLOY_SERVICES_OK=false" in text
    assert "if $DEPLOY_SERVICES_OK; then" in text
    assert text.index(initial) < text.index("POST_MIGRATION_REVISION=")


def test_rollback_deploy_failure_is_captured_fail_closed() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    rollback = 'if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE" "$PREVIOUS_MCP_IMAGE" "$PREVIOUS_SSHD_IMAGE"; then'
    assert rollback in text
    rollback_window = text[text.index(rollback) : text.index("SCHEMA_ADVANCED=false")]
    assert "Rollback deployment FAILED" in rollback_window
    assert "exit 1" in rollback_window

def _run_compose_retry_harness(tmp_path: Path, mode: str) -> tuple[int, int]:
    text = DEPLOY.read_text(encoding="utf-8")
    classifier = (
        "is_transient_compose_failure() {"
        + text.split("is_transient_compose_failure() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    helper = (
        "run_compose_up() {"
        + text.split("run_compose_up() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    counter = tmp_path / "count"
    fake = tmp_path / "fake-compose"
    fake.write_text(
        """#!/usr/bin/env bash
set -u
count=0
if [ -f "$COUNT_FILE" ]; then
  count=$(cat "$COUNT_FILE")
fi
count=$((count + 1))
printf '%s' "$count" > "$COUNT_FILE"
case "$MODE" in
  transient-once)
    if [ "$count" -eq 1 ]; then
      echo "cannot stop container abc: tried to kill container, but did not receive an exit event" >&2
      exit 1
    fi
    exit 0
    ;;
  transient-always)
    echo "cannot stop container abc: tried to kill container, but did not receive an exit event" >&2
    exit 1
    ;;
  name-conflict-once)
    if [ "$count" -eq 1 ]; then
      echo 'Error when allocating new name: Conflict. The container name "/ssh-gateway-agent-sshd" is already in use by container "old".' >&2
      exit 1
    fi
    exit 0
    ;;
  other-name-conflict)
    echo 'Error when allocating new name: Conflict. The container name "/mcp-server" is already in use by container "old".' >&2
    exit 1
    ;;
  name-conflict-always)
    echo 'Error when allocating new name: Conflict. The container name "/ssh-gateway-agent-sshd" is already in use by container "old".' >&2
    exit 1
    ;;
  unrelated)
    echo "permission denied" >&2
    exit 1
    ;;
esac
exit 99
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "log() { :; }\n"
        "sleep() { :; }\n"
        + classifier
        + helper
        + 'run_compose_up "$FAKE"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env={"PATH": "/usr/bin:/bin", "FAKE": str(fake), "COUNT_FILE": str(counter), "MODE": mode},
        text=True,
        capture_output=True,
        check=False,
    )
    return result.returncode, int(counter.read_text(encoding="utf-8"))


def test_compose_retry_retries_exact_transient_once(tmp_path: Path) -> None:
    returncode, attempts = _run_compose_retry_harness(tmp_path, "transient-once")
    assert returncode == 0
    assert attempts == 2


def test_compose_retry_persistent_transient_is_bounded(tmp_path: Path) -> None:
    returncode, attempts = _run_compose_retry_harness(tmp_path, "transient-always")
    assert returncode != 0
    assert attempts == 2


def test_compose_retry_retries_exact_agent_name_conflict_once(tmp_path: Path) -> None:
    returncode, attempts = _run_compose_retry_harness(tmp_path, "name-conflict-once")
    assert returncode == 0
    assert attempts == 2


def test_compose_retry_does_not_retry_other_container_name_conflict(tmp_path: Path) -> None:
    returncode, attempts = _run_compose_retry_harness(tmp_path, "other-name-conflict")
    assert returncode != 0
    assert attempts == 1


def test_compose_retry_persistent_agent_name_conflict_is_bounded(tmp_path: Path) -> None:
    """A wedged container keeps its name forever, so the retry must stay
    bounded (one retry) and must still fail -- never loop and never report
    success for a name that remained occupied."""
    returncode, attempts = _run_compose_retry_harness(tmp_path, "name-conflict-always")
    assert returncode != 0
    assert attempts == 2


def test_compose_retry_does_not_retry_unrelated_failure(tmp_path: Path) -> None:
    returncode, attempts = _run_compose_retry_harness(tmp_path, "unrelated")
    assert returncode != 0
    assert attempts == 1

def test_compose_retry_preserves_service_image_environment(tmp_path: Path) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    classifier = (
        "is_transient_compose_failure() {"
        + text.split("is_transient_compose_failure() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    helper = (
        "run_compose_up() {"
        + text.split("run_compose_up() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    observed = tmp_path / "observed"
    fake = tmp_path / "fake-compose"
    fake.write_text(
        """#!/usr/bin/env bash
printf '%s|%s|%s' \
  "${SSH_GATEWAY_SSHD_IMAGE:-}" \
  "${WEB_SSH_GATEWAY_IMAGE:-}" \
  "${MCP_SERVER_IMAGE:-}" > "$OBSERVED"
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    harness = tmp_path / "env-harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "log() { :; }\n"
        "sleep() { :; }\n"
        + classifier
        + helper
        + 'SSH_GATEWAY_SSHD_IMAGE="sshd@sha256:test" '
        + 'WEB_SSH_GATEWAY_IMAGE="gateway@sha256:test" '
        + 'MCP_SERVER_IMAGE="mcp@sha256:test" '
        + 'run_compose_up "$FAKE"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env={"PATH": "/usr/bin:/bin", "FAKE": str(fake), "OBSERVED": str(observed)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert observed.read_text(encoding="utf-8") == (
        "sshd@sha256:test|gateway@sha256:test|mcp@sha256:test"
    )

def test_deploy_services_short_circuits_inside_errexit_suppressed_if(tmp_path: Path) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    classifier = (
        "is_transient_compose_failure() {"
        + text.split("is_transient_compose_failure() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    helper = (
        "run_compose_up() {"
        + text.split("run_compose_up() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    deploy = (
        "deploy_services() {"
        + text.split("deploy_services() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    counter = tmp_path / "count"
    fake = tmp_path / "fake-compose"
    fake.write_text(
        """#!/usr/bin/env bash
count=0
if [ -f "$COUNT_FILE" ]; then
  count=$(cat "$COUNT_FILE")
fi
count=$((count + 1))
printf '%s' "$count" > "$COUNT_FILE"
echo "permission denied" >&2
exit 1
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    harness = tmp_path / "deploy-harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "log() { :; }\n"
        "sleep() { :; }\n"
        + classifier
        + helper
        + deploy
        + 'COMPOSE="$FAKE"\n'
        + 'if ! deploy_services "gateway" "mcp" "sshd"; then\n'
        + '  :\n'
        + 'fi\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env={"PATH": "/usr/bin:/bin", "FAKE": str(fake), "COUNT_FILE": str(counter)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8") == "1"


def test_sshd_image_generates_host_keys_at_runtime_not_build_time() -> None:
    dockerfile = (ROOT / "docker" / "sshd" / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (ROOT / "docker" / "sshd" / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'ENTRYPOINT ["/usr/local/bin/sshd-entrypoint"]' in dockerfile
    assert "COPY entrypoint.sh /usr/local/bin/sshd-entrypoint" in dockerfile
    assert "ssh-keygen -q -t rsa -b 4096 -f /etc/ssh/hostkeys/ssh_host_rsa_key" not in dockerfile
    assert "ssh-keygen -q -t ecdsa -f /etc/ssh/hostkeys/ssh_host_ecdsa_key" not in dockerfile
    assert "ssh-keygen -q -t ed25519 -f /etc/ssh/hostkeys/ssh_host_ed25519_key" not in dockerfile

    assert 'if [ ! -s "$key_path" ]' in entrypoint
    assert 'key_is_loadable "$key_path"' in entrypoint
    assert "ssh-keygen -y -f \"$1\"" in entrypoint
    assert 'chmod 600 "$key_path"' in entrypoint
    assert 'exec "$@"' in entrypoint


_ENTRYPOINT_FAKE_KEYGEN = """#!/usr/bin/env sh
set -eu
mode=""
out=""
prev=""
for a in "$@"; do
  if [ "$a" = "-y" ]; then
    mode="y"
  fi
  if [ "$prev" = "-f" ]; then
    out="$a"
  fi
  prev="$a"
done
if [ "$mode" = "y" ]; then
  content=$(cat "$out" 2>/dev/null || true)
  perms=$(stat -c %a "$out" 2>/dev/null || true)
  case "$content" in
    VALID*) ;;
    *) exit 1 ;;
  esac
  if [ "$perms" != "600" ]; then
    exit 1
  fi
  exit 0
fi
printf 'VALID-generated-key' > "$out"
printf 'VALID-generated-pub' > "$out.pub"
echo x >> "$GEN_LOG"
"""


def _run_entrypoint_with_fake_keygen(tmp_path: Path, key_dir: Path, gen_log: Path) -> subprocess.CompletedProcess[str]:
    entrypoint = (ROOT / "docker" / "sshd" / "entrypoint.sh").read_text(encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake_keygen = fake_bin / "ssh-keygen"
    fake_keygen.write_text(_ENTRYPOINT_FAKE_KEYGEN, encoding="utf-8")
    fake_keygen.chmod(0o755)
    fake_chown = fake_bin / "chown"
    fake_chown.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    fake_chown.chmod(0o755)
    runtime_dir = tmp_path / "mcp-agent"
    harness = tmp_path / "entrypoint.sh"
    harness.write_text(
        entrypoint.replace("HOSTKEY_DIR=/etc/ssh/hostkeys", f"HOSTKEY_DIR={key_dir}").replace(
            "AGENT_RUNTIME_DIR=/var/lib/mcp-agent", f"AGENT_RUNTIME_DIR={runtime_dir}"
        ),
        encoding="utf-8",
    )
    harness.chmod(0o755)
    return subprocess.run(
        [str(harness), "/bin/true"],
        env={"PATH": f"{fake_bin}:/usr/bin:/bin", "GEN_LOG": str(gen_log)},
        text=True,
        capture_output=True,
        check=False,
    )


def test_sshd_entrypoint_generates_missing_keys_and_normalizes_perms(tmp_path: Path) -> None:
    key_dir = tmp_path / "hostkeys"
    key_dir.mkdir()
    gen_log = tmp_path / "gen-count"
    result = _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    assert result.returncode == 0, result.stderr
    for name in ("ssh_host_rsa_key", "ssh_host_ecdsa_key", "ssh_host_ed25519_key"):
        assert (key_dir / name).read_text(encoding="utf-8") == "VALID-generated-key"
        assert (key_dir / f"{name}.pub").read_text(encoding="utf-8") == "VALID-generated-pub"
        assert (key_dir / name).stat().st_mode & 0o777 == 0o600
        assert (key_dir / f"{name}.pub").stat().st_mode & 0o777 == 0o644
    assert key_dir.stat().st_mode & 0o777 == 0o700
    assert gen_log.read_text(encoding="utf-8").count("\n") == 3


def test_sshd_entrypoint_preserves_existing_valid_key(tmp_path: Path) -> None:
    """A valid persisted 0644 key must be chmod 0600 before the ssh-keygen -y
    probe and then preserved -- the entrypoint must never regenerate a key
    that is valid but merely world-readable on disk."""
    key_dir = tmp_path / "hostkeys"
    key_dir.mkdir()
    existing = key_dir / "ssh_host_rsa_key"
    existing.write_text("VALID-existing", encoding="utf-8")
    existing.chmod(0o644)
    gen_log = tmp_path / "gen-count"
    result = _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    assert result.returncode == 0, result.stderr
    assert existing.read_text(encoding="utf-8") == "VALID-existing"
    assert (key_dir / "ssh_host_ecdsa_key").read_text(encoding="utf-8") == "VALID-generated-key"
    assert (key_dir / "ssh_host_ed25519_key").read_text(encoding="utf-8") == "VALID-generated-key"
    assert gen_log.read_text(encoding="utf-8").count("\n") == 2


def test_sshd_entrypoint_regenerates_empty_key_file(tmp_path: Path) -> None:
    key_dir = tmp_path / "hostkeys"
    key_dir.mkdir()
    empty = key_dir / "ssh_host_rsa_key"
    empty.write_text("", encoding="utf-8")
    gen_log = tmp_path / "gen-count"
    result = _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    assert result.returncode == 0, result.stderr
    assert empty.read_text(encoding="utf-8") == "VALID-generated-key"
    assert gen_log.read_text(encoding="utf-8").count("\n") == 3


def test_sshd_entrypoint_regenerates_partial_or_truncated_key_file(tmp_path: Path) -> None:
    """A partially written key is non-empty but not loadable. `-s` alone
    would keep it and sshd -t would then fail on the invalid host key; the
    validity probe must catch this and regenerate."""
    key_dir = tmp_path / "hostkeys"
    key_dir.mkdir()
    partial = key_dir / "ssh_host_rsa_key"
    partial.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nTRUNCATED", encoding="utf-8")
    gen_log = tmp_path / "gen-count"
    result = _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    assert result.returncode == 0, result.stderr
    assert partial.read_text(encoding="utf-8") == "VALID-generated-key"
    assert gen_log.read_text(encoding="utf-8").count("\n") == 3


def test_sshd_entrypoint_is_idempotent_across_reruns(tmp_path: Path) -> None:
    """Re-running the entrypoint must not touch the fingerprint of keys that
    already exist and validate -- the healthcheck re-runs sshd -t, not the
    entrypoint, but the entrypoint runs on every container start (restarts
    and recreates), so a second run must be a no-op."""
    key_dir = tmp_path / "hostkeys"
    key_dir.mkdir()
    gen_log = tmp_path / "gen-count"
    _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    first_run = {
        name: (key_dir / name).read_text(encoding="utf-8") for name in os.listdir(key_dir)
    }
    _run_entrypoint_with_fake_keygen(tmp_path, key_dir, gen_log)
    second_run = {
        name: (key_dir / name).read_text(encoding="utf-8") for name in os.listdir(key_dir)
    }
    assert second_run == first_run
    assert gen_log.read_text(encoding="utf-8").count("\n") == 3


def test_rollback_smoke_failure_is_captured_fail_closed() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    rollback_tail = text[text.index('if smoke "$PREVIOUS_DEPLOY_SHA"; then') :]
    assert "Rollback ALSO failed smoke" in rollback_tail
    assert "exit 1" in rollback_tail


@pytest.mark.parametrize(("socket_mount", "expected"), [
    ("bind|/run/docker.sock", 0),
    ("bind|/runner/temporary/docker.sock", 1),
])
def test_rollback_smoke_accepts_previous_sha_when_new_deploy_sha_differs(
    tmp_path: Path, socket_mount: str, expected: int,
) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    funcs = "".join(
        _extract_bash_function(text, name)
        for name in (
            "wait_docker_health", "smoke", "verify_provenance", "verify_oauth_docker_socket",
        )
    )
    fake_dir = tmp_path / "fake-bin"
    fake_dir.mkdir()
    fake_docker = fake_dir / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
set -eu
case "$1" in
  inspect)
    fmt="$3"
    case "$fmt" in
      *Health.Status*) echo "healthy" ;;
      *HostConfig.Memory*) echo "17179869184" ;;
      *Mounts*) echo "$SOCKET_MOUNT" ;;
      *) echo "unknown" ;;
    esac
    ;;
  exec)
    shift
    while [ "$#" -gt 0 ] && [ "$1" = "-e" ]; do shift 2; done
    container="$1"; shift
    if [ "${1:-}" = "printenv" ] && [ "${2:-}" = "BUILD_SHA" ]; then
      echo "$OLD_SHA"
      exit 0
    fi
    if [ "$container" = "mcp-oauth" ] && [ "${1:-}" = "docker" ] && [ "${2:-}" = "version" ]; then
      echo "26.1.5"
      exit 0
    fi
    exit 0
    ;;
  *)
    echo "unexpected docker subcommand: $1" >&2
    exit 99
    ;;
esac
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    harness = tmp_path / "rollback-provenance-harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        + 'DEPLOY_TAG="$NEW_SHA"\n'
        + funcs
        + 'smoke "$OLD_SHA"\n',
        encoding="utf-8",
    )
    old_sha = "a" * 40
    new_sha = "b" * 40
    result = subprocess.run(
        ["bash", str(harness)],
        env={
            "PATH": f"{fake_dir}:/usr/bin:/bin",
            "OLD_SHA": old_sha,
            "NEW_SHA": new_sha,
            "SOCKET_MOUNT": socket_mount,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert ("Docker mount and server: OK" in result.stdout) == (expected == 0)
    assert f"provenance OK ({old_sha})" in result.stdout
    assert f"expected '{new_sha}'" not in result.stdout


def test_rollback_smoke_fails_when_executor_stays_unhealthy(tmp_path: Path) -> None:
    """Behavioral proof that a permanently unhealthy executor (wedged at the
    host level, as in the incident) forces the rollback smoke to return
    nonzero -- the deploy must stay red instead of masking the failure."""
    text = DEPLOY.read_text(encoding="utf-8")
    funcs = "".join(
        _extract_bash_function(text, name)
        for name in ("wait_docker_health", "smoke", "verify_provenance")
    )
    fake_dir = tmp_path / "fake-bin"
    fake_dir.mkdir()
    fake_docker = fake_dir / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
set -eu
case "$1" in
  inspect)
    fmt="$3"
    container="$4"
    case "$container" in
      ssh-gateway-agent-sshd)
        case "$fmt" in
          *Health.Status*) echo "unhealthy" ;;
          *HostConfig.Memory*) echo "17179869184" ;;
          *) echo "unknown" ;;
        esac
        ;;
      *)
        case "$fmt" in
          *Health.Status*) echo "healthy" ;;
          *HostConfig.Memory*) echo "17179869184" ;;
          *) echo "unknown" ;;
        esac
        ;;
    esac
    ;;
  exec)
    echo "unexpected docker exec in unhealthy-smoke harness" >&2
    exit 99
    ;;
  *)
    echo "unexpected docker subcommand: $1" >&2
    exit 99
    ;;
esac
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    date_counter = tmp_path / "date-count"
    harness = tmp_path / "smoke-harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        + 'DATE_COUNTER_FILE="' + str(date_counter) + '"\n'
        + "date() {\n"
        + '  if [ "${1:-}" = "+%s" ]; then\n'
        + "    local n=0\n"
        + '    if [ -f "$DATE_COUNTER_FILE" ]; then n=$(cat "$DATE_COUNTER_FILE"); fi\n'
        + "    n=$((n + 1))\n"
        + '    printf "%s" "$n" > "$DATE_COUNTER_FILE"\n'
        + "    echo $((n * 1000))\n"
        + "    return 0\n"
        + "  fi\n"
        + '  /bin/date "$@"\n'
        + "}\n"
        + "sleep() { :; }\n"
        + 'DEPLOY_TAG=latest\n' + funcs + "smoke\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env={"PATH": f"{fake_dir}:/usr/bin:/bin"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "FAIL (status=unhealthy" in (result.stdout + result.stderr)
