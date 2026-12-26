"""Config-coherence tests for seams between docker-compose.yml and Dockerfiles.

None of these are Python-code bugs — app/known_hosts.py, the mcp-server auth
middleware, and TokenStore were each fully unit-tested in isolation and all
green. Every bug here was the *deployed configuration* never actually wiring
two things together that only work as a pair. No unit test can catch that
kind of gap; only something that reads the actual shipped compose/Dockerfile
content can.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "docker" / "docker-compose.yml"
ENV_EXAMPLE_PATH = ROOT / "docker" / ".env.example"
MCP_SERVER_DOCKERFILE = ROOT / "docker" / "Dockerfile.mcp-server"
GATEWAY_DOCKERFILE = ROOT / "docker" / "Dockerfile"
SSHD_DOCKERFILE = ROOT / "docker" / "sshd" / "Dockerfile"
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy-from-registry.sh"
REGISTRY_LOGIN_RETRY_SCRIPT = ROOT / "scripts" / "ci-docker-login-retry.sh"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
E2E_WEBUI_PATH = ROOT / "tests" / "test_webui_e2e.py"


def _e2e_page_load_timeout_seconds() -> int:
    """Read the client's page-load budget from the E2E test itself.

    The reaper/page-load ordering is a race between two files, so the contract
    has to read the real constant instead of restating it -- otherwise the two
    can drift apart and the check would keep passing while the cascade returns.
    """
    text = E2E_WEBUI_PATH.read_text(encoding="utf-8")
    match = re.search(
        r"^E2E_PAGE_LOAD_TIMEOUT_SECONDS\s*=\s*([0-9.]+)", text, re.MULTILINE
    )
    assert match, (
        "tests/test_webui_e2e.py must declare E2E_PAGE_LOAD_TIMEOUT_SECONDS so "
        "the CI reaper window can be checked against it"
    )
    return int(float(match.group(1)))
HOST_SMOKE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "host-smoke.yml"
MCP_OAUTH_SMOKE_TEST = ROOT / "tests" / "test_mcp_oauth_host_smoke.py"
MCP_OAUTH_SMOKE_SCRIPT = ROOT / "scripts" / "mcp_oauth_black_box_smoke.py"
MAKEFILE_PATH = ROOT / "Makefile"

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
RFC1918_LITERAL_RE = re.compile(
    rf"\b(?:10\.{_OCTET}|172\.(?:1[6-9]|2\d|3[01])\.{_OCTET}|192\.168\.{_OCTET})\b"
)


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _load_workflow(path: Path) -> dict:
    # PyYAML (YAML 1.1) parses the bare key `on:` as the boolean True, not
    # the string "on" -- doesn't affect the `concurrency:` key these tests
    # check, but worth noting so a future test here doesn't get tripped
    # up trying to index result["on"].
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _env_dict(env_list: list[str]) -> dict[str, str]:
    """Compose environment entries are "KEY=value" strings, not a mapping."""
    result = {}
    for entry in env_list:
        key, _, value = entry.partition("=")
        result[key] = value
    return result


class TestMcpShutdownBudget:
    def test_mcp_stop_grace_covers_default_cleanup_budget(self):
        services = _load_compose()["services"]
        oauth_source = (ROOT / "examples/mcp_client_remote/server.py").read_text()
        private_source = (ROOT / "scripts/mcp_streamable_http_serve.py").read_text()
        cleanup = re.search(r"_PROCESS_SHUTDOWN_TIMEOUT_DEFAULT: float = ([0-9.]+)", oauth_source)
        drain = re.search(r"uvicorn.run\(public_app,.*timeout_graceful_shutdown=(\d+)\)", oauth_source)
        join = re.search(r"t.join\(timeout=(\d+)\)", oauth_source)
        assert cleanup and drain and join
        oauth_budget = int(drain[1]) + 2 * float(cleanup[1]) + int(join[1])
        assert int(services["mcp-oauth"]["stop_grace_period"].removesuffix("s")) > oauth_budget
        private_drains = re.findall(r"uvicorn.run\(app,.*timeout_graceful_shutdown=(\d+)\)", private_source)
        assert len(private_drains) == 2
        assert int(services["mcp-server"]["stop_grace_period"].removesuffix("s")) > max(map(int, private_drains))


class TestAgentRuntimeIsolationWiring:
    def test_oauth_and_sshd_share_managed_agent_runtime_volume(self):
        compose = _load_compose()
        oauth = compose["services"]["mcp-oauth"]
        sshd = compose["services"]["sshd"]
        agent_sshd = compose["services"]["agent-sshd"]
        oauth_env = _env_dict(oauth["environment"])

        assert "MCP_AGENT_STATE_ROOT" in oauth_env
        assert "MCP_AGENT_WORKSPACE_ROOT" in oauth_env
        assert "MCP_AGENT_SOURCE_ROOT" in oauth_env
        assert "MCP_TASK_CANDIDATE_ROOT" in oauth_env
        assert "/var/lib/mcp-agent/state" in oauth_env["MCP_AGENT_STATE_ROOT"]
        assert "/var/lib/mcp-agent/workspaces" in oauth_env["MCP_AGENT_WORKSPACE_ROOT"]
        assert "/var/lib/mcp-agent/sources" in oauth_env["MCP_AGENT_SOURCE_ROOT"]
        assert "/var/lib/mcp-candidates" in oauth_env["MCP_TASK_CANDIDATE_ROOT"]
        candidate_mount = "mcp_candidate_store:/var/lib/mcp-candidates"
        assert candidate_mount in oauth["volumes"]
        assert candidate_mount not in sshd["volumes"]
        assert candidate_mount not in agent_sshd["volumes"]
        mount = "agent_runtime:/var/lib/mcp-agent"
        assert mount in oauth["volumes"]
        assert mount in sshd["volumes"]
        assert mount in agent_sshd["volumes"]
        assert "agent_sources:/var/lib/mcp-agent/sources" in oauth["volumes"]
        assert "agent_sources:/var/lib/mcp-agent/sources:ro" in sshd["volumes"]
        assert "agent_sources:/var/lib/mcp-agent/sources:ro" in agent_sshd["volumes"]
        assert "agent_runtime" in compose["volumes"]
        assert "agent_sources" in compose["volumes"]
        assert "mcp_candidate_store" in compose["volumes"]

    def test_dedicated_agent_executor_has_no_authoritative_workspace_mount(self):
        compose = _load_compose()
        agent_sshd = compose["services"]["agent-sshd"]
        volumes = agent_sshd["volumes"]
        assert not any("WORKSPACE_HOST_PATH" in volume for volume in volumes)
        assert not any(":/workspace" in volume for volume in volumes)
        assert "agent_runtime:/var/lib/mcp-agent" in volumes
        assert "agent_sources:/var/lib/mcp-agent/sources:ro" in volumes

    def test_oauth_routes_agent_execution_to_dedicated_executor(self):
        compose = _load_compose()
        oauth = compose["services"]["mcp-oauth"]
        env = _env_dict(oauth["environment"])
        assert env["MCP_AGENT_EXECUTOR_SSH_HOST"] == "${MCP_AGENT_EXECUTOR_SSH_HOST:-agent-sshd}"
        assert env["MCP_AGENT_EXECUTOR_SSH_PORT"] == "${MCP_AGENT_EXECUTOR_SSH_PORT:-2222}"
        assert env["MCP_AGENT_EXECUTOR_SSH_USERNAME"] == (
            "${MCP_OAUTH_SSH_USERNAME:?set MCP_OAUTH_SSH_USERNAME}"
        )
        assert env["MCP_AGENT_EXECUTOR_SSH_KEY_PATH"] == "/app/ssh_key"
        assert "agent-sshd" in oauth["depends_on"]


    def test_verifier_is_ephemeral_not_a_persistent_service(self):
        compose = _load_compose()
        assert "verifier-sshd" not in compose["services"]
        assert "verifier_net" not in compose["networks"]
        assert "verifier_sshd_host_keys" not in compose["volumes"]

    def test_oauth_wires_ephemeral_verifier_image_volume_and_timeout(self):
        compose = _load_compose()
        oauth = compose["services"]["mcp-oauth"]
        env = _env_dict(oauth["environment"])
        assert env["MCP_TASK_CANDIDATE_VOLUME_NAME"] == (
            "${MCP_TASK_CANDIDATE_VOLUME_NAME:-ssh-gateway-mcp-candidates}"
        )
        assert env["MCP_VERIFIER_IMAGE"] == (
            "${SSH_GATEWAY_SSHD_IMAGE:-web-ssh-gateway-sshd:latest}"
        )
        assert env["MCP_VERIFIER_OVERLAY_IMAGE"] == "${MCP_VERIFIER_OVERLAY_IMAGE:-}"
        assert env["MCP_VERIFIER_OVERLAY_BASE"] == "${MCP_VERIFIER_OVERLAY_BASE:-}"
        assert env["MCP_ANDROID_SDK_HOST_PATH"] == (
            "${ANDROID_SDK_HOST_PATH:-/opt/android-sdk}"
        )
        assert env["MCP_CANDIDATE_VERIFY_TIMEOUT_SECONDS"] == (
            "${MCP_CANDIDATE_VERIFY_TIMEOUT_SECONDS:-1800}"
        )
        assert {
            "type": "bind",
            "source": "/run/docker.sock",
            "target": "/var/run/docker.sock",
            "bind": {"create_host_path": False},
        } in oauth["volumes"]
        assert compose["volumes"]["mcp_candidate_store"]["name"] == (
            "${MCP_TASK_CANDIDATE_VOLUME_NAME:-ssh-gateway-mcp-candidates}"
        )

    def test_no_persistent_verifier_dependency_or_network_is_left(self):
        compose = _load_compose()
        oauth = compose["services"]["mcp-oauth"]
        gateway = compose["services"]["web-ssh-gateway"]
        assert "verifier-sshd" not in oauth.get("depends_on", {})
        assert "verifier_net" not in oauth.get("networks", {})
        assert "verifier_net" not in gateway.get("networks", {})

    def test_sshd_image_installs_git_ssh_transport(self):
        text = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        assert "openssh-client-default" in text

    def test_android_sdk_is_mounted_read_only_for_executors(self):
        compose = _load_compose()
        expected_mount = "${ANDROID_SDK_HOST_PATH:-/opt/android-sdk}:/opt/android-sdk:ro"
        for service_name in ("sshd", "agent-sshd"):
            assert expected_mount in compose["services"][service_name]["volumes"]

        dockerfile = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        assert "gcompat" in dockerfile
        assert "ANDROID_HOME=/opt/android-sdk" in dockerfile
        assert "ANDROID_SDK_ROOT=/opt/android-sdk" in dockerfile
        assert "/opt/android-sdk/platform-tools:${PATH}" in dockerfile

    def test_android_sdk_smoke_matches_nonroot_read_only_verifier(self):
        workflow = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        smoke = workflow.split('echo "Validating Android SDK mount', 1)[1]
        smoke = smoke.split('echo "::error::Android SDK executor smoke failed"', 1)[0]
        for required in (
            "--user mcpuser", "--read-only", "--cap-drop ALL",
            "--security-opt no-new-privileges:true", "--tmpfs",
            "--memory 1g", "--pids-limit 256", "--entrypoint /bin/sh",
            'export GRADLE_USER_HOME="$HOME/.gradle"',
            'touch "$GRADLE_USER_HOME/wrapper/dists/probe.lck"',
            'export ANDROID_USER_HOME="$HOME/.android"',
            'export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Duser.home=$HOME"',
            'touch "$ANDROID_USER_HOME/metrics-probe"',
            'java -XshowSettings:properties -version',
            'grep -Fx "    user.home = $HOME"',
            "/proc/mounts", "readonly",
        ):
            assert required in smoke

    def test_images_prepare_shared_agent_source_directory(self):
        assert "/var/lib/mcp-agent/sources" in SSHD_DOCKERFILE.read_text(encoding="utf-8")
        assert "/var/lib/mcp-agent/sources" in MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")

    def test_candidate_store_volume_target_is_preowned_by_uid_1000(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        mkdir_line = next(line for line in text.splitlines() if line.startswith("RUN mkdir -p /app/data"))
        assert "/var/lib/mcp-candidates" in mkdir_line
        assert "/var/lib/mcp-candidates" in next(
            line for line in text.splitlines() if "chown appuser:appuser" in line
        )

    def test_mcp_docker_cli_supports_candidate_volume_subpath(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if line.startswith("FROM docker:") and "-cli@" in line)
        version = line.split("docker:", 1)[1].split("-cli@", 1)[0]
        major = int(version.split(".", 1)[0])
        assert major >= 26

    def test_deploy_publishes_exact_ci_sha_source_only_after_smoke(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'checkout_sha=$(git rev-parse HEAD' in text
        assert 'if [ "$checkout_sha" != "$DEPLOY_TAG" ]' in text
        assert 'git bundle create "$bundle_tmp" HEAD' in text
        assert 'git bundle list-heads "$bundle_tmp" HEAD' in text
        publish_fn = text[text.index("publish_agent_source_bundle()") : text.index("run_migrations()")]
        assert "if ! docker exec mcp-oauth python3 -c 'import os,sys; os.replace" in publish_fn
        assert 'git bundle list-heads "$container_path" HEAD' in publish_fn
        assert "final verification mismatch" in publish_fn
        assert publish_fn.rstrip().endswith("}") and "return 0\n}" in publish_fn
        smoke_gate = text.rfind("elif smoke; then")
        publish = text.rfind("if publish_agent_source_bundle; then")
        record = text.rfind('write_state "$NEW_GATEWAY_IMAGE"')
        assert -1 < smoke_gate < publish < record



class TestSourceBundleConnectivityGate:
    """Source-bundle publication must fail closed on a shallow/incomplete
    source and must independently prove the produced bundle reconstructs a
    connected object graph before atomic publication. `git bundle list-heads`
    only proves the advertised HEAD object exists -- it does NOT prove the
    commit graph an agent will clone is connected. A shallow deploy checkout
    (actions/checkout without fetch-depth: 0) can still produce a bundle whose
    advertised HEAD exists while its merge parents are missing, which later
    makes clones fail `git fsck --connectivity-only`. Defense in depth:
    (1) ci.yml's deploy job must obtain full history, and (2) the publisher
    must refuse shallow source AND reconstruct the bundle in a fresh clone
    with git fsck --connectivity-only before anything is published.
    """

    def test_deploy_checkout_obtains_full_history(self):
        """actions/checkout in the deploy job must use fetch-depth: 0 so the
        source bundle is a connected object graph, not a shallow clone."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        deploy_job = wf["jobs"]["deploy"]
        steps = deploy_job["steps"]
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout"))
        assert checkout["with"] == {"fetch-depth": 0, "ref": "${{ github.sha }}"}, (
            "deploy job must checkout with fetch-depth: 0 so the source bundle "
            "has full ancestry (a shallow checkout publishes an un-clonable bundle)"
        )

    def test_publisher_has_connectivity_verification_helper(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn = text.split("verify_source_bundle_connected() {", 1)[1].split("\n}\n", 1)[0]
        assert "git bundle" not in fn  # reconstruction, not list-heads
        assert "clone" in fn
        assert "fsck --connectivity-only" in fn
        assert "rev-parse HEAD" in fn

    def test_publisher_refuses_shallow_incomplete_source(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        publish_fn = text[text.index("publish_agent_source_bundle()") : text.index("run_migrations()")]
        assert "git rev-parse --is-shallow-repository" in publish_fn
        assert "refusing to publish from a shallow/incomplete source checkout" in publish_fn

    def test_published_bundle_verified_for_connectivity_before_atomic_publish(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        publish_fn = text[text.index("publish_agent_source_bundle()") : text.index("run_migrations()")]
        # Verification must run on the host-produced bundle and gate publication.
        verify_idx = publish_fn.index("verify_source_bundle_connected")
        replace_idx = publish_fn.index("os.replace")
        assert -1 < verify_idx < replace_idx, (
            "connectivity verification must run before the atomic publication (os.replace)"
        )


class TestStrictHostKeyCheckingNeedsAStore:
    """Regression: SSH_STRICT_HOST_KEY_CHECKING=true with no KNOWN_HOSTS_STORE
    configured silently falls back to NullHostKeyStore + paramiko.RejectPolicy
    — every SSH connection to any host is rejected, with no way to ever trust
    a host (the known-hosts API writes into a store that discards everything).
    Both app/known_hosts.py's store classes and the policy selection logic
    were already fully unit-tested and correct; the gap was purely that
    docker-compose.yml turned strict checking on without ever wiring a store.
    """

    def test_web_ssh_gateway_has_a_known_hosts_store_if_strict_checking_is_on(self):
        env = _env_dict(_load_compose()["services"]["web-ssh-gateway"]["environment"])
        strict = env.get("SSH_STRICT_HOST_KEY_CHECKING", "").strip().lower()
        if strict == "true":
            store = env.get("KNOWN_HOSTS_STORE", "").strip()
            assert store in ("file", "postgres"), (
                "SSH_STRICT_HOST_KEY_CHECKING=true with no usable KNOWN_HOSTS_STORE "
                "means every SSH connection is permanently rejected — there is no "
                "way to ever trust a host. Set KNOWN_HOSTS_STORE=file or =postgres."
            )

    def test_file_store_points_at_a_mounted_writable_path(self):
        """KNOWN_HOSTS_FILE must live under a path that's actually mounted
        (not the container's ephemeral, read_only rootfs), or every store()
        call fails to persist and the gateway is back to "can never trust a
        host" — just with a less obvious error.
        """
        service = _load_compose()["services"]["web-ssh-gateway"]
        env = _env_dict(service["environment"])
        if env.get("KNOWN_HOSTS_STORE", "").strip() != "file":
            return
        known_hosts_file = env.get("KNOWN_HOSTS_FILE", "").strip()
        assert known_hosts_file, "KNOWN_HOSTS_STORE=file requires KNOWN_HOSTS_FILE"
        mount_targets = [v.split(":")[1] for v in service.get("volumes", []) if ":" in v]
        assert any(known_hosts_file.startswith(target) for target in mount_targets), (
            f"KNOWN_HOSTS_FILE={known_hosts_file!r} isn't under any mounted volume "
            f"({mount_targets!r}) — on a read_only rootfs, every write silently fails."
        )


class TestMcpServerHealthcheckDoesNotHitAuthedEndpoint:
    """Regression: the Docker HEALTHCHECK probed /mcp (bearer-protected),
    which always answered 401 without a token — harmless (curl without -f
    doesn't care about status), but spammed the container's own logs with a
    misleading "unauthorized" line every 30s, and never actually verified a
    real 200/failure signal.
    """

    def test_healthcheck_targets_the_unauthenticated_healthz_path(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        healthcheck_line = next(
            (line for line in text.splitlines() if "curl" in line and "8087" in line),
            None,
        )
        assert healthcheck_line is not None, "expected a curl-based HEALTHCHECK CMD"
        assert "/healthz" in healthcheck_line
        assert "/mcp " not in healthcheck_line and not healthcheck_line.rstrip().endswith("/mcp")


class TestMcpServerTokenStoreVolumeIsWritableByItsOwnUser:
    """Regression: a volume mounted at a path the image never chowned to the
    non-root runtime user gets created root:root-owned by Docker — the
    container's own `appuser` can't write to it, so TokenStore's real writes
    fail with Permission denied even though the read-only-rootfs error is
    gone. /app/data is chowned to appuser in the Dockerfile specifically so
    volumes mounted there inherit the right ownership on first use.
    """

    def test_token_store_volume_mounted_under_the_chowned_app_data_path(self):
        service = _load_compose()["services"]["mcp-server"]
        env = _env_dict(service["environment"])
        token_store_file = env.get("MCP_TOKEN_STORE_FILE", "").strip()
        assert token_store_file, "mcp-server should set MCP_TOKEN_STORE_FILE explicitly"

        mount_targets = [v.split(":")[1] for v in service.get("volumes", []) if ":" in v]
        assert any(token_store_file.startswith(target) for target in mount_targets), (
            f"MCP_TOKEN_STORE_FILE={token_store_file!r} isn't under any mounted "
            f"volume ({mount_targets!r})"
        )

        dockerfile_text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        # A chown line like "chown -R appuser:appuser /app /tmp" covers
        # /app/data recursively without literally containing that substring
        # — collect the chowned *paths* themselves, not raw line text.
        chowned_paths: list[str] = []
        for line in dockerfile_text.splitlines():
            if "chown" not in line or "appuser" not in line:
                continue
            for token in line.split():
                if token.startswith("/"):
                    chowned_paths.append(token.rstrip("&"))

        mount_target_covered = any(
            token_store_file.startswith(target)
            and any(target == p or target.startswith(p.rstrip("/") + "/") for p in chowned_paths)
            for target in mount_targets
        )
        assert mount_target_covered, (
            f"mounted volume target(s) {mount_targets!r} for MCP_TOKEN_STORE_FILE "
            f"aren't chowned to appuser anywhere in {MCP_SERVER_DOCKERFILE.name} "
            f"(chowned paths found: {chowned_paths!r}) — a fresh named volume there "
            "is created root-owned and unwritable by the container's own non-root user."
        )


class TestGatewayHealthcheckReadsBodyStatusNotJustHttpStatus:
    """Regression (M17): /health always answers HTTP 200 (its body carries a
    status/ready field for callers to interpret) -- app/routers/system.py
    intentionally never returns 503 on degraded, since that endpoint's HTTP
    contract is relied on elsewhere (many tests, and any external caller
    that only checks "did /health respond") as an always-200 liveness probe.
    A bare `urlopen('.../health')` HEALTHCHECK therefore only proves the
    process accepted a TCP connection, not that Redis/Postgres/SSH are
    actually working -- both docker/Dockerfile's own HEALTHCHECK and
    docker-compose.yml's override (which replaces it entirely, so both need
    the same fix) must parse the JSON body and fail when status != "ok".
    """

    def test_dockerfile_healthcheck_parses_body_status(self):
        text = GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
        healthcheck_line = next(
            (line for line in text.splitlines() if "8085/health" in line),
            None,
        )
        assert healthcheck_line is not None, "expected a HEALTHCHECK CMD probing :8085/health"
        assert "json.load" in healthcheck_line
        assert "status" in healthcheck_line
        assert "== 'ok'" in healthcheck_line or '== "ok"' in healthcheck_line

    def test_compose_healthcheck_override_parses_body_status(self):
        service = _load_compose()["services"]["web-ssh-gateway"]
        test_cmd = service["healthcheck"]["test"]
        joined = " ".join(test_cmd)
        assert "8085/health" in joined
        assert "json.load" in joined
        assert "status" in joined
        assert "== 'ok'" in joined or '== "ok"' in joined


class TestDeployHealthFailureDiagnostics:
    """A failed production health gate must leave enough bounded evidence to
    identify the degraded dependency before rollback destroys that generation.
    The gateway's public /health contract already exposes only sanitized
    component status/failure classes, so it is safe to emit in CI logs.
    """

    def test_gateway_timeout_dumps_public_component_health_before_returning(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        helper = text.split("dump_health_failure_diagnostics() {", 1)[1].split("\n}\n", 1)[0]
        wait_fn = text.split("wait_docker_health() {", 1)[1].split("\n}\n", 1)[0]

        assert 'if [ "$container" = "web-ssh-gateway" ]' in helper
        assert "http://127.0.0.1:8085/health" in helper
        assert "json.dumps" in helper
        assert "printenv" not in helper
        assert "docker logs" not in helper
        assert 'dump_health_failure_diagnostics "$name" "$container"' in wait_fn
        timeout_block = wait_fn.split('echo "FAIL (status=$status after ${timeout}s)"', 1)[1]
        assert timeout_block.index(
            'dump_health_failure_diagnostics "$name" "$container"'
        ) < timeout_block.index("return 1")

    def test_deploy_script_remains_valid_bash(self):
        syntax = subprocess.run(
            ["bash", "-n", str(DEPLOY_SCRIPT)],
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr


class TestDeployRunsAlembicMigrations:
    """M15: app/main.py's startup create_all() is a fresh-DB/resilience
    fallback, not a substitute for tracking migration history -- nothing
    ever invoked Alembic itself. The deploy script must run `alembic
    upgrade head` against the freshly-deployed container, gating the
    smoke test on it (a migration failure must not be smoke-tested as if
    nothing happened) and must never treat it as optional/backgrounded.
    """

    def test_deploy_script_runs_alembic_upgrade_head(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "alembic upgrade head" in text
        # Runs inside the deployed container (has alembic + real
        # DATABASE_URL + network access to mcp-postgres already) rather
        # than requiring a separate host-side Python/alembic install.
        assert "docker exec web-ssh-gateway alembic upgrade head" in text

    def test_migration_failure_gates_smoke_not_just_logged(self):
        """A migration failure must skip smoke() entirely (fall straight
        to the rollback path), not run smoke and report false success.
        """
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        lines = text.splitlines()
        run_migrations_call = next(
            i for i, line in enumerate(lines) if "run_migrations" in line and "()" not in line and line.strip().startswith(("if", "!"))
        )
        # The next non-blank lines must gate smoke() behind run_migrations
        # succeeding -- i.e. `if ! run_migrations; then ... elif smoke`.
        window = "\n".join(lines[run_migrations_call : run_migrations_call + 5])
        assert "run_migrations" in window
        assert "smoke" in window
        assert window.index("run_migrations") < window.index("smoke")


class TestCiSmokeGatewayUsesHttpCheckNotHealthStatus:
    """Live-discovered regression: web-ssh-gateway's HEALTHCHECK (M17)
    requires /health's body to report status=="ok", which folds in SSH
    reachability -- unreachable in this step's deliberately standalone
    (no sshd peer) container, so status can only ever be "degraded" and
    docker inspect's Health.Status can never reach "healthy" there, no
    matter how long the loop waits. Confirmed live: the app boots and
    /health already answers 200 within ~30s, but `docker inspect
    --format '{{.State.Health.Status}}'` stayed "starting" for the full
    poll window regardless. mcp-server has a different flake: its 30s
    HEALTHCHECK cadence can race the standalone smoke's 60s poll window
    under runner load. Both standalone checks therefore use direct
    in-container HTTP-200 readiness probes; production
    deploy still enforces the stricter Docker health states separately.
    """

    def test_gateway_check_does_not_use_health_status(self):
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()
        gw_section_start = next(
            i for i, line in enumerate(lines) if "Waiting for web-ssh-gateway to answer" in line
        )
        gw_section_end = next(
            i
            for i, line in enumerate(lines[gw_section_start:], start=gw_section_start)
            if "web-ssh-gateway OK" in line
        )
        window = "\n".join(lines[gw_section_start:gw_section_end])
        assert "State.Health.Status" not in window
        assert 'docker exec "$GW_ID"' in window
        assert '/health' in window

    def test_smoke_runner_loss_window_is_bounded_and_pr_scoped(self):
        """The #985 acceptance window must stay a bounded, PR-only pause.

        The window exists so a runner loss can be injected by hand while
        the smoke fixtures are up. It must never pause a release push,
        must never run for other branches, and must fail (not hang) if no
        fault is injected. The EXIT cleanup trap is installed before the
        fixtures start, so the window cannot leak smoke containers.
        """
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()
        window_start = next(
            i for i, line in enumerate(lines) if "Runner-loss acceptance window" in line
        )
        # The guard line precedes the first "Runner-loss acceptance window"
        # mention; include it so the PR scoping is asserted too.
        window = "\n".join(lines[window_start - 1 : window_start + 12])
        assert (
            "github.event_name == 'pull_request' && "
            "github.event.pull_request.head.ref == 'test/smoke-runner-loss-985'"
        ) in window
        assert "sleep 180" in window
        assert "Runner-loss acceptance window expired without injection" in window
        assert 'exit 1' in window
        trap_idx = next(
            i for i, line in enumerate(lines) if "trap 'rc=$?; cleanup || true" in line
        )
        assert trap_idx < window_start, "EXIT cleanup trap must precede the acceptance window"

    def test_gateway_standalone_smoke_fails_redis_fast_without_a_peer(self):
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        assert "-e REDIS_URL=redis://127.0.0.1:1/0" in text

    def test_mcp_server_check_uses_direct_http_readiness(self):
        """Probe app readiness directly instead of Docker's 30s health cadence."""
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()
        mcp_section_start = next(
            i for i, line in enumerate(lines) if "Waiting for mcp-server to answer /healthz" in line
        )
        mcp_section_end = next(
            i
            for i, line in enumerate(lines[mcp_section_start:], start=mcp_section_start)
            if line.strip() == 'echo "mcp-server OK"'
        )
        window = "\n".join(lines[mcp_section_start:mcp_section_end])
        assert "State.Health.Status" not in window
        assert 'docker exec "$MCP_ID"' in window
        assert '/healthz' in window


class TestProductionSmokeIsAuthenticatedBlackBox:
    """P1 BLOCKER audit finding: the only post-deploy check was
    wait_docker_health() (docker inspect's own HEALTHCHECK status) --
    process readiness, not proof the actual authenticated API/MCP
    surface works. mcp-server's own HEALTHCHECK in particular hits
    /healthz, deliberately exempt from bearer auth, so it never
    exercised the auth boundary at all.
    """

    def test_gateway_dockerfile_copies_the_smoke_script(self):
        text = GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
        assert "scripts/gateway_black_box_smoke.py" in text

    def test_mcp_server_dockerfile_copies_scripts_dir(self):
        """mcp_black_box_smoke.py ships via the existing wholesale
        `COPY scripts/` -- confirm that copy still exists (a MAJOR
        finding elsewhere in this same audit already covers
        mcp_oauth_healthcheck.py depending on this same copy)."""
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "COPY --chown=appuser:appuser scripts/ ./scripts/" in text

    def test_smoke_runs_gateway_black_box_check_via_docker_exec(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "docker exec web-ssh-gateway python3 scripts/gateway_black_box_smoke.py" in text

    def test_smoke_runs_mcp_black_box_check_via_docker_exec(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "MCP_SMOKE_REQUIRED_TOOL=gitea_rerun_action_job" in text
        assert (
            "MCP_SMOKE_REQUIRED_INPUTS=owner,repo,run_id,job_id,expected_head_sha" in text
        )
        assert "mcp-server python3 scripts/mcp_black_box_smoke.py" in text

    @pytest.mark.parametrize(("mount", "version", "inspect_rc", "exec_rc", "expected"), [
        ("bind|/run/docker.sock", "26.1.5", 0, 0, 0),
        ("bind|/var/run/docker.sock", "26.1.5", 0, 0, 0),
        ("bind|/runner/temporary/docker.sock", "26.1.5", 0, 0, 1),
        ("volume|/run/docker.sock", "26.1.5", 0, 0, 1),
        ("", "26.1.5", 0, 0, 1),
        ("bind|/run/docker.sock", "26.1.5", 124, 0, 1),
        ("bind|/run/docker.sock", "", 0, 1, 1),
        ("bind|/run/docker.sock", "", 0, 0, 1),
        ("bind|/run/docker.sock", "", 0, 124, 1),
    ])
    def test_oauth_docker_mount_and_server_smoke(
        self, mount, version, inspect_rc, exec_rc, expected,
    ):
        script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn = script.split("verify_oauth_docker_socket() {", 1)[1].split("\n}\n", 1)[0]
        stub = """
timeout() {
  test "$1" = 15s || return 99
  shift
  docker_stub "$@"
}
docker_stub() {
  test "$1" = docker || return 99
  shift
  case "$1" in
    inspect) printf '%s' "$FAKE_MOUNT"; return "$FAKE_INSPECT_RC" ;;
    exec)
      test "$2" = mcp-oauth && test "$3" = docker && test "$4" = version || return 99
      printf '%s' "$FAKE_VERSION"; return "$FAKE_EXEC_RC" ;;
    *) return 99 ;;
  esac
}
"""
        result = subprocess.run(
            ["bash", "-c", stub + "\nverify_oauth_docker_socket() {" + fn
             + "\n}\nverify_oauth_docker_socket"],
            env={
                "PATH": "/usr/bin:/bin",
                "FAKE_MOUNT": mount,
                "FAKE_VERSION": version,
                "FAKE_INSPECT_RC": str(inspect_rc),
                "FAKE_EXEC_RC": str(exec_rc),
            },
            capture_output=True, text=True, timeout=5, check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr

    def test_docker_socket_smoke_gates_release_and_rollback(self):
        script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        smoke = script.split("smoke() {", 1)[1].split("\n}\n", 1)[0]
        assert "verify_oauth_docker_socket || ok=false" in smoke
        assert 'elif smoke; then' in script
        assert 'if smoke "$PREVIOUS_DEPLOY_SHA"; then' in script

    def test_black_box_checks_only_run_after_containers_are_healthy(self):
        """No point authenticating against a service that's still
        booting -- must be gated behind the existing health checks, not
        run unconditionally/in parallel with them."""
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        lines = text.splitlines()
        gate_line = next(i for i, line in enumerate(lines) if line.strip() == "if $ok; then")
        gateway_check_line = next(
            i for i, line in enumerate(lines) if "gateway_black_box_smoke.py" in line
        )
        assert gate_line < gateway_check_line


class TestRollbackSchemaCompatibilityVisibility:
    """MAJOR audit finding: rollback reverts the application images but
    never the DB schema (alembic has no downgrade step here, and a real
    auto-downgrade risks data loss) -- the script used to print an
    unqualified "Rollback OK" even when the schema stayed on the newer
    (post-migration) revision, implying full reversion when only the
    application was reverted. A real compatibility gate would require
    running the previous app version against the new schema, which is
    out of scope for a shell script; what it can do is stop claiming
    full success when it didn't achieve it.
    """

    def test_captures_pre_deploy_revision_before_deploying(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        lines = text.splitlines()
        capture_line = next(
            i for i, line in enumerate(lines) if "PRE_DEPLOY_REVISION=" in line
        )
        deploy_line = next(
            i
            for i, line in enumerate(lines)
            if 'deploy_services "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE"' in line
        )
        assert capture_line < deploy_line, (
            "must read the OLD container's revision before it's replaced by the new deploy"
        )

    def test_rollback_message_distinguishes_schema_not_reverted(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "SCHEMA_ADVANCED" in text
        assert "Rollback PARTIAL" in text
        assert "was NOT reverted" in text

    def test_does_not_attempt_automatic_schema_downgrade(self):
        """A mechanical `alembic downgrade` here would be its own hazard
        (data loss on a migration that dropped/renamed a column) --
        confirm this stays a visibility fix, not an auto-downgrade."""
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "alembic downgrade" not in text


class TestMcpOauthIsPartOfTheDeployPipeline:
    """P0 BLOCKER audit finding: mcp-oauth (the public ChatGPT-facing OAuth
    endpoint) reuses the mcp-server image but was never actually
    redeployed by this script -- deploy_services() only ever recreated
    web-ssh-gateway/mcp-server, so a CI-built image landed in the registry
    with real BUILD_SHA provenance while mcp-oauth kept running whatever
    had last been deployed to it by hand. This is the actual root cause
    the audit observed as "MCP runtime build_sha: unknown".
    """

    @staticmethod
    def _observed_deploy(target):
        source = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        deploy_fn = "deploy_services() {" + source.split(
            "deploy_services() {", 1
        )[1].split("\n}\n", 1)[0] + "\n}\n"
        script = """
set -euo pipefail
COMPOSE=fake-compose
PRIVATE_MCP_TARGET_OWNER="$1"
run_compose_up() {
    printf '%s|%s|%s|%s|%s\\n' "${@: -1}" "${MCP_SERVER_IMAGE:-}" "${SSH_GATEWAY_SSHD_IMAGE:-}" "${MCP_COMPOSE_RUNNER_IMAGE:-}" "${MCP_SYSTEMD_VERIFIER_IMAGE:-}"
}
""" + deploy_fn + 'deploy_services gateway-pinned mcp-pinned sshd-pinned\n'
        result = subprocess.run(
            ["bash", "-c", script, "--", target],
            capture_output=True, text=True, check=True, timeout=10,
        )
        return [line.split("|") for line in result.stdout.splitlines()]

    @pytest.mark.parametrize("target", ["mcp-server", "mcp-oauth", ""])
    def test_deploy_services_recreates_mcp_oauth(self, target):
        rows = self._observed_deploy(target)
        assert sorted(row[0] for row in rows) == [
            "agent-sshd", "mcp-oauth", "mcp-server", "web-ssh-gateway",
        ]
        for row in rows:
            if row[0] in {"mcp-oauth", "mcp-server"}:
                assert row[1] == "mcp-pinned"

    def test_smoke_waits_for_mcp_oauth_health(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'wait_docker_health "mcp-oauth"' in text

    def test_deploy_has_no_persistent_verifier_lifecycle(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "verifier-sshd" not in text
        assert "MCP_VERIFIER_SSH_HOST" not in text

    @pytest.mark.parametrize("target", ["mcp-server", "mcp-oauth", ""])
    def test_deploy_pins_verifier_image_into_mcp_oauth_environment(self, target):
        oauth = next(row for row in self._observed_deploy(target) if row[0] == "mcp-oauth")
        assert oauth == ["mcp-oauth", "mcp-pinned", "sshd-pinned", "mcp-pinned", "mcp-pinned"]


class TestDeployVerifiesRunningProvenance:
    """P0 BLOCKER audit finding: nothing ever confirmed the container
    running after a deploy is actually the commit that triggered it --
    Gateway/mcp-server/mcp-oauth could all report "healthy" while quietly
    still running stale code (a stuck `up -d`, a shadowing local tag).
    """

    def test_verify_provenance_compares_all_three_containers(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn = text.split("verify_provenance() {", 1)[1].split("\n}\n", 1)[0]
        for name in (
            "web-ssh-gateway",
            "mcp-server",
            "mcp-oauth",
        ):
            assert name in fn
        assert "printenv BUILD_SHA" in fn
        assert 'local expected_sha="${1:-$DEPLOY_TAG}"' in fn
        assert '"$expected_sha"' in fn

    def test_verify_provenance_is_skipped_for_the_floating_latest_tag(self):
        """DEPLOY_TAG defaults to "latest" for manual/local invocation --
        a floating tag has no single commit to compare running BUILD_SHA
        against, so the check must no-op rather than false-fail."""
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn = text.split("verify_provenance() {", 1)[1].split("\n}\n", 1)[0]
        assert '"$expected_sha" = "latest"' in fn

    def test_smoke_calls_verify_provenance_after_black_box_checks(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        lines = text.splitlines()
        mcp_check_line = next(
            i for i, line in enumerate(lines) if "mcp_black_box_smoke.py" in line
        )
        verify_call_line = next(
            i
            for i, line in enumerate(lines)
            if line.strip() == 'verify_provenance "$expected_sha" || ok=false'
        )
        assert mcp_check_line < verify_call_line

    def test_rollback_smoke_uses_previous_image_provenance(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'docker pull "$PREVIOUS_GATEWAY_IMAGE"' in text
        assert 'docker pull "$PREVIOUS_MCP_IMAGE"' in text
        assert text.index('docker pull "$PREVIOUS_GATEWAY_IMAGE"') < text.index(
            'PREVIOUS_GATEWAY_BUILD_SHA=$(image_build_sha "$PREVIOUS_GATEWAY_IMAGE")'
        )
        assert "PREVIOUS_DEPLOY_SHA=$(read_state_field deploy_sha)" in text
        assert 'PREVIOUS_GATEWAY_BUILD_SHA=$(image_build_sha "$PREVIOUS_GATEWAY_IMAGE")' in text
        assert 'PREVIOUS_MCP_BUILD_SHA=$(image_build_sha "$PREVIOUS_MCP_IMAGE")' in text
        assert 'if smoke "$PREVIOUS_DEPLOY_SHA"; then' in text
        assert '[ "$PREVIOUS_DEPLOY_SHA" = "latest" ]' in text
        assert 'python3 "$ROOT/scripts/deploy_state.py" write "$STATE_DIR" "$1" "$2" "$3" "$DEPLOY_TAG"' in text

    def test_mcp_oauth_deploy_health_budget_is_extended_and_configurable(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert (
            'wait_docker_health "mcp-oauth"       mcp-oauth       '
            '"${MCP_OAUTH_DEPLOY_HEALTH_TIMEOUT_SECONDS:-180}"'
        ) in text


class TestMcpOauthServiceCoherence:
    """#26: mcp-oauth reuses the mcp-server image with a different command
    to run the OAuth proxy (examples/mcp_client_remote/server.py) instead
    of the bearer-only entrypoint -- FastMCP's native OAuth and a static
    bearer token can't coexist in one process (see mcp_sse_serve.py's
    _force_fastmcp_auth_unwired()), so this must stay a genuinely separate
    service, not a flag on mcp-server.
    """

    def test_uses_oauth_command_not_bearer_entrypoint(self):
        svc = _load_compose()["services"]["mcp-oauth"]
        assert svc["command"] == ["python", "examples/mcp_client_remote/server.py"]

    def test_auth_mode_is_oauth(self):
        env = _env_dict(_load_compose()["services"]["mcp-oauth"]["environment"])
        assert env.get("MCP_AUTH_MODE") == "oauth"

    def test_supervisor_registry_writes_are_narrowly_wired_to_oauth(self):
        compose = _load_compose()
        services = compose["services"]
        oauth = services["mcp-oauth"]
        env = _env_dict(oauth["environment"])

        assert env.get("MCP_SUPERVISOR_JOURNAL_ROOT") == "/var/lib/mcp-supervisor"
        assert "mcp_supervisor_journal" in compose["volumes"]
        assert "mcp_supervisor_journal:/var/lib/mcp-supervisor" in oauth["volumes"]

        oauth_registry = next(
            v
            for v in oauth["volumes"]
            if isinstance(v, str) and ":/app/projects.yaml:" in v
        )
        assert oauth_registry.endswith(":rw")

        for service_name in ("mcp-server", "web-ssh-gateway"):
            service = services[service_name]
            registry_mount = next(
                v
                for v in service["volumes"]
                if isinstance(v, str) and ":/app/projects.yaml:" in v
            )
            assert registry_mount.endswith(":ro"), service_name

        for service_name, service in services.items():
            if service_name in ("mcp-oauth", "web-ssh-gateway"):
                continue
            assert not any(
                isinstance(v, str) and v.startswith("mcp_supervisor_journal:")
                for v in service.get("volumes", [])
            ), service_name

    def test_gateway_reads_runtime_overlay_read_only(self):
        """D1: the Gateway must see the same logical registry as MCP.

        The runtime overlay lives on the shared mcp_supervisor_journal
        volume; the Gateway gets it strictly read-only plus the env var
        that makes resolve_runtime_registry_path() find it.  Writes stay
        with the MCP admin plane (projects.yaml remains :ro here).
        """
        compose = _load_compose()
        gateway = compose["services"]["web-ssh-gateway"]
        env = _env_dict(gateway["environment"])
        assert env.get("MCP_SUPERVISOR_JOURNAL_ROOT") == "/var/lib/mcp-supervisor"
        assert "mcp_supervisor_journal:/var/lib/mcp-supervisor:ro" in gateway["volumes"]
        registry_mount = next(
            v
            for v in gateway["volumes"]
            if isinstance(v, str) and ":/app/projects.yaml:" in v
        )
        assert registry_mount.endswith(":ro")

    def test_supervisor_journal_volume_target_is_preowned_by_appuser(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        mkdir_line = next(
            line for line in text.splitlines() if line.startswith("RUN mkdir -p /app/data")
        )
        chown_line = next(
            line for line in text.splitlines() if "chown appuser:appuser" in line
        )
        assert "/var/lib/mcp-supervisor" in mkdir_line
        assert "/var/lib/mcp-supervisor" in chown_line

    def test_destructive_audit_uses_dedicated_preowned_volume(self):
        compose = _load_compose()
        oauth = compose["services"]["mcp-oauth"]
        env = _env_dict(oauth["environment"])

        assert env["MCP_AUDIT_LOG_PATH"] == "/var/lib/mcp-audit/mcp_audit.jsonl"
        assert "mcp_oauth_audit:/var/lib/mcp-audit" in oauth["volumes"]
        assert "mcp_oauth_audit" in compose["volumes"]
        assert "mcp_oauth_audit:/var/lib/mcp-audit" not in compose["services"]["mcp-server"]["volumes"]

        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        mkdir_line = next(
            line for line in text.splitlines() if line.startswith("RUN mkdir -p /app/data")
        )
        chown_line = next(
            line for line in text.splitlines() if "chown appuser:appuser" in line
        )
        assert "/var/lib/mcp-audit" in mkdir_line
        assert "/var/lib/mcp-audit" in chown_line

    def test_has_its_own_dedicated_volume_not_shared_with_mcp_server(self):
        """Sharing mcp_server_tokens would couple the OAuth client/token
        store to the unrelated bearer-only service's -- must be its own
        volume. Only considers actual named Docker volumes (declared in
        the top-level volumes: block) -- a shared read-only bind mount
        like ../projects.yaml is expected and fine.
        """
        compose = _load_compose()
        named_volumes = set(compose["volumes"])

        def named_volume_refs(service_name: str) -> set[str]:
            return {
                v.split(":")[0]
                for v in compose["services"][service_name]["volumes"]
                if ":" in v and v.split(":")[0] in named_volumes
            }

        in_common = named_volume_refs("mcp-server") & named_volume_refs("mcp-oauth")
        assert not in_common, (
            f"mcp-oauth must not share a named volume with mcp-server: {in_common}"
        )
        assert "mcp_oauth_data" in named_volumes

    def test_has_a_readable_ssh_key_bind_mount(self):
        service = _load_compose()["services"]["mcp-oauth"]
        env = _env_dict(service["environment"])
        assert env.get("GATEWAY_SSH_KEY_PATH") == "/app/ssh_key"
        bind_mounts = [v for v in service["volumes"] if isinstance(v, dict) and v.get("type") == "bind"]
        targets = {v["target"] for v in bind_mounts}
        assert "/app/ssh_key" in targets, (
            "GATEWAY_SSH_KEY_PATH=/app/ssh_key is set but nothing bind-mounts a key there"
        )

    def test_client_and_token_store_both_persisted_under_app_data(self):
        env = _env_dict(_load_compose()["services"]["mcp-oauth"]["environment"])
        assert env.get("MCP_TOKEN_STORE_FILE", "").startswith("/app/data/")
        assert env.get("MCP_CLIENT_STORE_FILE", "").startswith("/app/data/")

    def test_healthcheck_uses_dedicated_oauth_script_not_inherited_curl(self):
        """The mcp-server image's baked HEALTHCHECK (curl localhost:8087/
        healthz) checks a port and path this service never listens on --
        examples/mcp_client_remote/server.py has no REST /healthz at all
        (confirmed live: 404 at both the outer proxy and the internal
        FastMCP instance). Compose must override it with a check that
        actually exercises this service's own transport (verified live:
        a real MCP initialize + tools/list handshake against port 8788
        authenticated with MCP_HEALTHCHECK_BEARER_TOKEN).
        """
        svc = _load_compose()["services"]["mcp-oauth"]
        healthcheck = svc.get("healthcheck")
        assert healthcheck is not None, "mcp-oauth must override the inherited image HEALTHCHECK"
        test_cmd = healthcheck["test"]
        assert "mcp_oauth_healthcheck.py" in " ".join(test_cmd)
        assert "curl" not in " ".join(test_cmd)

    def test_healthcheck_bearer_token_env_var_is_wired(self):
        env = _env_dict(_load_compose()["services"]["mcp-oauth"]["environment"])
        assert "MCP_HEALTHCHECK_BEARER_TOKEN" in env


class TestMcpServerWorkspaceMount:
    """The base mcp-server service mounted only projects.yaml, never the
    project source trees. WorkspaceRegistry therefore reported every
    non-coordination-only project as root_missing (project_list showed
    only coordination-only entries) and run_tests/run_ruff answered
    PROJECT_NOT_FOUND for every registered project -- including
    deep-researcher, whose glibc-executor routing (#882) was otherwise
    ready. mcp-oauth got the mount earlier; the private-mcp-full
    overlay also mounts it :rw, but a plain base-stack deploy / rollback
    to the safe profile lost it again. The base service now mounts the
    workspace :ro at the same absolute path projects.yaml's
    registry_root expects, keeping the safe default genuinely read-only.
    """

    def test_workspace_mount_exists(self):
        service = _load_compose()["services"]["mcp-server"]
        bind_mounts = [v for v in service["volumes"] if isinstance(v, str) and ":" in v]
        assert any(
            "WORKSPACE_HOST_PATH" in v and "WORKSPACE_CONTAINER_PATH" in v
            for v in bind_mounts
        ), (
            "mcp-server must bind-mount the workspace root "
            "(WORKSPACE_HOST_PATH:WORKSPACE_CONTAINER_PATH) -- without it "
            "WorkspaceRegistry can resolve project config but never find "
            "any project's actual files on disk"
        )

    def test_workspace_mount_is_read_only(self):
        service = _load_compose()["services"]["mcp-server"]
        mount = next(
            v
            for v in service["volumes"]
            if isinstance(v, str) and "WORKSPACE_HOST_PATH" in v
        )
        assert mount.endswith(":ro"), (
            "base mcp-server workspace mount must be :ro -- the safe "
            "mcp_client default is read-only; only the private-mcp-full "
            "overlay re-mounts it :rw"
        )

    def test_workspace_readonly_defaults_true(self):
        service = _load_compose()["services"]["mcp-server"]
        env = _env_dict(service["environment"])
        assert env.get("WORKSPACE_READONLY") == "${WORKSPACE_READONLY:-true}", (
            "base mcp-server must default WORKSPACE_READONLY=true so the "
            ":ro mount and the app.config write gate agree"
        )


class TestMcpOauthWorkspaceMount:
    """projects.yaml (registry_root: /media/1TB/Python) and
    MCP_GATEWAY_PROJECT_ROOT were all correctly configured, but
    mcp-oauth had no bind mount at all for the actual
    project source trees -- WorkspaceRegistry could resolve config but
    never find a single project's files on disk, so project_list always
    returned count: 0 (confirmed live) regardless of registry content.
    Live-verified after adding the mount: project_list -> 38 projects,
    and the P0 search_text/read_file secret-path fixes still hold against
    the now-reachable real project files (search_text query="PASSWORD"
    against web-ssh-gateway: 48 matches, docker/.env absent from all of
    them; read_file on docker/.env: SECRET_PATH_DENIED).
    """

    def test_workspace_mount_exists(self):
        service = _load_compose()["services"]["mcp-oauth"]
        bind_mounts = [v for v in service["volumes"] if isinstance(v, str) and ":" in v]
        # String-form volumes look like "SRC:DST[:MODE]" -- match on the
        # env var reference itself rather than a resolved host path,
        # since docker-compose.yml never hardcodes the real path.
        assert any("MCP_OAUTH_PROJECT_ROOT" in v for v in bind_mounts), (
            "mcp-oauth must bind-mount the project workspace root "
            "(MCP_OAUTH_PROJECT_ROOT) -- without it WorkspaceRegistry "
            "can resolve project config but never find any project's "
            "actual files on disk"
        )

    def test_workspace_mount_is_read_only(self):
        """User decision (Aug 11 2026): full rights for the OAuth GPT --
        mcp-oauth's workspace mount is deliberately :rw so the external
        ChatGPT agent can write project files directly (workspace_file_*,
        apply_patch). The old :ro boundary lives on only for
        web-ssh-gateway itself, not for mcp-oauth."""
        service = _load_compose()["services"]["mcp-oauth"]
        mount = next(
            v
            for v in service["volumes"]
            if isinstance(v, str) and "MCP_OAUTH_PROJECT_ROOT" in v
        )
        assert mount.endswith(":rw")

    def test_source_and_target_use_the_same_path(self):
        """Source and target must be identical -- projects.yaml's
        registry_root is already host-absolute; a different container-side
        path would
        require translating every one of those configured paths too.
        The mount string is "${VAR:?msg}:${VAR:?msg}:rw" -- the `:?`
        inside each ${...} expression makes a naive split(":") on the
        whole string wrong, so match on the expression appearing twice
        instead.
        """
        service = _load_compose()["services"]["mcp-oauth"]
        mount = next(
            v
            for v in service["volumes"]
            if isinstance(v, str) and "MCP_OAUTH_PROJECT_ROOT" in v
        )
        var_expr = "${MCP_OAUTH_PROJECT_ROOT:?set MCP_OAUTH_PROJECT_ROOT}"
        assert mount == f"{var_expr}:{var_expr}:rw", mount


class TestMcpOauthAstroSitesNamedRoot:
    """Real Astra site sources have a dedicated, non-auto-creating bind."""

    def test_registry_names_the_existing_astra_site_source(self):
        registry = yaml.safe_load((ROOT / "projects.yaml").read_text(encoding="utf-8"))
        assert registry["registry_root"] == "/media/1TB/Python"
        assert registry["registry_roots"]["astro-sites"] == (
            "/media/1TB/Python/astra/sites"
        )

    def test_oauth_bind_uses_exact_named_root_without_creating_host_path(self):
        oauth = _load_compose()["services"]["mcp-oauth"]
        expected = "${MCP_OAUTH_ASTRO_SITES_ROOT:-${MCP_OAUTH_PROJECT_ROOT:?set MCP_OAUTH_PROJECT_ROOT}/astra/sites}"
        mounts = [
            mount for mount in oauth["volumes"]
            if isinstance(mount, dict) and mount.get("target") == expected
        ]
        assert len(mounts) == 1
        mount = mounts[0]
        assert mount["type"] == "bind"
        assert mount["source"] == expected
        assert mount["read_only"] is False
        assert mount["bind"]["create_host_path"] is False

        env = _env_dict(oauth["environment"])
        assert env["MCP_OAUTH_ASTRO_SITES_ROOT"] == expected

    def test_site_sources_are_not_mounted_on_safe_or_gateway_service(self):
        compose = _load_compose()
        for name in ("mcp-server", "web-ssh-gateway"):
            service = compose["services"][name]
            assert "MCP_OAUTH_ASTRO_SITES_ROOT" not in json.dumps(
                {"volumes": service.get("volumes", []), "environment": service.get("environment", [])}
            )

    def test_documented_root_must_preexist_and_preserve_site_ownership(self):
        runbook = (
            ROOT / "docs" / "runbooks" / "astro-sites-named-root.md"
        ).read_text(encoding="utf-8")
        assert "<workspace-root>/astra/sites" in runbook
        assert "create_host_path: false" in runbook
        assert "lana.xloud" in runbook
        assert "root:root" in runbook
        assert "MCP_OAUTH_ASTRO_SITES_ROOT" in runbook


class TestDocsOnlyPushDoesNotDeployRuntime:
    """Docs PRs and pushes keep evidence without rebuilding the live stack."""

    def test_unfiltered_events_have_a_dependency_free_scope_gate(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        for trigger in ("push", "pull_request"):
            assert "paths-ignore" not in wf[True][trigger]
            assert "paths" not in wf[True][trigger]
        scope = wf["jobs"]["scope"]
        assert scope["outputs"]["full_ci"] == "${{ steps.classify.outputs.full_ci }}"
        # GitHub mirror (no GITEA_TOKEN secret): exact-SHA fetch with
        # github.token first, Gitea fetch second, both gated by
        # github.server_url. No third-party action: act_runner prepares
        # every `uses:` action before evaluating `if`.
        github_checkout, checkout = scope["steps"][0], scope["steps"][1]
        assert github_checkout["name"] == "Checkout exact event commit from GitHub"
        assert github_checkout["if"] == "github.server_url == 'https://github.com'"
        assert "uses" not in github_checkout
        assert github_checkout["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
        assert 'expected_sha="${{ github.event.pull_request.head.sha || github.sha }}"' in github_checkout["run"]
        assert checkout["name"] == "Checkout exact event commit from Gitea"
        assert checkout["if"] == "github.server_url != 'https://github.com'"
        assert checkout["env"] == {"GITEA_TOKEN": "${{ secrets.GITEA_TOKEN }}"}
        checkout_run = checkout["run"]
        assert "actions/setup-python" not in json.dumps(scope)
        assert 'expected_sha="${{ github.event.pull_request.head.sha || github.sha }}"' in checkout_run
        assert "git fetch -q --no-tags origin \"$expected_sha\" '+refs/heads/*:refs/remotes/origin/*'" in checkout_run
        assert 'test "$(git rev-parse HEAD)" = "$expected_sha"' in checkout_run
        assert "GIT_CONFIG_VALUE_0=\"$auth_header\"" in checkout_run
        assert 'GIT_CONFIG_VALUE_1="false"' in checkout_run
        assert "filesystem root" in checkout_run
        syntax_source = (
            checkout_run.replace(
                "${{ github.event.pull_request.head.sha || github.sha }}", "0" * 40
            )
            .replace("${{ github.server_url }}", "https://gitea.example.invalid")
            .replace("${{ github.repository }}", "owner/repo")
        )
        syntax = subprocess.run(
            ["bash", "-n"],
            input=syntax_source,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr
        commands = "\n".join(step.get("run", "") for step in scope["steps"])
        assert "python3 scripts/ci_change_scope.py" in commands
        assert "python3 -m unittest tests.test_ci_change_scope" in commands
        assert "uv sync" not in commands
        assert "make test" not in commands

    def test_heavy_jobs_and_deploy_cannot_bypass_docs_gate(self):
        jobs = _load_workflow(CI_WORKFLOW_PATH)["jobs"]
        assert jobs["test"]["needs"] == ["scope"]
        assert jobs["test"]["if"] == (
            "github.event_name == 'pull_request' && "
            "needs.scope.outputs.full_ci == 'true'"
        )
        assert jobs["e2e"]["needs"] == ["test"]
        assert jobs["build-and-push"]["needs"] == ["scope"]
        assert "needs.scope.outputs.full_ci == 'true'" in jobs["build-and-push"]["if"]
        assert jobs["deploy"]["needs"] == ["build-and-push"]
        assert jobs["host-smoke"]["needs"] == ["deploy"]
        for job in ("test", "e2e", "build-and-push", "deploy", "host-smoke"):
            assert "always()" not in jobs[job].get("if", "")


class TestDeploymentConcurrencySerialization:
    """MAJOR audit finding: ci.yml's deploy job ran scripts/
    deploy-from-registry.sh with no lock of its own -- two close-together
    pushes to master could run two deploys in parallel, both recreating
    the same containers and running `alembic upgrade head` concurrently.
    """

    def test_ci_workflow_has_concurrency_group(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        concurrency = wf.get("concurrency")
        assert concurrency is not None, "ci.yml must serialize master deploys via concurrency:"
        assert "${{ github.workflow }}" in concurrency["group"]
        assert "${{ github.ref }}" in concurrency["group"]

    def test_ci_workflow_never_cancels_master_mid_deploy(self):
        """cancel-in-progress must be conditioned off for master specifically
        -- aborting a deploy job mid-flight (as opposed to a PR's test job)
        can leave containers/migrations in a half-applied state."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        cancel_expr = wf["concurrency"]["cancel-in-progress"]
        assert "refs/heads/master" in str(cancel_expr)

    def test_host_smoke_workflow_has_concurrency_group(self):
        wf = _load_workflow(HOST_SMOKE_WORKFLOW_PATH)
        concurrency = wf.get("concurrency")
        assert concurrency is not None
        assert concurrency.get("cancel-in-progress") is False


class TestFleetPostgresCiGate:
    """Fleet recovery transactions must execute against disposable real Postgres."""

    def test_fleet_postgres_job_is_pr_only_and_docs_gated(self):
        job = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["fleet-postgres"]
        assert job["needs"] == ["scope"]
        condition = job["if"]
        assert "github.event_name == 'pull_request'" in condition
        assert "needs.scope.outputs.full_ci == 'true'" in condition
        assert "github.server_url != 'https://github.com'" in condition
        assert "always()" not in condition

    def test_fleet_postgres_bootstrap_does_not_assume_python_module_pip(self):
        job = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["fleet-postgres"]
        install = next(
            item
            for item in job["steps"]
            if item.get("name") == "Install Python 3.12 test environment"
        )
        run = install["run"]
        assert "pip_install=(python -m pip)" in run
        assert "command -v pip3" in run
        assert "command -v pip" in run
        assert "python -m venv .ci-bootstrap-venv" in run
        assert '"${pip_install[@]}" --version' in run
        assert '"${pip_install[@]}" install uv' in run
        assert "pip_install=(python3 -m pip)" not in run

    def test_fleet_postgres_python_bootstrap_retries_transient_network_failures(self):
        job = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["fleet-postgres"]
        install = next(
            item
            for item in job["steps"]
            if item.get("name") == "Install Python 3.12 test environment"
        )
        run = install["run"]

        assert run.count("for attempt in 1 2 3") == 3
        assert "pip install uv attempt ${attempt}/3 failed" in run
        assert "uv python install 3.12 attempt ${attempt}/3 failed" in run
        assert "uv sync attempt ${attempt}/3 failed" in run
        assert "pip install uv retries exhausted; trying one direct fallback without proxy env" in run
        assert "uv python install retries exhausted; trying one direct fallback without proxy env" in run
        assert "uv sync retries exhausted; trying one direct fallback without proxy env" in run
        direct_fallback = (
            "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy "
            "-u ALL_PROXY -u all_proxy"
        )
        assert run.count(direct_fallback) == 3
        assert '[ "$uv_ready" = "true" ] || exit 1' in run
        assert '[ "$python_ready" = "true" ] || exit 1' in run
        assert '[ "$sync_ready" = "true" ] || exit 1' in run

    def test_fleet_postgres_job_uses_unique_per_run_container_and_forbids_skips(self):
        job = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["fleet-postgres"]
        assert "services" not in job, (
            "shared-network services block would alias every parallel run's "
            "postgres onto the same network"
        )
        assert "FLEET_TEST_PG_DSN" not in job.get("env", {}), (
            "DSN must derive from the unique per-run container name"
        )
        start = next(
            item
            for item in job["steps"]
            if item.get("name") == "Start isolated Fleet postgres"
        )
        run = start["run"]
        assert 'pg_name="fleet-pg-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}"' in run
        assert "docker run -d --rm" not in run, (
            "an exited Fleet postgres must remain inspectable until the always() cleanup step"
        )
        assert 'docker rm -f "$pg_name"' in run, (
            "a rerun may reconcile only its exact run+attempt container before create"
        )
        assert "--network-alias" in run
        assert "--memory=1g" in run
        assert "--memory-swap=1g" in run
        assert "POSTGRES_PASSWORD=fleet-ci-only" in run
        assert "POSTGRES_DB=fleet_test" in run
        assert "pg_isready -U postgres -d fleet_test" in run
        # Keep a finite readiness budget yet tolerate the measured slow
        # startup on a heavily loaded CI Docker host. Never bypass pg_isready.
        assert "for i in $(seq 1 180); do" in run
        assert 'if [ "$ready" != "1" ]; then' in run
        assert "Fleet postgres vanished before readiness" in run
        assert "Fleet postgres exited before readiness" in run
        assert "docker inspect --format '{{json .State}}'" in run
        assert "docker logs --tail 100" in run
        syntax = subprocess.run(
            ["bash", "-n"],
            input=run,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr
        assert "trap cleanup_pg EXIT" not in run, (
            "an EXIT trap in the start step fires when the step's shell ends "
            "and deletes the container before the tests connect"
        )
        assert "pg_ip=" in run, (
            "DSN must use the container IP; the shared internal_net resolver "
            "intermittently returns NXDOMAIN for a fresh alias"
        )
        assert (
            "FLEET_TEST_PG_DSN=postgresql://postgres:fleet-ci-only@"
            "${pg_ip}:5432/fleet_test"
        ) in run
        assert "${pg_name}:5432" not in run, (
            "DSN must not depend on name resolution on the shared network"
        )
        assert "continue-on-error" not in start
        step = next(
            item
            for item in job["steps"]
            if item.get("name") == "Fleet recovery real-Postgres regressions"
        )
        run = step["run"]
        assert "pytest tests/test_fleet_recovery_pg.py" in run
        assert "--junitxml=fleet-pg-results.xml" in run
        assert "skipped != 0" in run
        assert "tests <= 0" in run
        assert "failures != 0" in run and "errors != 0" in run
        assert "raise SystemExit(1)" in run
        assert "|| true" not in run
        assert "continue-on-error" not in step
        cleanup = next(
            item
            for item in job["steps"]
            if item.get("name") == "Remove isolated Fleet postgres"
        )
        assert cleanup.get("if") == "always()", (
            "cleanup must be job-scoped and run even when tests fail"
        )
        assert (
            'docker rm -f "fleet-pg-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}"'
            in cleanup["run"]
        )


class TestE2eFailsClosedWithoutBrowserToolchain:
    """CI-004: browser coverage is required evidence, never a soft skip."""

    def test_browser_preflight_requires_remote_grid_or_local_toolchain(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]
        check = next(s for s in steps if s.get("name") == "Check browser runtime")
        run = check["run"]
        assert "SELENIUM_REMOTE_URL" in run
        assert "Selenium service did not become ready" in run
        assert "chromedriver" in run
        assert "chromium" in run
        assert "google-chrome" in run
        assert "uv run python -c \"import selenium\"" in run
        assert "exit 1" in run
        assert "GITHUB_OUTPUT" not in run
        assert "available=false" not in run

    def test_readiness_budget_outlives_observed_selenium_cold_start(self):
        """The remote-Grid readiness probe must outlast the sidecar's real
        cold start on the runner pool. Measured from run #13456 (master merge
        of PR #430, E2E job #55854): the pinned standalone-chromium image needs
        ~22s just to reach "Starting Selenium Grid Standalone..." and was still
        not serving /status 41s later -- the 60x1s probe gave out at 62s and
        both attempts failed, so a healthy browser was reported as a missing
        toolchain. The budget must leave headroom over that observed cost."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]
        check = next(s for s in steps if s.get("name") == "Check browser runtime")
        run = check["run"]

        budget = re.search(r"timeout -k 5 (\d+) uv run python -", run)
        assert budget, "readiness probe must declare a wall-clock process deadline"
        attempts = int(budget.group(1))

        # Worst observed cost of one attempt: sidecar start (~22s) plus Grid
        # still not ready 41s after that. 63s measured, rounded up.
        observed_worst_case_seconds = 90
        assert attempts >= observed_worst_case_seconds, (
            f"readiness probe allows {attempts}s but the sidecar took ~63s to "
            f"serve /status on the runner pool; budget must be >= "
            f"{observed_worst_case_seconds}s or healthy browsers get reported "
            "as unavailable"
        )

        # Readiness deadlines must leave time for other steps. This is a
        # necessary budget check, not proof of provisioning or cleanup time.
        timeout = wf["jobs"]["e2e"]["timeout-minutes"]
        assert timeout * 60 >= 2 * attempts + 120, (
            f"two full {attempts}s probes plus container restarts must fit in "
            f"timeout-minutes={timeout}"
        )

    def test_e2e_admin_is_created_before_first_browser_navigation(self):
        """A pre-admin visit renders Register and hides loginUsername.

        Keep fixture dependency explicit, not just as an independent
        argument on test methods: pytest may initialize driver first.
        """
        source = E2E_WEBUI_PATH.read_text(encoding="utf-8")
        assert 'def driver(server, admin_created):' in source
        assert 'drv = _new_remote_driver(opts, base)' in source

    def test_e2e_driver_does_not_wait_for_browser_load_milestones(self):
        """The UI assertions wait on concrete DOM state after navigation.

        Waiting for Chrome's full ``load`` event made one otherwise healthy
        E2E run sit inside ``drv.get`` until the 600s renderer timeout.  Eager
        navigation returns after DOMContentLoaded, while the existing explicit
        waits still prove the UI actually became usable.
        """
        text = E2E_WEBUI_PATH.read_text(encoding="utf-8")
        assert 'opts.page_load_strategy = "none"' in text

    def test_remote_driver_retries_only_startup_and_fixture_readiness_failures(self):
        """A ready Grid can still yield one unusable Chromium session.

        Runs #13675 and #13725 reached a healthy Grid but respectively hit a
        session-creation race and a session that never rendered the loopback
        fixture. Retry is bounded to those startup/readiness failures; the real
        Web UI assertions remain outside this loop and fail closed normally.
        """
        text = E2E_WEBUI_PATH.read_text(encoding="utf-8")
        assert "E2E_REMOTE_SESSION_ATTEMPTS = 3" in text
        assert "E2E_REMOTE_SESSION_RETRY_DELAY_SECONDS = 2.0" in text
        assert "E2E_REMOTE_FIXTURE_READY_TIMEOUT_SECONDS = 60.0" in text
        assert "except (SessionNotCreatedException, TimeoutException)" in text
        assert "for attempt in range(1, E2E_REMOTE_SESSION_ATTEMPTS + 1)" in text
        assert "if attempt >= E2E_REMOTE_SESSION_ATTEMPTS" in text
        assert "time.sleep(E2E_REMOTE_SESSION_RETRY_DELAY_SECONDS)" in text
        assert 'EC.presence_of_element_located((By.ID, "appShell"))' in text
        assert '"Network.setExtraHTTPHeaders"' in text
        assert '"X-API-Key": "e2e-master-key"' in text
        assert text.index("_configure_browser_api_key(drv)") < text.index('drv.get(f"{base}/")')
        assert "drv.quit()" in text
        assert "drv = _new_remote_driver(opts, base)" in text

    def test_e2e_browser_never_uses_runner_proxy_for_loopback_fixture(self):
        """Chromium itself must bypass any inherited CI/package proxy.

        Run #13693 had a healthy uvicorn fixture and Selenium session but all
        four browser tests timed out waiting for the loopback login form. The
        browser only needs 127.0.0.1 in this suite, so force direct navigation
        instead of relying on runner- or container-level proxy inheritance.
        """
        text = E2E_WEBUI_PATH.read_text(encoding="utf-8")
        assert 'opts.add_argument("--no-proxy-server")' in text

    def test_remote_selenium_sidecar_bounds_session_and_cpu(self):
        """Every ``docker run`` of the Selenium sidecar must bound the Grid
        session lifetime and the browser's CPU/RAM appetite.

        From run #13456 (job #55860) the Grid reaped a live session mid-run:
        ``reason: session timed out due to inactivity`` at the 300s default,
        which turned the first test's slow ``drv.get`` into a
        TimeoutException and cascaded the remaining three into invalid-session
        failures. The sidecar is also a *sibling* container, so it inherited
        none of the job's ``--cpus``/``--memory`` and could pull the whole
        runner host into Chromium."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]

        # Both launch paths share one fenced helper. Keep the runtime resource
        # and session assertions on its actual Docker invocation.
        start = next(s for s in steps if s.get("name") == "Start pinned Selenium Chromium sidecar")
        check = next(s for s in steps if s.get("name") == "Check browser runtime")
        assert 'bash scripts/ci-selenium-sidecar.sh start "$selenium_image"' in start["run"]
        assert 'bash scripts/ci-selenium-sidecar.sh replace "$E2E_SELENIUM_IMAGE"' in check["run"]
        assert not any("docker run -d" in s.get("run", "") for s in steps)
        helper = (ROOT / "scripts" / "ci-selenium-sidecar.sh").read_text(encoding="utf-8")
        assert helper.count("docker run -d") == 1
        assert "docker run -d --pull=never" in helper
        assert 'timeout -k 5 600 docker pull "$image"' in helper
        assert helper.index("phase=preparing") < helper.index("docker pull") < helper.index("phase=starting")
        assert wf["jobs"]["e2e"]["timeout-minutes"] * 60 >= 600 + 2 * 180 + 600 + 120
        runs = [helper]

        job_timeout_seconds = wf["jobs"]["e2e"]["timeout-minutes"] * 60
        page_load_timeout = _e2e_page_load_timeout_seconds()

        for run in runs:
            # Only actual `-e NAME=...` flags count; the explanatory comment
            # above them names rejected variables deliberately.
            env_flags = re.findall(r"-e\s+([A-Z_]+)=", run)
            assert "SE_SESSION_TIMEOUT" not in env_flags, (
                "SE_SESSION_TIMEOUT is not a variable the pinned Selenium "
                "entrypoint recognises"
            )

            # Required, but it is the router's new-session wait, not the
            # reaper. The entrypoint always emits
            # `--session-request-timeout ${SE_SESSION_REQUEST_TIMEOUT}`, so
            # leaving it unset hands that flag no value at all.
            assert "SE_SESSION_REQUEST_TIMEOUT" in env_flags, (
                "SE_SESSION_REQUEST_TIMEOUT must stay set: the entrypoint emits "
                "--session-request-timeout unconditionally and an unset value "
                "leaves the flag valueless"
            )

            # The image exposes no dedicated env var for the reaper, so it has
            # to travel inside SE_OPTS, which the entrypoint appends verbatim.
            opts_match = re.search(r"-e\s+SE_OPTS=([\"'])([^\"']+)\1", run)
            assert opts_match, (
                "sidecar must set SE_OPTS to carry --session-timeout; it is the "
                "only hook the pinned entrypoint offers for the reaper"
            )
            se_opts = opts_match.group(2)

            # A repeat here is fatal: Grid answers "Can only specify option
            # --session-request-timeout once.", prints usage and exits 0, so
            # the sidecar never becomes ready and the run dies in "Check
            # browser runtime" instead of anywhere near a Selenium test.
            assert "--session-request-timeout" not in se_opts, (
                "--session-request-timeout is already emitted by the entrypoint "
                "and must not be repeated in SE_OPTS; the duplicate makes Grid "
                "exit 0 after printing usage, which reads as an unready Grid"
            )

            reaper_match = re.search(r"--session-timeout\s+(\d+)", se_opts)
            assert reaper_match, (
                "SE_OPTS must include --session-timeout; without it Grid uses "
                "its 300s idle-session reaper, which kills a live session "
                "mid-run and cascades every remaining test"
            )
            reaper_seconds = int(reaper_match.group(1))

            # The race that produced the cascade: a slow page load outlived the
            # reaper window, so Grid removed the session while the command was
            # still in flight.
            assert reaper_seconds > page_load_timeout, (
                f"reaper {reaper_seconds}s must exceed the client page-load "
                f"budget {page_load_timeout}s; otherwise the reaper wins the "
                "race and one slow drv.get still cascades the suite"
            )
            assert reaper_seconds < job_timeout_seconds, (
                f"reaper {reaper_seconds}s must stay below the job timeout "
                f"{job_timeout_seconds}s or a stale session outlives the job "
                "that owns it"
            )

            assert "--cpus=" in run, (
                "sidecar must carry --cpus; as a sibling container it inherits "
                "no job limit and can starve the runner host"
            )
            assert "--memory=" in run, (
                "sidecar must carry --memory for the same reason as --cpus"
            )

    def test_remote_selenium_readiness_dumps_diagnostics_and_retries_once(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]
        start = next(s for s in steps if s.get("name") == "Start pinned Selenium Chromium sidecar")
        check = next(s for s in steps if s.get("name") == "Check browser runtime")
        start_run = start["run"]
        check_run = check["run"]
        assert "E2E_SELENIUM_IMAGE" in start_run
        assert "docker run -d --rm" not in start_run
        assert "for attempt in 1 2" in check_run
        assert "timeout -k 5 20 docker inspect --format '{{json .State}}'" in check_run
        assert "timeout -k 5 20 docker logs --tail 200" in check_run
        assert 'bash scripts/ci-selenium-sidecar.sh replace "$E2E_SELENIUM_IMAGE"' in check_run
        assert "docker rm" not in check_run and "docker run" not in check_run
        assert '"$E2E_SELENIUM_IMAGE"' in check_run
        assert 'if [ "$attempt" -eq 2 ]; then' in check_run
        syntax = subprocess.run(
            ["bash", "-n"],
            input=check_run,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

    def test_e2e_step_is_unconditional_and_proves_non_skipped_execution(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]
        e2e_step = next(s for s in steps if s.get("name") == "E2E tests")
        assert "if" not in e2e_step
        run = e2e_step["run"]
        assert "pytest tests/test_webui_e2e.py -m e2e -q --junitxml=e2e-results.xml" in run
        assert "pytest -m e2e -q --junitxml=e2e-results.xml" not in run
        assert 'tests <= 0 or skipped != 0' in run
        assert "raise SystemExit(1)" in run

    def test_a_real_test_failure_still_fails_the_job(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["e2e"]["steps"]
        e2e_step = next(s for s in steps if s.get("name") == "E2E tests")
        run = e2e_step["run"]
        assert "set -euo pipefail" in run
        assert "|| true" not in run
        assert "continue-on-error" not in e2e_step

    def test_build_and_push_can_run_in_parallel_with_pr_qualification(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        assert wf["jobs"]["build-and-push"].get("needs") == ["scope"]

    def test_e2e_waits_for_python_matrix_before_starting(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        assert wf["jobs"]["e2e"].get("needs") == ["test"]


class TestE2eActuallyRunsSomewhere:
    """MAJOR audit finding: pytest -m "not host_smoke and not e2e" in
    ci.yml's test job deliberately excludes tests/test_webui_e2e.py's 4
    Selenium tests, and nothing anywhere ever ran them for real."""

    def test_e2e_job_exists_and_runs_the_e2e_marker(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        e2e_job = wf["jobs"].get("e2e")
        assert e2e_job is not None, "ci.yml must have a job that runs -m e2e"
        steps_text = json.dumps(e2e_job)
        assert "pytest tests/test_webui_e2e.py" in steps_text
        assert "-m e2e" in steps_text

    def test_e2e_job_provisions_remote_chromium_on_gitea_and_keeps_github_local_fallback(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        e2e_job = wf["jobs"]["e2e"]
        steps = e2e_job["steps"]
        assert "services" not in e2e_job, "act services replace the job network; keep existing runner connectivity"

        github_local = next(s for s in steps if s.get("name") == "Put preinstalled ChromeDriver on PATH")
        assert github_local["if"] == "github.server_url == 'https://github.com'"
        assert "CHROMEWEBDRIVER" in github_local["run"]

        start = next(s for s in steps if s.get("name") == "Start pinned Selenium Chromium sidecar")
        assert start["if"] == "github.server_url != 'https://github.com'"
        run = start["run"]
        assert 'bash scripts/ci-selenium-sidecar.sh start "$selenium_image"' in run
        helper = (ROOT / "scripts" / "ci-selenium-sidecar.sh").read_text(encoding="utf-8")
        assert 'docker inspect "$job_container"' in helper
        assert '--network "container:${job_container}"' in helper
        assert "ghcr.io/seleniumhq/standalone-chromium:" in run
        assert "@sha256:3400b92f1cddb2dfaaf358654e8f7d83d7be45192fb73c5f28c25faa28d36504" in run
        assert 'SELENIUM_REMOTE_URL=http://127.0.0.1:4444/wd/hub' in run

        cleanup = next(s for s in steps if s.get("name") == "Stop Selenium Chromium sidecar")
        assert "always()" in cleanup["if"]
        assert "github.server_url != 'https://github.com'" in cleanup["if"]
        run = cleanup["run"]
        assert run.strip() == "bash scripts/ci-selenium-sidecar.sh finalize"
        assert helper.count('docker rm -f "$id"') == 1
        assert 'docker container ls -a --no-trunc --filter "id=$id"' in helper
        assert "prune" not in helper
        assert "docker ps" not in helper
        assert 'starting) fail "unresolved creation:' in helper
        assert "continue-on-error" not in cleanup


class TestHostSmokeRunsAfterSuccessfulDeploy:
    """MANUAL-ONLY + post-deploy sequencing regression gates for host smoke.

    Regression gates: OAuth/SKIP -> RED; stale-SHA -> RED; and (new,
    unlike the host-smoke paths: filter it replaces) host smoke must run
    strictly AFTER a successful deploy of the exact commit being smoked —
    not before it, not in parallel with it, and not against whatever
    happened to be deployed at the moment.

    The old design ran host-smoke on a push-triggered `paths:` filter
    with NO ordering guarantee vs the deploy job at all — it could start
    the moment a relevant master push landed, racing (or landing before)
    deploy-from-registry.sh's own rollout of that same commit, so a live
    stack still running the previous BUILD_SHA passed the unverified
    host-smoke while the new commit's deploy had not even started.
    """

    def test_host_smoke_is_manual_dispatch_only(self):
        wf = _load_workflow(HOST_SMOKE_WORKFLOW_PATH)
        triggers = wf[True]
        assert "workflow_dispatch" in triggers
        assert "push" not in triggers, (
            "host-smoke must be manual-only; the authoritative run is a "
            "ci.yml job ordered after deploy, not a parallel push-trigger"
        )

    def test_ci_has_post_deploy_host_smoke_job(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        assert "host-smoke" in wf["jobs"]
        assert "deploy" in wf["jobs"]
        host_smoke = wf["jobs"]["host-smoke"]
        assert "deploy" in host_smoke.get("needs", []), (
            "host-smoke must run after deploy succeeded (needs: deploy)"
        )

    def test_host_smoke_job_has_fail_closed_pre_smoke_build_sha_check(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["host-smoke"]["steps"]
        run = "\n".join(s.get("run", "") for s in steps)
        assert "web-ssh-gateway" in run
        assert "mcp-server" in run
        assert "mcp-oauth" in run
        assert "printenv BUILD_SHA" in run
        assert "github.sha" in run
        assert "exit 1" in run
        assert "|| true" not in run, "fail-closed pre-smoke check must not swallow errors"

    def test_host_smoke_job_runs_full_make_host_smoke(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["host-smoke"]["steps"]
        run = "\n".join(s.get("run", "") for s in steps)
        assert "uv run make host-smoke" in run or "make host-smoke" in run

    def test_host_smoke_python_bootstrap_retries_and_falls_back_direct(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["host-smoke"]["steps"]
        setup = next(s for s in steps if s.get("name") == "Set up Python")
        run = setup["run"]

        assert "set -euo pipefail" in run
        assert "for attempt in 1 2 3" in run
        assert "UV_HTTP_TIMEOUT=60 /media/1TB/Anaconda/bin/uv sync --frozen --extra dev" in run
        assert "host-smoke uv sync attempt ${attempt}/3 failed" in run
        assert "host-smoke uv sync retries exhausted; trying one direct fallback without proxy env" in run
        assert (
            "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy "
            "-u ALL_PROXY -u all_proxy"
        ) in run
        assert '[ "$sync_ready" = "true" ] || exit 1' in run
        assert "continue-on-error" not in setup
        assert "|| true" not in run

    def test_make_host_smoke_sets_oauth_timeout_budget(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "MCP_SMOKE_TIMEOUT ?= 90" in makefile
        assert (
            "MCP_SMOKE_TIMEOUT=$(MCP_SMOKE_TIMEOUT) uv run pytest -m host_smoke -v"
            in makefile
        )

    def test_direct_oauth_test_sets_the_same_timeout_budget_when_absent(self):
        text = MCP_OAUTH_SMOKE_TEST.read_text(encoding="utf-8")
        assert 'env.setdefault("MCP_SMOKE_TIMEOUT", "90")' in text

    def test_direct_oauth_script_uses_the_same_timeout_default(self):
        text = MCP_OAUTH_SMOKE_SCRIPT.read_text(encoding="utf-8")
        assert 'os.environ.get("MCP_SMOKE_TIMEOUT", "90")' in text
        assert 'os.environ.get("MCP_SMOKE_TIMEOUT", "30")' not in text

    def test_oauth_testcase_is_exactly_one_host_smoke_test(self):
        """The OAuth black-box flow must be exactly one runnable testcase —
        a commit adding a SECOND test would silently weaken the
        "1 PASS, never SKIP" gate into "any one of these passes, the
        others may be skipped".  Guard the count instead."""
        text = MCP_OAUTH_SMOKE_TEST.read_text(encoding="utf-8")
        test_fns = [ln for ln in text.splitlines() if ln.strip().startswith("def test_")]
        assert len(test_fns) == 1, f"expected exactly one OAuth host-smoke testcase, got {test_fns}"
        assert "pytestmark = pytest.mark.host_smoke" in text


class TestHostSmokeCheckoutIsGiteaLocal:
    """host-smoke must source its checkout from this Gitea server by exact
    SHA instead of actions/checkout@v7 -- the self-hosted runner pool has no
    github.com egress for the action download, and the authoritative gate must
    prove the exact deployed commit, never the runner's mutable working tree.
    The GITEA_TOKEN secret is de-exported immediately, folded into a Basic
    Authorization extraHeader scoped to the exact full REPO_URL, and the raw
    token is cleared before any unrelated child process -- so the credential
    never appears in the URL, argv, git config, stdout, or any file.
    """

    @staticmethod
    def _job() -> dict:
        return _load_workflow(CI_WORKFLOW_PATH)["jobs"]["host-smoke"]

    @staticmethod
    def _checkout_step() -> dict:
        for step in _load_workflow(CI_WORKFLOW_PATH)["jobs"]["host-smoke"]["steps"]:
            if step.get("name") == "Checkout exact deployed commit from Gitea":
                return step
        raise AssertionError(
            "host-smoke has no 'Checkout exact deployed commit from Gitea' step"
        )

    @staticmethod
    def _checkout_run() -> str:
        return TestHostSmokeCheckoutIsGiteaLocal._checkout_step()["run"]

    @staticmethod
    def _single_line(lines: list[str], fragment: str) -> int:
        hits = [idx for idx, line in enumerate(lines) if fragment in line]
        assert len(hits) == 1, f"expected exactly one line containing {fragment!r}, got {hits}"
        return hits[0]

    @classmethod
    def _validator_module(cls) -> dict:
        run = cls._checkout_run()
        match = re.search(r"<<'PY'\n(?P<body>.*?)\nPY", run, re.DOTALL)
        assert match is not None, "checkout run must embed a <<'PY' URL validator heredoc"
        namespace: dict = {"__name__": "embedded_url_validator"}
        exec(compile(match.group("body"), "<embedded-url-validator>", "exec"), namespace)
        return namespace

    @classmethod
    def _validate(cls, raw_url: str) -> str:
        return cls._validator_module()["validate"](raw_url)

    def test_host_smoke_has_zero_actions_checkout_dependency(self):
        steps = self._job()["steps"]
        for step in steps:
            uses = step.get("uses", "")
            assert not uses.startswith("actions/checkout"), (
                "host-smoke must not use actions/checkout (github.com action download)"
            )
            assert not uses, "host-smoke must not use any third-party action"

    def test_host_smoke_job_contract_and_permissions_unchanged(self):
        job = self._job()
        assert job.get("needs") == ["deploy"]
        assert job["if"] == (
            "github.ref_name == 'master' && (github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/master' && inputs.expected_sha == github.sha)) && "
            "github.server_url != 'https://github.com'"
        )
        assert job["runs-on"] == "host-smoke-ci"
        assert job["timeout-minutes"] == 20
        assert job["permissions"] == {"contents": "read"}

    def test_checkout_is_first_step_and_later_steps_unchanged(self):
        names = [step.get("name", "") for step in self._job()["steps"]]
        assert names == [
            "Checkout exact deployed commit from Gitea",
            "Set up Python",
            "Fail-closed pre-smoke — all three containers must run this commit",
            "OAuth black-box smoke (must be exactly 1 PASS, never SKIP)",
            "PostgreSQL/Redis readiness host-smoke (must be exactly 3 PASS, never SKIP)",
            "Fail-closed post-OAuth — containers still on this commit",
            "Verify effective key-only SSH auth on both live executors",
            "Make host-smoke (full suite)",
            "Report",
        ]

    def test_repo_url_is_token_free_server_and_repository(self):
        run = self._checkout_run()
        assert 'REPO_URL="${{ github.server_url }}/${{ github.repository }}.git"' in run
        assert "github.server_url" not in run.replace(
            'REPO_URL="${{ github.server_url }}/${{ github.repository }}.git"', ""
        ), "REPO_URL is the only place the server_url expression may be used"

    def test_gitea_token_comes_only_from_secrets_in_step_env(self):
        step = self._checkout_step()
        assert step.get("env") == {"GITEA_TOKEN": "${{ secrets.GITEA_TOKEN }}"}
        assert "${{ secrets." not in step["run"], (
            "token must live in step env, never interpolated into the run body"
        )

    def test_run_body_has_no_literal_url_and_no_masking_or_failure_swallowing(self):
        step = self._checkout_step()
        run = step["run"]
        assert "://" not in run, "no literal URL scheme anywhere in the run body"
        assert "@" not in run, "no userinfo@host credential URL"
        assert "add-mask" not in run and "::add-mask" not in run
        assert "|| true" not in run
        assert "set +e" not in run
        assert "continue-on-error" not in step

    def test_run_body_deexports_secret_and_demotes_xtrace_before_unrelated_children(self):
        run = self._checkout_run()
        lines = run.splitlines()
        assert lines[0] == "set -euo pipefail"
        assert "set +x" in run
        assert "set -x" not in run
        assert self._single_line(lines, 'gitea_token="$GITEA_TOKEN"') < self._single_line(
            lines, "unset GITEA_TOKEN"
        )
        # A safe fixed PATH must be in place before the credential is derived.
        assert self._single_line(lines, 'export PATH="/usr/local/sbin') < self._single_line(
            lines, 'auth_header="Authorization: Basic $('
        )
        token_done = self._single_line(lines, "unset gitea_token")
        for marker in ("compgen -e", "mktemp -d", "grep -qxE", 'python3 -I -S - "$REPO_URL"', "git init -q"):
            assert token_done < self._single_line(lines, marker), (
                f"raw token must be cleared before the first unrelated child ({marker})"
            )
        assert self._single_line(lines, "compgen -e") < self._single_line(lines, "mktemp -d")

    def test_gitea_token_is_cleared_before_compgen_and_header_cleared_after_fetch(self):
        run = self._checkout_run()
        lines = run.splitlines()
        assert self._single_line(lines, 'gitea_token=""') < self._single_line(
            lines, "unset gitea_token"
        )
        assert self._single_line(lines, "unset gitea_token") < self._single_line(lines, "compgen -e")
        assert self._single_line(lines, "git fetch") < self._single_line(lines, 'auth_header=""')
        assert self._single_line(lines, 'auth_header=""') < self._single_line(
            lines, "unset auth_header"
        ), "the raw header must be unset promptly, right after the scoped fetch"

    def test_auth_header_is_complete_basic_authorization_header(self):
        run = self._checkout_run()
        assert 'auth_header="Authorization: Basic $(' in run
        assert "x-access-token:${gitea_token}" in run
        assert "base64" in run
        assert 'tr -d \'\\r\\n\'' in run, "portable base64 must strip CR/LF"
        assert "base64 -w0" not in run, "base64 -w0 is a GNU-ism; strip CR/LF with tr instead"
        assert run.count("Authorization: Basic ") == 1
        assert 'GIT_CONFIG_VALUE_0="$auth_header"' in run, (
            "the header must be passed to git by variable, never written literally"
        )

    def test_inherited_git_xdg_and_proxy_influences_neutralized_by_name_only(self):
        run = self._checkout_run()
        assert "for var_name in $(compgen -e); do" in run
        assert "GIT_*|XDG_CONFIG_HOME|SSH_ASKPASS|SSH_ASKPASS_REQUIRE|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|FTP_PROXY|NO_PROXY|http_proxy|https_proxy|all_proxy|ftp_proxy|no_proxy" in run
        assert 'unset "$var_name"' in run
        assert "printenv" not in run
        assert "env |" not in run and "env>" not in run and "/usr/bin/env" not in run
        assert " cut " not in run and "cut -" not in run

    def test_private_home_private_template_dir_and_global_config_disabled(self):
        run = self._checkout_run()
        assert 'private_home="$(mktemp -d)"' in run
        assert 'chmod 700 "$private_home"' in run
        assert 'mkdir -p "$private_home/git-template"' in run
        assert 'chmod 700 "$private_home/git-template"' in run, (
            "the private template dir must be chmod-700 under the private HOME"
        )
        assert 'export HOME="$private_home"' in run
        assert 'export GIT_TEMPLATE_DIR="$private_home/git-template"' in run
        assert "export GIT_CONFIG_GLOBAL=/dev/null" in run
        assert "export GIT_CONFIG_NOSYSTEM=1" in run
        assert "export GIT_TERMINAL_PROMPT=0" in run
        assert "GIT_ASKPASS" not in run, "askpass helper must be gone; use extraHeader only"
        assert "GIT_CONFIG_SYSTEM" not in run and "GIT_CONFIG_NOSYSTEM=1" in run

    def test_stale_workspace_git_purged_exactly_before_fresh_init(self):
        run = self._checkout_run()
        lines = run.splitlines()
        purge = self._single_line(lines, 'rm -rf -- "$GITHUB_WORKSPACE/.git"')
        assert "--" in run
        assert 'rm -rf -- "$GITHUB_WORKSPACE/.git"' in run
        for line in lines:
            if "rm -rf" in line:
                assert "$GITHUB_WORKSPACE/.git" in line or "$private_home" in line, (
                    "rm -rf is allowed only on the exact .git target and the private home"
                )
        assert self._single_line(lines, '[ -z "${GITHUB_WORKSPACE:-}" ]') < purge, (
            "GITHUB_WORKSPACE must be validated as set/non-empty before its .git is purged"
        )
        # The fail-closed shell-builtin-only guard must sit before the exact
        # .git purge and keep a visible marker for every rejection class:
        # absolute-path validation, all-slashes/root rejection, `..`-traversal
        # rejection, symlink rejection, and the existing-directory requirement.
        guarded = "\n".join(lines[:purge])
        for marker in (
            "not an absolute path",
            "all-slashes filesystem root",
            '"/../"',
            '[ -L "$GITHUB_WORKSPACE" ]',
            '[ ! -d "$GITHUB_WORKSPACE" ]',
        ):
            assert marker in guarded, (
                f"workspace guard marker {marker!r} must appear before the .git purge"
            )
        assert purge < self._single_line(lines, "git init -q")
        assert self._single_line(lines, "git init -q") < self._single_line(lines, "git remote add origin")
        assert self._single_line(lines, "git remote add origin") < self._single_line(lines, "git fetch")

    def test_url_validator_accepts_gitea_path_prefix_and_valid_ports(self):
        assert self._validate("https://gitea.example.com/org/repo.git") == "https://gitea.example.com/org/repo.git"
        assert self._validate("http://gitea.example.com/org/repo.git") == "http://gitea.example.com/org/repo.git"
        assert self._validate("http://gitea.example.com:3000/org/repo.git") == "http://gitea.example.com:3000/org/repo.git"
        assert self._validate("https://gitea.example.com/team/project/repo.git") == "https://gitea.example.com/team/project/repo.git"
        assert self._validate("http://gitea.example.com:1/org/repo.git") == "http://gitea.example.com:1/org/repo.git"
        assert self._validate("https://gitea.example.com:65535/org/repo.git") == "https://gitea.example.com:65535/org/repo.git"

    def test_url_validator_rejects_malformed_and_forbidden_urls(self):
        for bad in (
            "ftp://gitea.example.com/org/repo.git",
            "ssh://gitea.example.com/org/repo.git",
            "https:///org/repo.git",
            "https://user:pass@gitea.example.com/org/repo.git",
            "https://gitea.example.com/org/repo.git?x=1",
            "https://gitea.example.com/org/repo.git#frag",
            "https://gitea.example.com",
            "https://gitea.example.com/",
            "https://gitea.example.com//",
            "https://gitea.example.com:abc/org/repo.git",
            "https://gitea.example.com:0/org/repo.git",
            "https://gitea.example.com:65536/org/repo.git",
            "https://gitea.example.com/org/repo\u00a0.git",
            "https://gitea.example.com/org/repo\u007f.git",
        ):
            with pytest.raises(ValueError):
                self._validate(bad)

    def test_run_body_embeds_stdlib_only_no_network_url_validator(self):
        run = self._checkout_run()
        assert 'python3 -I -S - "$REPO_URL" <<' in run
        assert "python3 - \"$REPO_URL\" <<" not in run, (
            "the URL validator must run isolated (python3 -I -S), not from inherited env/site state"
        )
        body = self._validator_module()
        assert "validate" in body and "urlsplit" in body["validate"].__code__.co_names

    def test_fetch_credential_scoped_to_exact_repourl_single_fetch_redirects_off(self):
        run = self._checkout_run()
        lines = run.splitlines()
        assert lines.index("(") < lines.index(")")
        assert run.count("git fetch") == 1
        assert 'git fetch -q --no-tags --depth=1 origin "$EXPECTED_SHA"' in run
        open_idx = lines.index("(")
        close_idx = lines.index(")")
        fetch_idx = self._single_line(lines, "git fetch")
        assert open_idx < fetch_idx < close_idx, "the single fetch must live inside one subshell"
        assert self._single_line(lines, "export GIT_CONFIG_COUNT=2") < fetch_idx < close_idx
        assert 'export GIT_CONFIG_KEY_0="http.${REPO_URL}.extraHeader"' in run
        assert 'export GIT_CONFIG_VALUE_0="$auth_header"' in run
        assert 'export GIT_CONFIG_KEY_1="http.${REPO_URL}.followRedirects"' in run
        assert 'export GIT_CONFIG_VALUE_1="false"' in run
        assert run.count("GIT_CONFIG_COUNT") == 1 and run.count("git fetch") == 1

    def test_expected_sha_lowercase_40_hex_prefetch(self):
        run = self._checkout_run()
        assert "EXPECTED_SHA" in run
        assert "[0-9a-f]{40}" in run
        assert "lowercase 40-hex sha" in run

    def test_fetch_head_head_and_clean_tree_verified_before_and_after_checkout(self):
        run = self._checkout_run()
        assert "--no-tags" in run and "--depth=1" in run
        assert "FETCH_HEAD" in run and "rev-parse FETCH_HEAD" in run
        assert run.index("fetched commit") < run.index("git checkout"), (
            "FETCH_HEAD must be verified exact BEFORE the detached force checkout"
        )
        assert "git checkout" in run and "--detach" in run and "-f" in run
        assert run.index("git checkout") < run.index("git clean")
        assert "rev-parse HEAD" in run
        assert run.index("git checkout") < run.index("rev-parse HEAD"), (
            "HEAD must be re-verified AFTER the checkout"
        )
        assert "git status --porcelain" in run
        assert "worktree is not clean" in run


class TestPrBuildsAndSmokeTestsDockerArtifact:
    """P1 BLOCKER audit finding: a PR's `test` job only ever exercised
    the source tree -- ruff/mypy/pytest against files on disk -- never
    the actual Docker artifact. A broken Dockerfile, missing system
    dependency, bad COPY, or crashing entrypoint would first surface
    after merge (in build-and-push on master) or worse, in prod.
    """

    def test_build_and_push_job_runs_on_pull_request(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        job_if = wf["jobs"]["build-and-push"]["if"]
        assert "pull_request" in job_if

    def test_registry_login_and_push_steps_gated_to_real_push_only(self):
        """A PR run must build + smoke-test but never touch the registry
        or :latest for an unmerged commit."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        gated_names = {"Log in to the Gitea container registry", "Push web-ssh-gateway image", "Push mcp-server image"}
        for step in steps:
            if step.get("name") in gated_names:
                assert step.get("if") == "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/master' && inputs.expected_sha == github.sha))", (
                    f"{step['name']!r} must be gated to protected release events only"
                )

    def test_registry_login_uses_shared_bounded_retry_helper(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        build_steps = wf["jobs"]["build-and-push"]["steps"]
        deploy_steps = wf["jobs"]["deploy"]["steps"]
        build_login = next(step for step in build_steps if step.get("name") == "Log in to the Gitea container registry")
        deploy_login = next(step for step in deploy_steps if step.get("name") == "Log in to the Gitea container registry")

        for step in (build_login, deploy_login):
            run = step["run"]
            assert "ci-docker-login-retry.sh" in run
            assert "--password-stdin" not in run
            assert "scripts/ci-registry-token-stream.sh" in run
            assert "/deploy/secrets/registry.token" not in run

        script = REGISTRY_LOGIN_RETRY_SCRIPT.read_text(encoding="utf-8")
        assert 'IFS= read -r password' in script
        assert 'max_attempts=3' in script
        assert 'docker login "$registry" -u "$username" --password-stdin' in script
        assert "is_transient_failure" in script
        assert "non-transient error; not retrying" in script
        assert 'registry login failed after ${max_attempts} transient attempts' in script
        syntax = subprocess.run(
            ["bash", "-n", str(REGISTRY_LOGIN_RETRY_SCRIPT)],
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

    def test_build_and_smoke_test_steps_run_unconditionally(self):
        """The actual new coverage (build + smoke-test) must NOT be
        gated behind push -- that's the whole point of this fix."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        build_and_smoke_names = {
            "Build web-ssh-gateway image",
            "Build mcp-server image",
        }
        found = 0
        for step in steps:
            if step.get("name") in build_and_smoke_names:
                assert "if" not in step, f"{step['name']!r} must not be gated to push-only"
                found += 1
        assert found == len(build_and_smoke_names)

    @pytest.mark.parametrize("step_name", [
        "Build web-ssh-gateway image",
        "Build mcp-server image",
        "Build sshd executor image",
    ])
    def test_build_does_not_mutate_shared_release_tags(self, step_name):
        steps = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["build-and-push"]["steps"]
        run = next(step["run"] for step in steps if step.get("name") == step_name)
        assert not re.search(r"(?:^|\s)(?:-t|--tag)(?:\s|=)", run)
        assert '--iidfile "$iidfile"' in run
        assert 'set -euo pipefail' in run
        assert 'trap ' in run
        assert ':latest' not in run

    @pytest.mark.parametrize("step_name,env_name", [
        ("Build web-ssh-gateway image", "CI_SMOKE_GW_IMAGE_ID"),
        ("Build mcp-server image", "CI_SMOKE_MCP_IMAGE_ID"),
        ("Build sshd executor image", "CI_SMOKE_SSHD_IMAGE_ID"),
    ])
    @pytest.mark.parametrize("mode", [
        "success", "failed", "missing", "mismatch", "retry_missing", "fallback_missing",
        "retry_success", "fallback_success",
    ])
    def test_build_records_only_successful_immutable_id(
        self, tmp_path, monkeypatch, step_name, env_name, mode,
    ):
        steps = _load_workflow(CI_WORKFLOW_PATH)["jobs"]["build-and-push"]["steps"]
        run = next(step["run"] for step in steps if step.get("name") == step_name)
        run = run.replace("${{ github.sha }}", "a" * 40)
        # BUILD_TIME is now the deterministic commit SHA, not a wall-clock
        # timestamp; substitute the same placeholder the workflow would
        # render so the shell snippet stays executable.
        run = run.replace(
            "${{ github.event.pull_request.head.sha || github.sha }}", "a" * 40
        )
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "ci-docker-build-retry.sh").write_bytes(
            (ROOT / "scripts" / "ci-docker-build-retry.sh").read_bytes()
        )
        docker = tmp_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            "case \"$1\" in\n"
            "build)\n"
            "  shift; iidfile=''\n"
            "  while [ \"$#\" -gt 0 ]; do\n"
            "    case \"$1\" in\n"
            "      --iidfile) iidfile=\"$2\"; shift;;\n"
            "      -t|--tag) exit 99;;\n"
            "    esac\n"
            "    shift\n"
            "  done\n"
            "  test -n \"$iidfile\"\n"
            "  printf '%s\\n' \"$iidfile\" >> \"$IID_LOG\"\n"
            "  [ \"$MODE\" != missing ] || exit 0\n"
            "  case \"$MODE\" in\n"
            "  retry_*|fallback_*)\n"
            "    count=$(wc -l < \"$IID_LOG\")\n"
            "    limit=1; [[ \"$MODE\" != fallback_* ]] || limit=3\n"
            "    if [ \"$count\" -le \"$limit\" ]; then\n"
            "      printf '%s\\n' \"$EXPECTED_ID\" > \"$iidfile\"\n"
            "      echo 'TLS handshake timeout' >&2; exit 1\n"
            "    fi\n"
            "    [[ \"$MODE\" != *_missing ]] || exit 0\n"
            "    test ! -s \"$iidfile\" || exit 99;;\n"
            "  esac\n"
            "  printf '%s\\n' \"$EXPECTED_ID\" > \"$iidfile\"\n"
            "  [ \"$MODE\" != failed ] || exit 9;;\n"
            "image)\n"
            "  test \"$2\" = inspect && test \"$5\" = \"$EXPECTED_ID\"\n"
            "  if [ \"$MODE\" = mismatch ]; then echo wrong; else echo \"$EXPECTED_ID\"; fi;;\n"
            "*) exit 99;;\n"
            "esac\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        env_file = tmp_path / "github-env"
        iid_log = tmp_path / "iid-log"
        image_id = "sha256:" + "b" * 64
        monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
        monkeypatch.setenv("GITHUB_ENV", str(env_file))
        monkeypatch.setenv("IID_LOG", str(iid_log))
        monkeypatch.setenv("EXPECTED_ID", image_id)
        monkeypatch.setenv("MODE", mode)
        monkeypatch.setenv("CI_DOCKER_BUILD_RETRY_DELAY_SECONDS", "0")
        monkeypatch.setenv("CI_DOCKER_BUILD_MAX_ATTEMPTS", "3")
        for key in ("DOCKER_HTTP_PROXY", "DOCKER_HTTPS_PROXY", "DOCKER_NO_PROXY"):
            monkeypatch.setenv(key, "")
        result = subprocess.run(
            ["bash", "-c", run], cwd=tmp_path, capture_output=True, text=True, check=False,
        )
        if mode in {"success", "retry_success", "fallback_success"}:
            assert result.returncode == 0, result.stderr
            assert env_file.read_text() == f"{env_name}={image_id}\n"
        else:
            assert result.returncode != 0
            assert not env_file.exists()
        attempts = iid_log.read_text().splitlines()
        assert len(attempts) == (4 if mode.startswith("fallback_") else 2 if mode.startswith("retry_") else 1)
        assert all(not Path(name).exists() for name in attempts)

    def test_pre_push_smoke_uses_immutable_local_image_ids(self):
        """The smoke gate runs before registry push, so it must never fall
        back to pulling an exact-SHA tag that does not exist remotely yet."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        by_name = {step.get("name"): step for step in steps}

        expected = {
            "Build web-ssh-gateway image": (
                "CI_SMOKE_GW_IMAGE_ID",
                "agent-ssh-gateway:${{ github.sha }}",
            ),
            "Build mcp-server image": (
                "CI_SMOKE_MCP_IMAGE_ID",
                "mcp-server:${{ github.sha }}",
            ),
            "Build sshd executor image": (
                "CI_SMOKE_SSHD_IMAGE_ID",
                "ssh-gateway-sshd:${{ github.sha }}",
            ),
        }
        for step_name, (env_name, exact_tag) in expected.items():
            run = by_name[step_name]["run"]
            assert "docker image inspect --format '{{.Id}}'" in run
            assert exact_tag not in run
            assert '--iidfile "$iidfile"' in run
            assert '="$(cat "$iidfile")"' in run
            assert "^sha256:[0-9a-f]{64}$" in run
            assert f'echo "{env_name}=' in run
            assert '" >> "$GITHUB_ENV"' in run

        smoke = by_name[
            "Smoke-test built images (before pushing, on a push; standalone, on a PR)"
        ]["run"]
        for env_name, exact_tag in expected.values():
            assert f"${env_name}" in smoke
            assert exact_tag not in smoke
        assert "manifest unknown" in smoke

    @pytest.mark.parametrize("mode,exit_code,removed", [
        ("ok", 0, ["a", "b"]),
        ("early_cleanup", 0, ["a", "b"]),
        ("cleanup_failed", 1, ["a", "b", "a"]),
        ("cancel", 143, ["a", "b"]),
        ("second_failed", 19, ["a"]),
        ("invalid_id", 1, ["a"]),
        ("changed_command", 1, []),
    ])
    def test_pre_push_smoke_owns_exact_ids_and_bounds_orphan_lifetime(
        self, tmp_path, mode, exit_code, removed,
    ):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        smoke = next(
            step["run"] for step in wf["jobs"]["build-and-push"]["steps"]
            if step.get("name", "").startswith("Smoke-test built images")
        )
        # Execute the real creation/trap prefix with a fake Engine. It must
        # not stop a name collision, remove volumes, or probe a foreign ID.
        # The #985 acceptance window is gated on a runner-evaluated
        # expression the Actions runner evaluates before the shell sees it;
        # substitute a literal false so this harness exercises the
        # fall-through path exactly as a non-window run would.
        prefix = (
            smoke.split("fail=false", 1)[0]
            .replace("${{ github.run_id }}", "12345")
            .replace(
                "${{ github.event_name == 'pull_request' && github.event.pull_request.head.ref == 'test/smoke-runner-loss-985' }}",
                "false",
            )
        )
        stub = r'''
docker() {
    case "$1 $2" in
      "image inspect")
        if [ "$MODE" = changed_command ]; then
          printf '["different-entrypoint"] ["wrong"]\n'
        elif [ "$4" != '{{json .Config.Entrypoint}} {{json .Config.Cmd}}' ]; then
          return 98
        elif [ "$5" = "$CI_SMOKE_GW_IMAGE_ID" ]; then
          printf 'null ["uvicorn","app.main:app","--host","0.0.0.0","--port","8085","--proxy-headers"]\n'
        else
          printf 'null ["python","scripts/mcp_streamable_http_serve.py"]\n'
        fi
        ;;
      "run -d")
        printf '%s\n' "$*" >> "$RUN_LOG"
        [[ "$*" == *"--init --restart=no --entrypoint /usr/bin/timeout"* ]] || return 96
        [[ "$*" == *"--signal=TERM --kill-after=15s 900s"* ]] || return 97
        case "$4" in
          ci-smoke-gateway-12345) printf '%064d\n' 0 | tr 0 a ;;
          ci-smoke-mcp-12345)
            case "$MODE" in
              second_failed) return 19 ;;
              invalid_id) echo "not-an-id" ;;
              *) printf '%064d\n' 0 | tr 0 b ;;
            esac ;;
          *) return 95 ;;
        esac
        ;;
      "rm -f")
        [[ "$#" = 3 && "$3" =~ ^[ab]{64}$ ]] || return 94
        printf '%s\n' "$3" >> "$REMOVE_LOG"
        if [[ "$MODE" = cleanup_failed && "$3" =~ ^a{64}$ ]]; then return 21; fi
        ;;
      *) return 99 ;;
    esac
}
'''
        run_log, remove_log = tmp_path / "run", tmp_path / "removed"
        env = {
            "PATH": "/usr/bin:/bin", "MODE": mode,
            "RUN_LOG": str(run_log), "REMOVE_LOG": str(remove_log),
            "CI_SMOKE_GW_IMAGE_ID": "sha256:" + "1" * 64,
            "CI_SMOKE_MCP_IMAGE_ID": "sha256:" + "2" * 64,
            "CI_SMOKE_SSHD_IMAGE_ID": "sha256:" + "3" * 64,
        }
        finish = {
            "cancel": '\nkill -TERM "$$"\n',
            "early_cleanup": "\ncleanup\nexit 0\n",
            "cleanup_failed": "\ncleanup\nexit 0\n",
        }.get(mode, "\nexit 0\n")
        result = subprocess.run(
            ["bash", "-c", stub + prefix + finish], env=env,
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert result.returncode == exit_code, result.stdout + result.stderr
        assert (remove_log.read_text().splitlines() if remove_log.exists() else []) == [
            char * 64 for char in removed
        ]
        if mode == "changed_command":
            assert not run_log.exists()
        else:
            assert len(run_log.read_text().splitlines()) == 2

    def test_pre_push_smoke_matches_application_memory_ceiling(self):
        """Standalone gateway/MCP smoke containers must stay within the
        production-class 1 GiB application ceiling instead of running
        unconstrained on the shared Docker runner."""
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        by_name = {step.get("name"): step for step in steps}
        smoke = by_name[
            "Smoke-test built images (before pushing, on a push; standalone, on a PR)"
        ]["run"]

        ceiling = "--memory=1g --memory-swap=1g"
        assert smoke.count(ceiling) == 2
        gateway_run = smoke.split('docker run -d --name "$GW_NAME"', 1)[1].split(
            '"$CI_SMOKE_GW_IMAGE_ID"', 1
        )[0]
        mcp_run = smoke.split('docker run -d --name "$MCP_NAME"', 1)[1].split(
            '"$CI_SMOKE_MCP_IMAGE_ID"', 1
        )[0]
        assert ceiling in gateway_run
        assert ceiling in mcp_run


class TestDeployProvisionsComposeRegistryAuth:
    """The post-merge deploy lane owns private-registry auth provisioning.

    The registry token must stay in the shared infra-quart token file and reach
    Docker only over stdin.  MCP receives only the non-secret operator volume name.
    """

    @staticmethod
    def _job() -> dict:
        return _load_workflow(CI_WORKFLOW_PATH)["jobs"]["deploy"]

    def test_deploy_job_declares_only_the_nonsecret_auth_volume_name(self):
        env = self._job()["env"]
        assert env["MCP_COMPOSE_DOCKER_CONFIG_VOLUME"] == "mcp-compose-registry-auth"
        assert "REGISTRY_TOKEN" not in env

    def test_provisioning_runs_after_registry_login_and_before_deploy(self):
        names = [step.get("name") for step in self._job()["steps"]]
        assert names.index("Log in to the Gitea container registry") < names.index(
            "Provision Compose registry auth volume"
        ) < names.index("Deploy, smoke-test, roll back on failure")

    def test_provisioning_uses_secret_via_stdin_and_digest_pinned_mcp_image(self):
        step = next(
            step
            for step in self._job()["steps"]
            if step.get("name") == "Provision Compose registry auth volume"
        )
        assert step.get("env", {}) == {}, (
            "the provisioning step must not receive REGISTRY_TOKEN; it should reuse "
            "the authenticated Docker config created by the preceding login step"
        )
        assert step.get("shell") == "bash", (
            "the provisioning script uses set -o pipefail and must run under bash, "
            "not the runner's default /bin/sh"
        )

        run = step["run"]
        assert "${{ secrets.REGISTRY_TOKEN }}" not in run
        assert "REGISTRY_TOKEN" not in run
        assert "set -euo pipefail" in run
        assert 'auth_volume="${MCP_COMPOSE_DOCKER_CONFIG_VOLUME:?' in run
        assert 'auth_config="${DOCKER_CONFIG:-$HOME/.docker}/config.json"' in run
        assert 'test -s "$auth_config"' in run
        assert 'docker volume create "$auth_volume"' in run
        assert 'runner_tag="$REGISTRY/gpakoh/mcp-server:${{ github.sha }}"' in run
        assert 'docker pull "$runner_tag"' in run
        assert "RepoDigests" in run
        assert "@sha256:" in run
        assert "--user 0:0" in run
        assert '-v "$auth_volume:/docker-config"' in run
        assert "--entrypoint /bin/sh" in run
        assert "cat > /docker-config/config.json" in run
        assert "chmod 600 /docker-config/config.json" in run
        assert '< "$auth_config"' in run
        assert 'login "$REGISTRY"' not in run
        assert "--entrypoint /usr/bin/docker" not in run
        assert "--password-stdin" not in run

        syntax = subprocess.run(
            ["bash", "-n"],
            input=run.replace("${{ github.sha }}", "0" * 40),
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr


class TestLocalPythonQualification:
    """PR qualification must not depend on resolving GitHub-hosted actions."""

    def test_python_jobs_checkout_exact_event_sha_without_third_party_actions(self):
        workflow = _load_workflow(CI_WORKFLOW_PATH)

        for job_name in ("test", "e2e"):
            job = workflow["jobs"][job_name]
            serialized = json.dumps(job)
            assert "actions/setup-python" not in serialized, job_name

            # GitHub mirror: exact-SHA fetch with github.token, no
            # GITEA_TOKEN and no third-party action. Gitea: the exact-SHA
            # fetch below it.
            github_checkout, checkout = job["steps"][0], job["steps"][1]
            assert github_checkout["name"] == "Checkout exact event commit from GitHub", job_name
            assert github_checkout["if"] == "github.server_url == 'https://github.com'", job_name
            assert "uses" not in github_checkout, job_name
            assert github_checkout["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}, job_name
            assert 'expected_sha="${{ github.event.pull_request.head.sha || github.sha }}"' in github_checkout["run"], job_name
            assert checkout["name"] == "Checkout exact event commit from Gitea", job_name
            assert checkout["if"] == "github.server_url != 'https://github.com'", job_name
            assert checkout["env"] == {"GITEA_TOKEN": "${{ secrets.GITEA_TOKEN }}"}, job_name
            run = checkout["run"]
            assert 'expected_sha="${{ github.event.pull_request.head.sha || github.sha }}"' in run
            assert "git fetch -q --no-tags origin \"$expected_sha\" '+refs/heads/*:refs/remotes/origin/*'" in run
            assert 'test "$(git rev-parse HEAD)" = "$expected_sha"' in run
            assert 'test -z "$(git status --porcelain)"' in run

    def test_uv_jobs_provision_and_verify_requested_python_before_sync(self):
        workflow = _load_workflow(CI_WORKFLOW_PATH)
        requested_by_job = {
            "test": 'requested_python="${{ matrix.python-version }}"',
            "e2e": 'requested_python="3.12"',
        }

        for job_name, requested_line in requested_by_job.items():
            steps = workflow["jobs"][job_name]["steps"]
            install_step = next(
                step
                for step in steps
                if step.get("name") == "Install package (frozen lockfile)"
            )
            run = str(install_step.get("run", ""))
            assert requested_line in run, job_name
            assert "pip_install=(python -m pip)" in run, job_name
            assert "command -v pip3" in run, job_name
            assert "command -v pip" in run, job_name
            assert "python -m venv .ci-bootstrap-venv" in run, job_name
            assert '"${pip_install[@]}" install uv' in run, job_name
            assert 'uv python find "$requested_python"' in run, job_name
            assert 'uv python install "$requested_python"' in run, job_name
            assert 'actual_python="$("$python_path" -c' in run, job_name
            assert 'if [ "$actual_python" != "$requested_python" ]; then' in run, job_name
            assert 'export UV_PYTHON="$python_path"' in run, job_name
            assert 'echo "UV_PYTHON=$python_path" >> "$GITHUB_ENV"' in run, job_name
            assert run.index("actual_python=") < run.index("uv sync --frozen --extra dev"), job_name


class TestInstallPackageNetworkResilience:
    """CI dependency installation must tolerate the same runner egress
    failures that later affected pip-audit; otherwise the audit step never
    gets a chance to run.
    """

    def test_install_steps_retry_uv_install_and_uv_sync(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        for job_name in ("test", "e2e"):
            steps = wf["jobs"][job_name]["steps"]
            run = next(s for s in steps if s.get("name") == "Install package (frozen lockfile)")["run"]

            assert "for attempt in 1 2 3 4 5" in run
            assert '"${pip_install[@]}" install uv' in run
            assert "UV_HTTP_TIMEOUT=60 uv sync --frozen --extra dev" in run
            assert "uv sync attempt ${attempt}/5 failed" in run
            assert 'sleep "$delay"' in run
            assert "pip install uv retries exhausted; trying one direct fallback without proxy env" in run
            assert "uv sync retries exhausted; trying one direct fallback without proxy env" in run
            assert "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy" in run
            assert 'if [ "$uv_ready" != "true" ] && [ -n "${CI_PACKAGE_HTTP_PROXY:-}${CI_PACKAGE_HTTPS_PROXY:-}" ]' not in run
            assert 'if [ -n "${CI_PACKAGE_HTTP_PROXY:-}${CI_PACKAGE_HTTPS_PROXY:-}" ]; then\n            echo "::warning::uv sync retries exhausted' not in run
            assert run.rstrip().endswith("exit 1")

    def test_python_jobs_wire_optional_package_proxy_secrets(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        expected_env = {
            "CI_PACKAGE_HTTP_PROXY": "${{ secrets.CI_PACKAGE_HTTP_PROXY }}",
            "CI_PACKAGE_HTTPS_PROXY": "${{ secrets.CI_PACKAGE_HTTPS_PROXY }}",
            "CI_PACKAGE_NO_PROXY": "${{ secrets.CI_PACKAGE_NO_PROXY }}",
        }
        for job_name in ("test", "e2e"):
            job = wf["jobs"][job_name]
            for key, value in expected_env.items():
                assert job["env"][key] == value

    def test_package_proxy_is_exported_before_dependency_install_without_literal_ip(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        for job_name in ("test", "e2e"):
            steps = wf["jobs"][job_name]["steps"]
            names = [step.get("name", step.get("uses")) for step in steps]
            configure_index = names.index("Configure package proxy")
            install_index = names.index("Install package (frozen lockfile)")
            assert configure_index < install_index

            run = steps[configure_index]["run"]
            assert "CI_PACKAGE_HTTP_PROXY" in run
            assert "CI_PACKAGE_HTTPS_PROXY" in run
            assert "CI_PACKAGE_NO_PROXY" in run
            assert "HTTP_PROXY=$CI_PACKAGE_HTTP_PROXY" in run
            assert "http_proxy=$CI_PACKAGE_HTTP_PROXY" in run
            assert "HTTPS_PROXY=$package_https_proxy" in run
            assert "https_proxy=$package_https_proxy" in run
            assert "NO_PROXY=$package_no_proxy" in run
            assert "no_proxy=$package_no_proxy" in run
            assert not RFC1918_LITERAL_RE.search(run), (
                "Configure package proxy must carry the address through CI secrets, "
                "never as a hardcoded RFC1918 literal"
            )
            assert "CI package proxy enabled" in run

    def test_package_proxy_does_not_turn_dependency_or_audit_failures_optional(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        for job_name in ("test", "e2e"):
            configure_run = next(
                s for s in wf["jobs"][job_name]["steps"] if s.get("name") == "Configure package proxy"
            )["run"]
            install_run = next(
                s for s in wf["jobs"][job_name]["steps"] if s.get("name") == "Install package (frozen lockfile)"
            )["run"]
            assert "continue-on-error" not in configure_run
            assert "|| true" not in configure_run
            assert "continue-on-error" not in install_run
            assert "|| true" not in install_run
        # pip-audit moved to the `test-gates` job when the unit suite was
        # sharded; the `test` job now only fans out the six unit shards.
        pip_audit = next(
            s for s in wf["jobs"]["test-gates"]["steps"] if s.get("name") == "pip-audit"
        )
        assert "continue-on-error" not in pip_audit
        assert "|| true" not in pip_audit["run"]


class TestPipAuditNetworkResilience:
    """CI must distinguish a real vulnerability finding from transient
    advisory-service failures (network exceptions AND HTTP 5xx "Server
    Error" responses), and give OSV enough retry budget to survive the
    runner pool's intermittent TLS/read-timeout and 5xx path.
    """

    def test_pip_audit_uses_extended_osv_timeout_and_retry_budget(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        # pip-audit lives in `test-gates` after the unit suite was sharded.
        steps = wf["jobs"]["test-gates"]["steps"]
        step = next(s for s in steps if s.get("name") == "pip-audit")
        run = step["run"]

        assert "max_attempts=5" in run
        assert "timeout_seconds=60" in run
        assert "api.osv.dev" in run
        assert 'export NO_PROXY="$audit_no_proxy" no_proxy="$audit_no_proxy"' in run
        assert '--timeout "$timeout_seconds"' in run
        assert 'for attempt in $(seq 1 "$max_attempts")' in run
        assert 'sleep "$delay"' in run

    def test_pip_audit_retry_signature_covers_osv_tls_handshake_timeouts(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["test-gates"]["steps"]
        run = next(s for s in steps if s.get("name") == "pip-audit")["run"]

        for signature in (
            "ReadTimeout",
            "ConnectTimeout",
            "TimeoutError",
            "SSLError",
            "ProxyError",
            "RemoteDisconnected",
            "handshake operation timed out",
        ):
            assert signature in run

    def test_pip_audit_real_findings_still_fail_without_retry(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["test-gates"]["steps"]
        run = next(s for s in steps if s.get("name") == "pip-audit")["run"]

        assert "exit $status" in run
        assert "continue" in run
        assert run.index("grep -qE") < run.index("continue") < run.index("exit $status")

    @staticmethod
    def _pip_audit_run() -> str:
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["test-gates"]["steps"]
        return next(s for s in steps if s.get("name") == "pip-audit")["run"]

    @classmethod
    def _retry_signature(cls) -> re.Pattern[str]:
        """Compile the workflow's own single grep -qE retry classifier, so the
        regression assertions below exercise the exact signature CI runs."""
        run = cls._pip_audit_run()
        match = re.search(r'grep -qE "([^"]+)"', run)
        assert match is not None, (
            "pip-audit must gate every retry behind a single grep -qE signature"
        )
        return re.compile(match.group(1))

    def test_pip_audit_retry_signature_classifies_http_5xx_server_errors(self):
        """osv.dev answering HTTP 5xx (PR #344 run #11810: `HTTPError: 501
        Server Error: Not Implemented`) is an external-service failure and
        must be retried. requests renders every 5xx as "<code> Server Error:
        <reason> for url: ...", so that narrow class is the recognition seam.
        """
        run = self._pip_audit_run()
        signature = self._retry_signature()

        assert "HTTPError: 5[0-9]{2} Server Error" in run
        for server_error in (
            "HTTPError: 501 Server Error: Not Implemented for url: https://api.osv.dev/v1/query",
            "HTTPError: 503 Server Error: Service Unavailable for url: https://api.osv.dev/v1/query",
            "HTTPError: 500 Server Error: Internal Server Error for url: https://api.osv.dev/v1/query",
        ):
            assert signature.search(server_error) is not None, server_error

    def test_pip_audit_5xx_only_4xx_and_findings_stay_immediate_fail(self):
        """Only the 5xx "Server Error" class may retry: 4xx "Client Error"
        responses and real vulnerability findings are clean, structured
        failures that must fail on the first attempt, no retry."""
        run = self._pip_audit_run()
        signature = self._retry_signature()

        assert "Client Error" not in run, "4xx must never be a retry signature"
        for non_retryable in (
            "HTTPError: 404 Client Error: Not Found for url: https://api.osv.dev/v1/query",
            "HTTPError: 400 Client Error: Bad Request for url: https://api.osv.dev/v1/query",
            "Found 2 known vulnerabilities in 2 packages",
            "4 packages have known vulnerabilities",
        ):
            assert signature.search(non_retryable) is None, non_retryable
        assert "exit $status" in run

    def test_pip_audit_persistent_5xx_fails_closed_after_attempt_budget(self):
        """A persistent 5xx burns all max_attempts=5 and must still exit 1:
        the retryable 5xx/network class only ever `continue`s while
        attempt < max_attempts, then aborts the job on the final iteration;
        the sole exit-0 path is a status-0 run before the classifier."""
        run = self._pip_audit_run()
        lines = run.splitlines()
        stripped = [line.strip() for line in lines]

        assert "HTTPError: 5[0-9]{2} Server Error" in run
        assert "max_attempts=5" in run
        assert "timeout_seconds=60" in run

        grep_idx = next(
            i for i, line in enumerate(stripped) if line.startswith('if grep -qE')
        )
        continue_idx = next(i for i, line in enumerate(stripped) if line == "continue")
        persist_idx = next(
            i for i, line in enumerate(stripped) if line.startswith("echo \"::error::pip-audit failed after")
        )
        exit1_idx = next(i for i, line in enumerate(stripped) if line == "exit 1")
        assert grep_idx < continue_idx < persist_idx < exit1_idx, (
            "a retryable 5xx/network failure must retry up to the attempt "
            "budget, then fail closed with exit 1"
        )

        exit0_idx = next(i for i, line in enumerate(stripped) if line == "exit 0")
        assert exit0_idx < grep_idx, "the only exit-0 path is an immediate status-0 success"
        assert "exit 0" not in "\n".join(lines[grep_idx:])


class TestMakeCheckMirrorsCiExactly:
    """MAJOR audit finding (CI-04): `make check`'s pytest invocation and
    ci.yml's were two separately-maintained implementations of "run the
    tests" -- `make check` silently dropped the coverage floor, the
    flaky-test rerun handling, and the collection-count floor, so it
    could pass locally on a change that would fail in CI.

    Fixed at the root instead of just re-syncing the flags a second time:
    ci.yml's steps now call the Makefile targets directly (make lint,
    make mypy, make test-unit, make test-integration, make test-smoke,
    make test-count, make lockfile-check) --
    there is exactly one place these flags are written down, so the two
    can no longer drift apart silently the way they already had once.
    """

    def test_unit_timeout_budget_is_configurable_and_below_outer_job_budget(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        wf = _load_workflow(CI_WORKFLOW_PATH)

        assert "PYTEST_UNIT_TIMEOUT ?= 70m" in makefile
        assert "timeout --signal=TERM --kill-after=30s $(PYTEST_UNIT_TIMEOUT) uv run pytest" in makefile
        assert "timeout --signal=TERM --kill-after=30s 25m uv run pytest" not in makefile
        assert wf["jobs"]["test"]["timeout-minutes"] == 90

    def test_unit_runner_emits_keepalive_while_pytest_is_silent(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "PYTEST_UNIT_KEEPALIVE_SECONDS ?= 60" in makefile
        assert "pytest unit keepalive:" in makefile
        assert "sleep $(PYTEST_UNIT_KEEPALIVE_SECONDS)" in makefile
        assert "date -u +%Y-%m-%dT%H:%M:%SZ" in makefile
        assert makefile.index("pytest unit keepalive:") < makefile.index("timeout --signal=TERM")

    def test_unit_runner_cleans_up_keepalive_and_preserves_pytest_status(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "cleanup_heartbeat()" in makefile
        assert "trap cleanup_heartbeat EXIT INT TERM" in makefile
        assert 'heartbeat_pid="$$!"' in makefile
        assert 'status="$$?"' in makefile
        assert "cleanup_heartbeat; \\\n\texit \"$$status\"" in makefile

    def test_makefile_owns_the_coverage_floor_and_rerun_handling(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        for flag in ("--cov-fail-under=69", "--reruns 2", "--only-rerun 'WebSocketDisconnect'"):
            assert flag in makefile, f"Makefile missing {flag!r}"

    def test_ci_test_step_calls_make_test_unit_not_a_duplicate_pytest_invocation(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["test"]["steps"]
        step = next(s for s in steps if s.get("name") == "Tests + coverage")
        assert step["run"].strip().startswith("make test-unit")
        # The flags themselves must NOT be duplicated here -- if they are,
        # the two really have drifted apart again.
        for flag in ("--cov-fail-under=69", "--reruns 2"):
            assert flag not in step["run"]

    def test_ci_lint_mypy_lockfile_testcount_steps_call_make_targets(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        # The non-test gates (lint, mypy, lockfile, integration, smoke, count)
        # live in `test-gates` now that `test` fans out the six unit shards.
        steps = {s.get("name"): s.get("run", "").strip() for s in wf["jobs"]["test-gates"]["steps"]}
        assert steps.get("Lockfile freshness") == "make lockfile-check"
        assert steps.get("Ruff") == "make lint"
        assert steps.get("Mypy") == "make mypy"
        assert steps.get("Integration tests") == "make test-integration"
        assert steps.get("Portable smoke tests") == "make test-smoke"
        assert steps.get("Verify test count") == "make test-count"

    def test_make_check_verifies_lockfile_and_test_count(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "check: lockfile-check lint mypy compileall test test-count" in makefile
        assert "uv lock --check" in makefile
        assert "3500" in makefile


class TestCanonicalCiEntrypoints:
    """P1 MAJOR audit finding (TEST-08/CI-04): no canonical top-level
    `ci`/`test-unit`/`test-integration`/`test-smoke` commands existed --
    only `test` (unit tests) and `check` (the full local gate), with no
    dedicated name for integration or smoke runs and nothing named `ci`
    at all.
    """

    def test_canonical_targets_exist(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        for target in ("ci:", "test-unit:", "test-integration:", "test-smoke:"):
            assert target in makefile, f"Makefile missing canonical target {target!r}"

    def test_ci_target_runs_the_full_local_gate(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "ci: check test-integration test-smoke" in makefile

    def test_test_is_a_backward_compatible_alias_for_test_unit(self):
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "test: test-unit" in makefile

    def test_test_smoke_is_portable_and_host_smoke_stays_separate(self):
        """Canonical CI has portable smoke; live host checks stay separate."""
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "test-smoke:" in makefile
        assert "uv run pytest -m smoke -q" in makefile
        assert "host-smoke:" in makefile
        assert "uv run pytest -m host_smoke -v" in makefile
        assert "test-smoke: host-smoke" not in makefile



class TestSshdVersionedArtifact:
    """The executor image must be built, smoke-tested and pushed by CI."""

    def test_sshd_dockerfile_has_no_release_specific_metadata(self):
        text = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        for name in ("BUILD_SHA", "BUILD_TIME"):
            assert not re.search(rf"^(ARG|ENV|LABEL) .*{name}", text, re.MULTILINE)
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        build = next(s for s in steps if s.get("name") == "Build sshd executor image")
        assert "--build-arg BUILD_SHA" not in build["run"]
        assert "--build-arg BUILD_TIME" not in build["run"]
        assert "date -u" not in build["run"]
        for name in ("Build web-ssh-gateway image", "Build mcp-server image"):
            run = next(s for s in steps if s.get("name") == name)["run"]
            assert "--build-arg BUILD_SHA" in run
            assert "--build-arg BUILD_TIME" in run
            # BUILD_TIME must be a deterministic function of the commit:
            # a wall-clock `date -u` makes every rerun of the same SHA
            # produce a different image ID, which the immutable SHA-tag
            # guard in scripts/ci-docker-push-pinned.sh then refuses.
            assert "date -u" not in run
            assert "github.sha" in run.split("--build-arg BUILD_TIME=", 1)[1].splitlines()[0]

    def test_ci_builds_and_smoke_tests_sshd_executor_image(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        build = next(s for s in steps if s.get("name") == "Build sshd executor image")
        assert "docker/sshd/Dockerfile" in build["run"]
        assert '--iidfile "$iidfile"' in build["run"]
        assert "ssh-gateway-sshd:${{ github.sha }}" not in build["run"]
        smoke = next(
            s
            for s in steps
            if s.get("name") == "Smoke-test built images (before pushing, on a push; standalone, on a PR)"
        )
        assert "$CI_SMOKE_SSHD_IMAGE_ID" in smoke["run"]
        assert "ssh-gateway-sshd:${{ github.sha }}" not in smoke["run"]
        assert "sshd -t" in smoke["run"]

    def test_ci_pushes_sshd_only_on_push_events(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        steps = wf["jobs"]["build-and-push"]["steps"]
        push = next(s for s in steps if s.get("name") == "Push sshd executor image")
        assert push.get("if") == "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/master' && inputs.expected_sha == github.sha))"
        assert "bash scripts/ci-docker-push-pinned.sh" in push["run"]
        assert '"$CI_SMOKE_SSHD_IMAGE_ID"' in push["run"]
        assert '"$REGISTRY/gpakoh/ssh-gateway-sshd"' in push["run"]
        assert '"${{ github.sha }}"' in push["run"]

    def test_sshd_dockerfile_installs_ripgrep(self):
        """The agent's grep tool shells out to `rg` on the SSH target, so
        the executor image must install ripgrep in its apk add line."""
        text = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        apk_line = next(line for line in text.splitlines() if "apk add" in line)
        assert "ripgrep" in apk_line

    def test_sshd_release_digest_flows_from_lkg_to_host_smoke(self):
        wf = _load_workflow(CI_WORKFLOW_PATH)
        build = wf["jobs"]["build-and-push"]
        assert build["outputs"]["sshd_image_id"] == "${{ steps.push_executor.outputs.sshd_image_id }}"
        push = next(s for s in build["steps"] if s.get("id") == "push_executor")
        assert push["run"].index("ci-docker-push-pinned.sh") < push["run"].index("sshd_image_id=%s")
        deploy = wf["jobs"]["deploy"]
        assert deploy["outputs"]["sshd_ref"] == "${{ steps.deploy_release.outputs.sshd_ref }}"
        step = next(s for s in deploy["steps"] if s.get("id") == "deploy_release")
        assert step["env"]["EXPECTED_SSHD_IMAGE_ID"] == "${{ needs.build-and-push.outputs.sshd_image_id }}"
        run = step["run"]
        assert run.index('printf \'%s\\n\' "$EXPECTED_SSHD_IMAGE_ID"') < run.index("bash scripts/deploy-from-registry.sh")
        assert run.index("bash scripts/deploy-from-registry.sh") < run.index("deploy_sha") < run.index("sshd_image")
        assert 'test "$(python3 scripts/deploy_state.py read "$DEPLOY_STATE_DIR" deploy_sha)" = "$DEPLOY_SHA"' in run
        assert 'printf \'sshd_ref=%s\\n\' "$sshd_ref" >> "$GITHUB_OUTPUT"' in run
        host = next(s for s in wf["jobs"]["host-smoke"]["steps"]
                    if s.get("name") == "Verify effective key-only SSH auth on both live executors")
        assert host["env"]["EXPECTED_SSHD_REF"] == "${{ needs.deploy.outputs.sshd_ref }}"
        assert host["run"] == 'bash scripts/ci-sshd-live-auth-check.sh "$EXPECTED_SSHD_REF"'

    def test_sshd_dependency_artifacts_are_pinned_and_retryable(self):
        text = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        assert "ARG UV_VERSION=0.12.5" in text
        assert "ghcr.io/astral-sh/uv" not in text
        assert "COPY --from=uv" not in text
        assert "py3-pip" in text
        assert 'python3 -m pip install --no-cache-dir --break-system-packages "uv==${UV_VERSION}"' in text
        assert "ARG OPENCODE_VERSION=1.18.16" in text
        assert "astral.sh/uv" not in text
        assert "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/" in text
        assert "opencode-${opencode_target}.tar.gz" in text
        assert "opencode.ai/install" not in text
        assert "--retry 5" in text
        assert "--retry-all-errors" in text
        assert "grep -qwi avx2 /proc/cpuinfo" in text
        assert 'opencode_target="${opencode_target}-musl"' in text


class TestAgentExecutorDataRoot:
    """The named agent-data volume must inherit an executor-writable owner.

    Docker initializes a fresh named volume from the image path it covers.
    Pre-creating /var/lib/mcp-agent as mcpuser prevents the persistent task/
    workspace volume from becoming another root-owned write dead-end.
    """

    def test_sshd_image_precreates_agent_data_root_for_mcpuser(self):
        text = SSHD_DOCKERFILE.read_text(encoding="utf-8")
        assert "mkdir -p /var/lib/mcp-agent/state /var/lib/mcp-agent/workspaces" in text
        assert "chown -R mcpuser:mcpuser /var/lib/mcp-agent" in text


class TestStatefulServiceMemoryLimits:
    """Stateful services keep enough cgroup headroom without changing app budgets."""

    def test_stateful_container_limits_match_operator_targets(self):
        services = _load_compose()["services"]
        assert services["mcp-postgres"]["mem_limit"] == "768m"
        assert services["redis"]["mem_limit"] == "1g"
        assert services["mcp-postgres"]["deploy"]["resources"]["limits"]["memory"] == "768M"

    def test_runtime_control_plane_services_have_one_gib_limits(self):
        services = _load_compose()["services"]
        for service_name in ("mcp-server", "mcp-oauth", "web-ssh-gateway"):
            assert services[service_name]["deploy"]["resources"]["limits"]["memory"] == "1G"

    def test_redis_eviction_budget_remains_separate_from_container_ceiling(self):
        command = " ".join(_load_compose()["services"]["redis"]["command"])
        assert "--maxmemory 256mb" in command


class TestRedisTrustBoundary:
    """P1 Redis trust boundary: Redis must move off the shared external
    internal_net onto a project-private internal network, require a password,
    never put that password into argv or application logs, and only the
    gateway may share the private network with it.
    """

    def test_redis_not_on_shared_external_internal_net(self):
        assert "internal_net" not in _load_compose()["services"]["redis"]["networks"]

    def test_redis_net_is_internal_and_project_private(self):
        redis_net = _load_compose()["networks"]["redis_net"]
        assert redis_net.get("internal") is True
        assert not redis_net.get("external", False)

    def test_only_redis_and_gateway_attach_to_redis_net(self):
        compose = _load_compose()
        members = {
            name
            for name, svc in compose["services"].items()
            if "redis_net" in (svc.get("networks") or {})
        }
        assert members == {"redis", "web-ssh-gateway"}

    def test_gateway_keeps_shared_network_and_gains_private_redis_net(self):
        networks = _load_compose()["services"]["web-ssh-gateway"]["networks"]
        assert "internal_net" in networks
        assert "redis_net" in networks

    def test_redis_container_env_requires_password(self):
        env = _env_dict(_load_compose()["services"]["redis"]["environment"])
        assert env.get("REDIS_PASSWORD") == "${REDIS_PASSWORD:?REDIS_PASSWORD is required}"

    def test_redis_command_sources_requirepass_from_container_env(self):
        command = " ".join(_load_compose()["services"]["redis"]["command"])
        requirepass_value = command.split("--requirepass", 1)[1].split()[0].strip('"')
        assert requirepass_value == "$$REDIS_PASSWORD", (
            "redis must start with --requirepass from the (Compose-escaped) "
            "container env var, not a hardcoded literal"
        )

    def test_redis_command_has_no_literal_secret(self):
        command = " ".join(_load_compose()["services"]["redis"]["command"])
        requirepass_value = command.split("--requirepass", 1)[1].split()[0].strip('"')
        assert requirepass_value.startswith("$$")

    def test_redis_healthcheck_auths_via_redisauth_env_not_argv(self):
        joined = " ".join(_load_compose()["services"]["redis"]["healthcheck"]["test"])
        assert "REDISCLI_AUTH" in joined
        assert "$$REDIS_PASSWORD" in joined
        assert "redis-cli -a" not in joined
        assert "redis-cli --pass" not in joined

    def test_gateway_redis_url_requires_password(self):
        env = _env_dict(_load_compose()["services"]["web-ssh-gateway"]["environment"])
        url = env["REDIS_URL"]
        assert "REDIS_PASSWORD" in url
        assert ":?" in url, "gateway REDIS_URL must require REDIS_PASSWORD, not default it"
        assert url.startswith("redis://:${REDIS_PASSWORD")
        assert url.endswith("@redis:6379/0")

    def test_env_example_documents_urlsafe_token_hex_redis_password(self):
        text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        assert "REDIS_PASSWORD=" in text
        assert "token_hex" in text
        assert "URL-safe" in text or "url-safe" in text
        for line in text.splitlines():
            if line.startswith("REDIS_PASSWORD="):
                value = line.split("=", 1)[1].strip()
                assert value.startswith("change-me"), (
                    f"REDIS_PASSWORD in docker/.env.example looks like a real secret: {value!r}"
                )
                return
        raise AssertionError("REDIS_PASSWORD not found in docker/.env.example")

    def test_redis_queue_connect_log_does_not_expose_url(self):
        text = (ROOT / "app" / "redis_queue.py").read_text(encoding="utf-8")
        lines = text.splitlines()
        log_line = next(line for line in lines if "Connected to Redis" in line)
        assert "redis_url" not in log_line
        assert "redis://" not in log_line


class TestOpenCodeProductionAdmission:
    def test_sshd_has_bounded_headroom_for_fleet(self):
        services = _load_compose()["services"]
        resources = services["agent-sshd"]["deploy"]["resources"]
        assert resources["limits"]["memory"] == "16G"
        assert resources["reservations"]["memory"] == "128M"

    def test_oauth_enables_durable_fleet_admission(self):
        env = _load_compose()["services"]["mcp-oauth"]["environment"]
        values = _env_dict(env)
        assert values["MCP_AGENT_FLEET_ENABLED"] == "${MCP_AGENT_FLEET_ENABLED:-true}"
        assert values["MCP_OPENCODE_FLEET_ADMISSION_ENABLED"] == (
            "${MCP_OPENCODE_FLEET_ADMISSION_ENABLED:-false}"
        )
        assert values["MCP_AGENT_FLEET_GENERATION_RECOVERY"] == (
            "${MCP_AGENT_FLEET_GENERATION_RECOVERY:-true}"
        )
        assert values["MCP_AGENT_FLEET_CAPACITY"] == "${MCP_AGENT_FLEET_CAPACITY:-64}"
        assert values["MCP_AGENT_FLEET_POOL"] == "${MCP_AGENT_FLEET_POOL:-ssh-gateway/agent-sshd}"

    def test_oauth_generic_query_dsn_is_optional_and_separate(self):
        services = _load_compose()["services"]
        env = services["mcp-oauth"]["environment"]
        # Bare pass-through preserves unset vs explicitly empty; never
        # interpolate a database-owner fallback into the query credential.
        assert [item for item in env if item.partition("=")[0] == "MCP_POSTGRES_QUERY_DSN"] == [
            "MCP_POSTGRES_QUERY_DSN"
        ]
        assert _env_dict(env)["PGUSER"] == "postgres"
        assert not any(
            item.partition("=")[0] == "MCP_POSTGRES_QUERY_DSN"
            for item in services["mcp-server"]["environment"]
        )

    def test_mail_runtime_config_is_disabled_by_default_and_oauth_only(self):
        services = _load_compose()["services"]
        env = _env_dict(services["mcp-oauth"]["environment"])
        assert env["MCP_AGENT_MAIL_ENABLED"] == "${MCP_AGENT_MAIL_ENABLED:-false}"
        assert env["MCP_AGENT_MAIL_DSN"] == "${MCP_AGENT_MAIL_DSN:-}"
        for name, service in services.items():
            if name != "mcp-oauth":
                other = _env_dict(service.get("environment", []))
                assert "MCP_AGENT_MAIL_ENABLED" not in other
                assert "MCP_AGENT_MAIL_DSN" not in other

    def test_generation_recovery_requires_healthy_gateway_and_dedicated_executor_startup(self):
        oauth = _load_compose()["services"]["mcp-oauth"]
        dependencies = oauth["depends_on"]
        assert dependencies["web-ssh-gateway"]["condition"] == "service_healthy"
        assert dependencies["agent-sshd"]["condition"] == "service_healthy"

    def test_proxy_is_fail_closed_for_builder_and_executor(self):
        services = _load_compose()["services"]
        for service in ("agent-sshd", "mcp-oauth"):
            env = services[service]["environment"]
            assert "OPENCODE_PROXY_REQUIRED=${OPENCODE_PROXY_REQUIRED:-true}" in env

    def test_oauth_gives_productive_agents_two_hours(self):
        env = _load_compose()["services"]["mcp-oauth"]["environment"]
        assert "OPENCODE_RUN_TIMEOUT_SECONDS=${OPENCODE_RUN_TIMEOUT_SECONDS:-7200}" in env

    def test_oauth_gates_launch_on_weekly_managed_opencode_upgrade(self):
        env = _load_compose()["services"]["mcp-oauth"]["environment"]
        assert "OPENCODE_UPGRADE_GATE_ENABLED=${OPENCODE_UPGRADE_GATE_ENABLED:-true}" in env
        assert (
            "OPENCODE_UPGRADE_INTERVAL_SECONDS="
            "${OPENCODE_UPGRADE_INTERVAL_SECONDS:-86400}"
        ) in env
        assert "OPENCODE_MINIMUM_VERSION=${OPENCODE_MINIMUM_VERSION:-1.18.34}" in env
        assert (
            "OPENCODE_MANAGED_BIN="
            "${OPENCODE_MANAGED_BIN:-/var/lib/mcp-agent/opencode/bin/opencode}"
        ) in env
        assert (
            "OPENCODE_UPGRADE_STATE_PATH="
            "${OPENCODE_UPGRADE_STATE_PATH:-/var/lib/mcp-agent/state/opencode-upgrade.json}"
        ) in env

    def test_oauth_rotates_stalled_startups_faster_across_more_proxies(self):
        env = _load_compose()["services"]["mcp-oauth"]["environment"]
        assert (
            "OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS="
            "${OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS:-45}"
        ) in env
        assert (
            "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS="
            "${OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS:-6}"
        ) in env

    def test_dynamic_startup_reservation_is_configured(self):
        env = _load_compose()["services"]["mcp-oauth"]["environment"]
        assert "OPENCODE_STARTUP_RESERVE_BYTES=${OPENCODE_STARTUP_RESERVE_BYTES:-805306368}" in env
        assert "OPENCODE_STARTUP_RESERVE_SECONDS=${OPENCODE_STARTUP_RESERVE_SECONDS:-60}" in env


class TestDeploySourceIsolation:
    def test_deploy_uses_exact_workflow_checkout(self):
        workflow = _load_workflow(CI_WORKFLOW_PATH)
        steps = workflow["jobs"]["deploy"]["steps"]
        assert any(step.get("uses") == "actions/checkout@v7" for step in steps)

    def test_deploy_does_not_mount_mutable_host_checkout(self):
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        assert "/media/1TB/Python/web_ssh/web-ssh-gateway:/deploy/web-ssh-gateway" not in text
        assert "/docker/.env:/deploy/web-ssh-gateway.env:ro" in text
        assert "ssh-gateway-deploy-state:/deploy/web-ssh-gateway-state" in text
        assert "/.state:/deploy/web-ssh-gateway-state" not in text

    def test_runtime_inputs_are_linked_into_ephemeral_checkout(self):
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        assert "ln -s /deploy/web-ssh-gateway.env docker/.env" in text
        assert "DEPLOY_STATE_DIR: /deploy/web-ssh-gateway-state" in text
        assert "ln -s /deploy/web-ssh-gateway-state .state" not in text
        assert "bash scripts/deploy-from-registry.sh" in text

class TestAgentExecutorIsPartOfTheDeployPipeline:
    def test_deploy_services_recreates_agent_sshd_with_pinned_executor_image(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        deploy_fn = text.split("deploy_services() {", 1)[1].split("\n}\n", 1)[0]
        line = next(line for line in deploy_fn.splitlines() if "up -d --no-deps --no-build agent-sshd" in line)
        assert 'SSH_GATEWAY_SSHD_IMAGE="$sshd_image"' in line

    def test_smoke_requires_agent_sshd_health(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'wait_docker_health "ssh-gateway-agent-sshd" ssh-gateway-agent-sshd 120' in text

    def test_deploy_smoke_bootstraps_agent_known_host_before_authenticated_checks(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        bootstrap = "scripts/ensure-agent-known-host.py"
        assert bootstrap in text
        assert 'AGENT_SSH_HOST="${MCP_AGENT_EXECUTOR_SSH_HOST:-agent-sshd}"' in text
        assert 'AGENT_SSH_PORT="${MCP_AGENT_EXECUTOR_SSH_PORT:-2222}"' in text
        assert text.index('wait_docker_health "web-ssh-gateway"') < text.index(bootstrap)
        assert text.index(bootstrap) < text.index('web-ssh-gateway (authenticated)')

    def test_gateway_image_packages_agent_known_host_bootstrap_used_by_deploy_smoke(self):
        dockerfile = GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
        bootstrap = "scripts/ensure-agent-known-host.py"
        assert bootstrap in dockerfile, (
            "deploy smoke executes ensure-agent-known-host.py inside web-ssh-gateway, "
            "so the shipped gateway image must package that script"
        )

    def test_executor_memory_gate_applies_to_all_sshd_containers(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn = text.split("wait_docker_health() {", 1)[1].split("\n}\n", 1)[0]
        assert '"ssh-gateway-sshd"' in fn
        assert '"ssh-gateway-agent-sshd"' in fn
        assert "17179869184" in fn


class TestMcpServerDockerfileInstallsComposePlugin:
    """Regression: docker_compose_* requires an explicit Compose v2 plugin."""

    def test_dockerfile_installs_compose_plugin(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "FROM docker/compose-bin:v2.36.2 AS compose-bin" in text
        assert (
            "COPY --from=compose-bin /docker-compose "
            "/usr/local/lib/docker/cli-plugins/docker-compose"
        ) in text, "Compose must be copied into the Docker CLI plugins directory"

    def test_dockerfile_avoids_unverified_compose_release_download(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "https://github.com/docker/compose/releases" not in text
        assert "/tmp/docker-compose" not in text
        assert "COPY --from=compose-bin" in text

    def test_dockerfile_pins_compose_version(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        stage_lines = [
            line
            for line in text.splitlines()
            if line.startswith("FROM docker/compose-bin:")
        ]
        assert stage_lines == ["FROM docker/compose-bin:v2.36.2 AS compose-bin"]
        assert "latest" not in stage_lines[0].lower()

    def test_dockerfile_smoke_tests_compose_at_build_time(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "docker compose version" in text, (
            "Dockerfile must run 'docker compose version' at build time"
        )

    def test_compose_install_comes_from_pinned_oci_stage(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "FROM docker/compose-bin:v2.36.2 AS compose-bin" in text
        assert (
            "COPY --from=compose-bin /docker-compose "
            "/usr/local/lib/docker/cli-plugins/docker-compose"
        ) in text


class TestImagePermissionsAreScoped:
    """The image must not walk the whole virtualenv to change file modes."""

    @pytest.mark.parametrize("dockerfile", [GATEWAY_DOCKERFILE, MCP_SERVER_DOCKERFILE])
    def test_no_recursive_app_or_virtualenv_permission_mutation(self, dockerfile):
        text = dockerfile.read_text(encoding="utf-8")
        assert "COPY --chown=appuser:appuser app/ ./app/" in text
        # These expensive recursive operations used to traverse thousands of
        # already-readable wheel files on every image rebuild. They also
        # unnecessarily made every source file executable.
        assert not re.search(r"\b(?:chown|chmod)\s+-R\b[^\n]*\s/app(?:/|\s|$)", text)
        assert "USER appuser" in text

    @pytest.mark.parametrize(
        ("dockerfile", "writable_paths"),
        [
            (GATEWAY_DOCKERFILE, ("/app/ssh_keys", "/app/logs", "/app/data")),
            (
                MCP_SERVER_DOCKERFILE,
                (
                    "/app/data",
                    "/var/lib/mcp-agent",
                    "/var/lib/mcp-agent/sources",
                    "/var/lib/mcp-supervisor",
                    "/var/lib/mcp-candidates",
                    "/var/lib/mcp-audit",
                ),
            ),
        ],
    )
    def test_only_explicit_runtime_dirs_chowned_before_dropping_root(
        self, dockerfile, writable_paths
    ):
        text = dockerfile.read_text(encoding="utf-8")
        chown = next(
            line.strip()
            for line in text.splitlines()
            if line.strip().startswith("chown appuser:appuser ")
        )
        for path in writable_paths:
            assert path in chown.split(), (dockerfile.name, path)
        assert text.index("chown appuser:appuser ") < text.index("USER appuser")
        assert "chown appuser:appuser /tmp" not in text
        # A build must prove actual non-root file creation and wheel import,
        # rather than trusting source-mode assumptions alone.
        after_user = text.split("USER appuser", 1)[1]
        assert 'RUN python -c "import fastapi, tempfile;' in after_user
        for path in writable_paths:
            assert repr(path) in after_user


class TestMcpServerBuildMetadataCacheBoundary:
    """Per-run provenance must not invalidate expensive Docker build layers."""

    def test_build_metadata_is_applied_after_expensive_build_layers(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        build_sha = text.index("ENV BUILD_SHA=${BUILD_SHA}")
        build_time = text.index("ENV BUILD_TIME=${BUILD_TIME}")
        assert build_time > build_sha
        for marker in (
            "apt-get update",
            "COPY --from=docker-cli /usr/local/bin/docker /usr/bin/docker",
            "COPY --from=compose-bin /docker-compose",
            "COPY --from=node-runtime /usr/local/bin/node",
            "uv sync --frozen",
            "COPY --chown=appuser:appuser scripts/ ./scripts/",
            "chown appuser:appuser /app/data /var/lib/mcp-agent",
        ):
            assert build_sha > text.index(marker), marker

    @pytest.mark.parametrize("dockerfile", [GATEWAY_DOCKERFILE, MCP_SERVER_DOCKERFILE])
    def test_volatile_args_and_env_follow_every_filesystem_layer(self, dockerfile):
        text = dockerfile.read_text(encoding="utf-8")
        lines = text.splitlines()
        layers = [
            i for i, line in enumerate(lines)
            if line.startswith(("RUN ", "COPY ", "ADD "))
        ]
        for name in ("BUILD_SHA", "BUILD_TIME"):
            args = [i for i, line in enumerate(lines) if line.startswith(f"ARG {name}")]
            envs = [
                i for i, line in enumerate(lines)
                if line.startswith("ENV ") and (name + "=${" + name + "}") in line
            ]
            assert len(args) == len(envs) == 1, (dockerfile.name, name)
            assert max(layers) < args[0] < envs[0], (dockerfile.name, name)

    def test_build_metadata_remains_in_final_image(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert "ENV BUILD_SHA=${BUILD_SHA}" in text
        assert "ENV BUILD_TIME=${BUILD_TIME}" in text

    def test_toolchains_use_pinned_oci_stages_without_ad_hoc_downloads(self):
        text = MCP_SERVER_DOCKERFILE.read_text(encoding="utf-8")
        assert (
            "FROM docker:27.5.1-cli@sha256:"
            "851f91d241214e7c6db86513b270d58776379aacc5eb9c4a87e5b47115e3065c "
            "AS docker-cli"
        ) in text
        assert "FROM docker/compose-bin:v2.36.2 AS compose-bin" in text
        assert (
            "FROM node:20.19.2-slim@sha256:"
            "7cd3fbc830c75c92256fe1122002add9a1c025831af8770cd0bf8e45688ef661 "
            "AS node-runtime"
        ) in text
        assert "https://download.docker.com" not in text
        assert "https://github.com/docker/compose/releases" not in text
        assert "https://nodejs.org/dist" not in text
        assert "--retry-all-errors" not in text


class TestCanonicalGiteaEnvironmentNames:
    """Gitea MCP tools and managed Git code read GITEA_* directly.

    Production compose should expose the same canonical names instead of
    translating from legacy MCP_OAUTH_GITEA_* aliases; otherwise a live env can
    contain a usable token under one name while the deployed tools look under
    another and report GITEA_TOKEN missing.
    """

    CANONICAL_WIRES = {
        "GITEA_TOKEN": "${GITEA_TOKEN:-}",
        "GITEA_API_BASE": "${GITEA_API_BASE:-}",
        "GITEA_FORWARDED_HOST": "${GITEA_FORWARDED_HOST:-}",
        "GITEA_FORWARDED_PROTO": "${GITEA_FORWARDED_PROTO:-}",
    }

    def test_mcp_oauth_service_uses_canonical_gitea_env_names(self):
        env = _env_dict(_load_compose()["services"]["mcp-oauth"]["environment"])

        for key, expected in self.CANONICAL_WIRES.items():
            assert env.get(key) == expected

        assert not any("MCP_OAUTH_GITEA_" in value for value in env.values())

    def test_mcp_oauth_exposes_trusted_remote_host_allowlist(self):
        env = _env_dict(_load_compose()["services"]["mcp-oauth"]["environment"])

        assert env.get("GITEA_TRUSTED_REMOTE_HOSTS") == "${GITEA_TRUSTED_REMOTE_HOSTS:-}"

    def test_docker_env_example_documents_canonical_gitea_env_names(self):
        text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")

        for key in self.CANONICAL_WIRES:
            assert f"{key}=" in text

        assert "MCP_OAUTH_GITEA_" not in text


class TestMasterCapacitySettingsWiredToGateway:
    """Regression: production compose must ship a *non-zero* default master
    capacity lane so reconnects get headroom even before an operator sets the
    env explicitly. Earlier the compose wired defaults of 0, so the master
    capacity lane came up disabled (live /api/ssh/connect still 429) whenever
    MASTER_* were absent from the environment. Now the compose defaults are
    128 (sessions/IP), 600 (connect/min), 900 (execute/min) -- still granted
    to the gateway only, never leaked onto unrelated services.
    """

    MASTER_WIRES = {
        "MASTER_MAX_SESSIONS_PER_IP": "${MASTER_MAX_SESSIONS_PER_IP:-128}",
        "MASTER_CONNECT_RATE_LIMIT_REQUESTS": "${MASTER_CONNECT_RATE_LIMIT_REQUESTS:-600}",
        "MASTER_EXECUTE_RATE_LIMIT_REQUESTS": "${MASTER_EXECUTE_RATE_LIMIT_REQUESTS:-900}",
    }

    def test_gateway_wires_all_three_with_headroom_defaults(self):
        env = _env_dict(_load_compose()["services"]["web-ssh-gateway"]["environment"])
        for key, expected in self.MASTER_WIRES.items():
            assert env.get(key) == expected, (
                f"{key} must be wired on web-ssh-gateway as {expected!r}, "
                f"got {env.get(key)!r}"
            )

    def test_master_settings_not_granted_to_unrelated_services(self):
        services = _load_compose()["services"]
        exempt = {"web-ssh-gateway"}
        for name, service in services.items():
            if name in exempt:
                continue
            env = _env_dict(service.get("environment") or [])
            for key in self.MASTER_WIRES:
                assert key not in env, (
                    f"master capacity setting {key} must not be granted to "
                    f"unrelated service {name}"
                )


class TestMcpPostgresInitBindIssue1297:
    """Issue #1297: mcp-postgres exited 127 when the Compose project
    directory resolved to a stale worktree where docker/mcp-postgres/init.sql
    was a directory auto-created by Docker. The bind must be long syntax
    with create_host_path: false so Docker cannot create a directory in
    place of the file, and the deploy scripts must pin the project
    directory to this checkout and fail closed before any up.
    """

    def test_init_sql_bind_is_long_syntax_without_host_path_creation(self):
        postgres = _load_compose()["services"]["mcp-postgres"]
        mounts = [
            mount for mount in postgres["volumes"] if isinstance(mount, dict)
        ]
        assert len(mounts) == 1, mounts
        mount = mounts[0]
        assert mount["type"] == "bind"
        assert mount["source"] == "./mcp-postgres/init.sql"
        assert mount["target"] == "/docker-entrypoint-initdb.d/init.sql"
        assert mount["read_only"] is True
        assert mount["bind"]["create_host_path"] is False
        # The short-syntax form must be gone (it auto-creates host paths).
        assert "./mcp-postgres/init.sql:/docker-entrypoint-initdb.d/init.sql:ro" not in postgres["volumes"]

    def test_init_sql_file_exists_in_checkout(self):
        assert (ROOT / "docker" / "mcp-postgres" / "init.sql").is_file()

    def test_registry_deploy_pins_project_directory_and_ignores_external_env(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert "unset COMPOSE_PROJECT_DIRECTORY" in text
        assert (
            'BASE_COMPOSE="docker compose --project-directory $ROOT/docker '
            '-p web-ssh-gateway -f docker/docker-compose.yml"' in text
        )

    def test_local_deploy_pins_project_directory_and_ignores_external_env(self):
        text = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        assert "unset COMPOSE_PROJECT_DIRECTORY" in text
        assert (
            'docker compose --project-directory "$ROOT/docker" '
            "-p web-ssh-gateway -f docker/docker-compose.yml" in text
        )

    def test_registry_deploy_preflight_fails_closed_before_first_pull(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        preflight = text.index('check_bind_file "$ROOT/docker/mcp-postgres/init.sql"')
        assert 'check_bind_file() {' in text
        assert 'if ! test -f "$path"; then' in text
        assert 'resolved="$(realpath "$path")"' in text
        assert '"$ROOT"/docker/*|"$ROOT"/projects.yaml' in text
        first_pull = text.index('docker pull "$GATEWAY_REPO:$DEPLOY_TAG"')
        assert preflight < first_pull, "preflight must run before any docker pull/up"
        # Preflight runs before the verifier-overlay activation branch, so
        # activation cannot bypass the bind checks (issue #1297 audit).
        assert preflight < text.rindex("if $ACTIVATE_VERIFIER_OVERLAY; then")
        # $ROOT is physicalized so symlinked ancestors cannot false-positive.
        assert 'ROOT="$(realpath "$ROOT")"' in text

    def test_registry_deploy_preflight_covers_projects_yaml_default(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'check_bind_file "$ROOT/projects.yaml"' in text
        assert '[ -z "${PROJECTS_YAML_PATH:-}" ]' in text

    def test_local_deploy_preflight_fails_closed_before_up(self):
        text = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        preflight = text.index('check_bind_file "$ROOT/docker/mcp-postgres/init.sql"')
        assert 'check_bind_file() {' in text
        assert 'if ! test -f "$path"; then' in text
        assert 'resolved="$(realpath "$path")"' in text
        assert '"$ROOT"/docker/*|"$ROOT"/projects.yaml' in text
        assert 'check_bind_file "$ROOT/projects.yaml"' in text
        assert preflight < text.index("docker compose --project-directory")
        # Physical ROOT so symlinked ancestors cannot false-positive.
        assert 'ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"' in text

    def test_local_deploy_rejects_extra_args_overriding_pinned_flags(self):
        text = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        assert 'for arg in "$@"' in text
        assert "must not override the pinned compose project" in text
        assert "must not override the pinned project directory" in text
        assert "must not override the pinned compose file" in text
        # Pinned flags are placed after the guard, so trailing "$@" cannot
        # override them by last-occurrence-wins.
        assert text.index("for arg in") < text.index(
            'docker compose --project-directory "$ROOT/docker"'
        )

    def test_registry_deploy_rejects_external_compose_override(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        assert 'if [ -n "${COMPOSE:-}" ]; then' in text
        assert "custom COMPOSE override is not allowed" in text
        # The rejection must precede the first assignment that could consume
        # an external COMPOSE (site-media false branch / overlay appends).
        rejection = text.index("custom COMPOSE override is not allowed")
        assert rejection < text.index('COMPOSE="$BASE_COMPOSE"')

    def test_smoke_waits_for_mcp_postgres_before_gateway(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        smoke = text.split("smoke() {", 1)[1].split("\n}\n", 1)[0]
        assert 'wait_docker_health "mcp-postgres" mcp-postgres 120' in smoke
        assert smoke.index('wait_docker_health "mcp-postgres"') < smoke.index(
            'wait_docker_health "web-ssh-gateway"'
        )

    def test_smoke_waits_for_redis_before_gateway(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        smoke = text.split("smoke() {", 1)[1].split("\n}\n", 1)[0]
        assert 'wait_docker_health "ssh-gateway-redis" ssh-gateway-redis 120' in smoke
        assert smoke.index('wait_docker_health "ssh-gateway-redis"') < smoke.index(
            'wait_docker_health "web-ssh-gateway"'
        )

    def test_smoke_asserts_gateway_health_readiness_fields(self):
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        smoke = text.split("smoke() {", 1)[1].split("\n}\n", 1)[0]
        for field in (
            "d.get('redis') is True",
            "d.get('postgres') is True",
            "d.get('persistent_sessions') is True",
            "d.get('ready') is True",
            "d.get('command_plane', {}).get('state') == 'ready'",
        ):
            assert field in smoke, f"smoke must assert {field}"

    def test_gateway_depends_on_healthy_redis_and_postgres(self):
        gateway = _load_compose()["services"]["web-ssh-gateway"]
        depends_on = gateway["depends_on"]
        assert depends_on["redis"]["condition"] == "service_healthy"
        assert depends_on["mcp-postgres"]["condition"] == "service_healthy"
        assert _load_compose()["services"]["redis"]["healthcheck"]["test"][
            1
        ].endswith("redis-cli ping | grep PONG")

    def test_host_smoke_covers_postgres_readiness(self):
        path = ROOT / "tests" / "test_postgres_readiness_host_smoke.py"
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "pytest.mark.host_smoke" in text
        assert "mcp-postgres" in text
        assert "postgres" in text and "persistent_sessions" in text
        assert "command_plane" in text and '"ready"' in text
        # Skip is reserved for a missing docker CLI only; with docker
        # present, a missing/unreachable container or /health must fail.
        assert 'pytest.skip("docker CLI not available on this runner")' in text
        assert text.count("pytest.skip") == 1
        assert "pytest.fail" in text

    def test_ci_requires_exactly_three_postgres_readiness_passes(self):
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        step = text.split(
            "PostgreSQL/Redis readiness host-smoke (must be exactly 3 PASS, never SKIP)"
        )[1].split("Fail-closed post-OAuth")[0]
        assert "tests/test_postgres_readiness_host_smoke.py" in step
        assert 'grep -Eq "3 passed"' in step
        assert 'grep -Eq "skipped|SKIPPED"' in step

    def test_host_smoke_covers_redis_readiness(self):
        path = ROOT / "tests" / "test_postgres_readiness_host_smoke.py"
        text = path.read_text(encoding="utf-8")
        assert "ssh-gateway-redis" in text
        assert "REDIS_SMOKE_CONTAINER" in text
        assert "health.get(\"redis\") is True" in text
