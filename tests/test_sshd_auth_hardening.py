"""P1-11 SSH executor must be key-only in isolated CI and deployed containers."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "docker/sshd/Dockerfile"
COMPOSE = ROOT / "docker/docker-compose.yml"
WORKFLOW = ROOT / ".github/workflows/ci.yml"
SMOKE = ROOT / "scripts/ci-sshd-auth-smoke.sh"


def test_executor_image_has_pinned_openjdk17_for_android_gradle_checks() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "ARG OPENJDK17_APK_VERSION=17.0.19_p10-r0" in dockerfile
    assert '"openjdk17-jdk=${OPENJDK17_APK_VERSION}"' in dockerfile
    assert """java -version 2>&1 | grep -Eq 'version "17([.]|")'""" in dockerfile
    assert "javac -version 2>&1 | grep -Eq 'javac 17([.]|$)'" in dockerfile
    assert "JAVA_HOME=/usr/lib/jvm/java-17-openjdk" in dockerfile
    assert "ANDROID_HOME=/opt/android-sdk" in dockerfile
    assert "ANDROID_SDK_ROOT=/opt/android-sdk" in dockerfile
    assert "SetEnv JAVA_HOME=" in dockerfile


def test_standalone_verifier_ruff_matches_gateway_lock_and_wheel_hashes() -> None:
    import re
    import tomllib

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    package = next(item for item in lock["package"] if item["name"] == "ruff")
    requirements = (ROOT / "docker/sshd/verifier-requirements.txt").read_text(
        encoding="utf-8",
    )
    assert f'ruff=={package["version"]} ' in requirements
    expected = {
        wheel["hash"]
        for wheel in package["wheels"]
        if wheel["url"].endswith((
            "-musllinux_1_2_x86_64.whl",
            "-musllinux_1_2_aarch64.whl",
        ))
    }
    assert len(expected) == 2
    assert set(re.findall(r"--hash=(sha256:[0-9a-f]{64})", requirements)) == expected
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY verifier-requirements.txt /tmp/verifier-requirements.txt" in dockerfile
    assert "--require-hashes --no-deps --only-binary=:all:" in dockerfile
    assert "-r /tmp/verifier-requirements.txt" in dockerfile
    assert "ruff --version" in dockerfile
    assert "install -m 0444 /tmp/verifier-requirements.txt" in dockerfile
    assert "sha256sum /usr/bin/ruff" in dockerfile
    assert "COPY --chmod=0444 locked-ruff-admission.py" in dockerfile
    assert "install -d -m 0755 /usr/local/share/mcp-verifier" in dockerfile
    assert "su -s /bin/sh mcpuser -c" in dockerfile
    assert "locked-ruff-admission.py --verify-image" in dockerfile
    script = SMOKE.read_text(encoding="utf-8")
    assert "ssh_executor ruff --version" in script
    assert "ssh_executor ruff check --isolated --no-cache" in script
    assert "--user mcpuser --read-only --cap-drop ALL" in script
    assert "--security-opt no-new-privileges:true" in script
    assert "ruff check --isolated --no-cache --stdin-filename smoke.py -" in script


def test_executor_image_has_no_password_auth_or_fixed_password() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert 'echo "PasswordAuthentication no"' in dockerfile
    assert 'echo "KbdInteractiveAuthentication no"' in dockerfile
    assert 'echo "PermitEmptyPasswords no"' in dockerfile
    assert 'echo "AuthenticationMethods publickey"' in dockerfile
    assert 'echo "PubkeyAuthentication yes"' in dockerfile
    assert "chpasswd" not in dockerfile
    assert "mcpuser:NP:" in dockerfile
    assert "PasswordAuthentication yes" not in dockerfile


def test_both_executor_services_use_same_pinned_image() -> None:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = compose["services"]
    expected = "$" + "{SSH_GATEWAY_SSHD_IMAGE:-web-ssh-gateway-sshd:latest}"
    for service in ("sshd", "agent-sshd"):
        assert services[service]["image"] == expected
        assert services[service]["healthcheck"]["test"] == ["CMD", "sshd", "-t"]


def test_isolated_smoke_checks_effective_config_and_real_authentication() -> None:
    script = SMOKE.read_text(encoding="utf-8")
    assert "--network none" in script
    assert "--rm" in script
    assert "sha256:" in script
    assert '"$#" -ne 2' in script
    assert '--mount "type=bind,src=${sdk_host_path},dst=/opt/android-sdk,readonly"' in script
    assert "sshd -T -C user=mcpuser,host=localhost,addr=127.0.0.1" in script
    assert "expect_remote_env ANDROID_HOME /opt/android-sdk" in script
    assert "expect_remote_env ANDROID_SDK_ROOT /opt/android-sdk" in script
    assert "ssh_executor adb version" in script
    assert "grep -Eq" in script and "/etc/shadow" in script
    assert 'chmod 600 /tmp/smoke_key' in script
    assert "PreferredAuthentications=publickey" in script
    assert "PreferredAuthentications=password" in script
    assert "pubkeyauthentication yes" in script
    assert "passwordauthentication no" in script
    assert "kbdinteractiveauthentication no" in script
    assert "Authentications that can continue: publickey" in script
    assert "--publish" not in script and " -p 127.0.0.1:" not in script


@pytest.mark.parametrize(
    ("daemon_exit", "verifier_exit", "expected_exit"),
    [(0, 0, 0), (17, 0, 17), (0, 19, 19)],
)
def test_sshd_smoke_checks_sdk_in_docker_host_namespace(
    tmp_path: Path, daemon_exit: int, verifier_exit: int, expected_exit: int,
) -> None:
    """A sibling CI runner cannot stat the Docker daemon's SDK source."""
    sdk_path = tmp_path / "daemon-only-sdk"
    assert not sdk_path.exists()
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" CALL "$@" >> "$DOCKER_ARGS"\n'
        'for arg in "$@"; do\n'
        '  if [ "$arg" = --user ]; then cat >/dev/null; exit "$VERIFIER_EXIT"; fi\n'
        'done\n'
        'exit "$DOCKER_EXIT"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
    env["DOCKER_ARGS"] = str(tmp_path / "docker.args")
    env["DOCKER_EXIT"] = str(daemon_exit)
    env["VERIFIER_EXIT"] = str(verifier_exit)
    image = "sha256:" + "a" * 64
    result = subprocess.run(
        ["bash", str(SMOKE), image, str(sdk_path)],
        env=env, capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    script = (tmp_path / "docker.args").read_text(encoding="utf-8")
    calls = script.split("CALL\n")[1:]
    assert len(calls) == (1 if daemon_exit else 2)
    args = calls[0].splitlines()
    assert args[:4] == ["run", "--rm", "--network", "none"]
    assert args[args.index("--mount") + 1] == f"type=bind,src={sdk_path},dst=/opt/android-sdk,readonly"
    assert args[args.index("--memory") + 1] == "1g"
    assert image in args
    assert "/proc/mounts" in calls[0]
    assert "ssh_executor test -r /opt/android-sdk/platforms/android-36/android.jar" in calls[0]
    if not daemon_exit:
        verifier = calls[1].splitlines()
        assert verifier[:4] == ["run", "--rm", "--network", "none"]
        assert verifier[verifier.index("--user") + 1] == "mcpuser"
        assert "--read-only" in verifier
        assert verifier[verifier.index("--cap-drop") + 1] == "ALL"
        assert verifier[verifier.index("--security-opt") + 1] == "no-new-privileges:true"
        assert "--mount" not in verifier
        assert "-i" in verifier and "--tmpfs" in verifier
        assert verifier[verifier.index("--tmpfs") + 1] == "/tmp:rw,nosuid,nodev,size=32m,mode=1777"
        assert "locked-ruff-admission.py --verify-image" in calls[1]
        assert "type=%F uid=%u mode=%a links=%h" in calls[1]
        assert "test ! -e .venv" in calls[1]
        assert image in verifier
        assert "ruff --version" in calls[1]
        assert "test \"$rc\" = 1" in calls[1]
        assert "grep -q F821" in calls[1]


@pytest.mark.parametrize("sdk_path", ["relative", "/opt/sdk,readonly=false", "/opt/sdk/../other", "/"])
def test_sshd_smoke_rejects_invalid_sdk_mount_source_before_docker(
    tmp_path: Path, sdk_path: str,
) -> None:
    fake_docker = tmp_path / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_docker.chmod(0o700)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
    result = subprocess.run(
        ["bash", str(SMOKE), "sha256:" + "a" * 64, sdk_path],
        env=env, capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 2, result.stdout + result.stderr


def test_premerge_ci_checks_exact_built_image_before_push() -> None:
    ci = WORKFLOW.read_text(encoding="utf-8")
    smoke = 'bash scripts/ci-sshd-auth-smoke.sh "$CI_SMOKE_SSHD_IMAGE_ID" "$ANDROID_SDK_HOST_PATH"'
    assert smoke in ci
    assert ci.index(smoke) < ci.index("- name: Push web-ssh-gateway image")
    # Live validation is a separate script; the workflow only orchestrates it.
    assert 'bash scripts/ci-sshd-live-auth-check.sh "$EXPECTED_SSHD_REF"' in ci
    assert "EXPECTED_SSHD_REF: ${{ needs.deploy.outputs.sshd_ref }}" in ci
    verify = "- name: Verify effective key-only SSH auth on both live executors"
    assert ci.index(verify) < ci.index("- name: Make host-smoke (full suite)")


def test_postdeploy_verifier_has_single_scoped_responsibility() -> None:
    script = (ROOT / "scripts/ci-sshd-live-auth-check.sh").read_text(encoding="utf-8")
    assert "verify_live_executor ssh-gateway-sshd" in script
    assert "verify_live_executor ssh-gateway-agent-sshd" in script
    assert "printenv BUILD_SHA" not in script
    assert '.Id}} {{.Image}} {{.Config.Image}}' in script
    assert 'docker exec "$container_id" sshd' in script
    assert "sshd -T -C user=mcpuser,host=localhost,addr=127.0.0.1" in script
    assert "authenticationmethods publickey" in script
    # No grep -q pipeline under pipefail: it may falsely reject a good setting.
    assert 'grep -Fqx "$setting" <<< "$effective"' in script
    assert '| grep -Fqx "$setting"' not in script
    assert 'grep -Eq "^mcpuser:NP:" /etc/shadow' in script
    assert "docker run" not in script


@pytest.mark.parametrize(
    ("drift", "expected_exit", "expected_error"),
    [
        ("none", 0, ""),
        ("missing-method", 1, "authenticationmethods publickey"),
        ("password-enabled", 1, "passwordauthentication no"),
        ("missing-sentinel", 1, "missing the non-crypt mcpuser password sentinel"),
        ("wrong-id", 1, "runs unexpected executor image"),
        ("wrong-ref", 1, "runs unexpected executor image"),
        ("missing-digest", 1, "not bound to a local immutable image"),
        ("generation", 1, "generation changed during acceptance"),
        ("malformed-ref", 2, "invalid deployed executor digest"),
    ],
)
def test_postdeploy_sshd_gate_rejects_effective_runtime_drift(
    tmp_path: Path, drift: str, expected_exit: int, expected_error: str
) -> None:
    """Run the real live-auth gate using only a fake local Docker executable.

    This is a negative/positive predicate regression; no host Docker daemon,
    live container, credentials, SSH keys, or network endpoint is touched.
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'case "$1" in\n'
        '  image)\n'
        '    test "$2" = inspect && test "$5" = "$SSH_SMOKE_REF"\n'
        '    case "$4" in\n'
        '      *RepoDigests*)\n'
        '        if [ "$SSH_SMOKE_DRIFT" != missing-digest ]; then printf "%s\\n" "$SSH_SMOKE_REF"; fi;;\n'
        '      *Id*) printf "%s\\n" "$SSH_SMOKE_ID";;\n'
        '      *) exit 99;;\n'
        '    esac\n'
        '    exit 0;;\n'
        '  inspect)\n'
        '    name="$4"; image="$SSH_SMOKE_ID"; ref="$SSH_SMOKE_REF"\n'
        '    if [ "$name" = ssh-gateway-agent-sshd ]; then\n'
        '      id="$SSH_SMOKE_AGENT"\n'
        '      case "$SSH_SMOKE_DRIFT" in\n'
        '        wrong-id) image="$SSH_SMOKE_WRONG_ID";;\n'
        '        wrong-ref) ref=other:latest;;\n'
        '        generation) if [ -e "$SSH_SMOKE_MARKER" ]; then id="$SSH_SMOKE_GENERAL"; fi;;\n'
        '      esac\n'
        '    else id="$SSH_SMOKE_GENERAL"; fi\n'
        '    printf "%s %s %s\\n" "$id" "$image" "$ref"\n'
        '    exit 0;;\n'
        '  exec) ;;\n'
        '  *) exit 99;;\n'
        'esac\n'
        'case "$3" in\n'
        '  sshd)\n'
        '    test "$4" = -T\n'
        '    if [ "$2" = "$SSH_SMOKE_AGENT" ] && [ "$SSH_SMOKE_DRIFT" = generation ]; then touch "$SSH_SMOKE_MARKER"; fi\n'
        '    printf "%s\\n" "kbdinteractiveauthentication no" "permitemptypasswords no" "pubkeyauthentication yes"\n'
        '    if [ "$SSH_SMOKE_DRIFT" = password-enabled ] && [ "$2" = "$SSH_SMOKE_AGENT" ]; then\n'
        '      printf "%s\\n" "passwordauthentication yes"\n'
        '    else\n'
        '      printf "%s\\n" "passwordauthentication no"\n'
        '    fi\n'
        '    if [ "$SSH_SMOKE_DRIFT" != missing-method ] || [ "$2" != "$SSH_SMOKE_AGENT" ]; then\n'
        '      printf "%s\\n" "authenticationmethods publickey"\n'
        '    fi\n'
        '    ;;\n'
        '  /bin/sh)\n'
        '    test "$4" = -c\n'
        '    test "$5" = \'grep -Eq "^mcpuser:NP:" /etc/shadow\'\n'
        '    if [ "$SSH_SMOKE_DRIFT" = missing-sentinel ] && [ "$2" = "$SSH_SMOKE_AGENT" ]; then\n'
        '      exit 1\n'
        '    fi\n'
        '    ;;\n'
        '  *) exit 98 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    ref = "registry.invalid/gpakoh/ssh-gateway-sshd@sha256:" + "a" * 64
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["REGISTRY"] = "registry.invalid"
    env["SSH_SMOKE_REF"] = ref
    env["SSH_SMOKE_ID"] = "sha256:" + "b" * 64
    env["SSH_SMOKE_WRONG_ID"] = "sha256:" + "c" * 64
    env["SSH_SMOKE_AGENT"] = "d" * 64
    env["SSH_SMOKE_GENERAL"] = "e" * 64
    env["SSH_SMOKE_MARKER"] = str(tmp_path / "replaced")
    env["SSH_SMOKE_DRIFT"] = drift
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ci-sshd-live-auth-check.sh"),
         "registry.invalid/gpakoh/ssh-gateway-sshd:latest" if drift == "malformed-ref" else ref],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    if expected_exit:
        assert expected_error in result.stderr
        assert "ssh-gateway-agent-sshd: pinned image" not in result.stdout
    else:
        assert result.stderr == ""
        assert "ssh-gateway-sshd: pinned image" in result.stdout
        assert "ssh-gateway-agent-sshd: pinned image" in result.stdout
