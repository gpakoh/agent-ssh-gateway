from __future__ import annotations

import os
import re
import runpy
import subprocess
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci-docker-build-retry.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
WEBUI_E2E = ROOT / "tests" / "test_webui_e2e.py"


def _fake_docker(tmp_path: Path, mode: str) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "count"
    fake = bin_dir / "docker"
    fake.write_text(
        """#!/usr/bin/env bash
set -u
count=0
if [ -f "$FAKE_DOCKER_COUNTER" ]; then count=$(cat "$FAKE_DOCKER_COUNTER"); fi
count=$((count + 1))
printf '%s\n' "$count" > "$FAKE_DOCKER_COUNTER"
printf '%s\n' "$*" >> "$FAKE_DOCKER_ARGS"
case "$FAKE_DOCKER_MODE" in
  always_success)
    exit 0
    ;;
  transient_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'failed to authorize: net/http: TLS handshake timeout' >&2
      exit 1
    fi
    exit 0
    ;;
  registry_auth_internal_server_error_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'failed to authorize: failed to fetch anonymous token: Get "https://auth.docker.io/token": Internal Server Error' >&2
      exit 1
    fi
    exit 0
    ;;
  persistent_transient)
    echo 'failed to fetch anonymous token: TLS handshake timeout' >&2
    exit 1
    ;;
  uv_connect_timeout_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'Failed to download `redis==8.1.0`' >&2
      echo 'client error (Connect)' >&2
      echo 'operation timed out' >&2
      exit 1
    fi
    exit 0
    ;;
  apt_proxy_502_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'Err:1 http://deb.debian.org/debian trixie InRelease' >&2
      echo '  502  Bad Gateway [IP: 198.51.100.10 3128]' >&2
      echo 'openssh-client : Depends: libedit2 but it is not installable' >&2
      exit 1
    fi
    exit 0
    ;;
  apt_proxy_connect_timeout_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'Connection timed out [IP: 192.0.2.10 3128]' >&2
      echo 'Could not connect to 192.0.2.10:3128 (192.0.2.10), connection timed out' >&2
      echo 'Unable to connect to 192.0.2.10:3128' >&2
      exit 1
    fi
    exit 0
    ;;
  buildkit_proxy_no_route_then_success)
    if [ "$count" -eq 1 ]; then
      echo 'failed to fetch anonymous token: proxyconnect tcp: dial tcp 192.0.2.10:3128: connect: no route to host' >&2
      exit 1
    fi
    exit 0
    ;;
  proxy_502_until_direct)
    if [ -z "${HTTP_PROXY:-}" ] && [ -z "${HTTPS_PROXY:-}" ] && \
       [ -z "${http_proxy:-}" ] && [ -z "${https_proxy:-}" ] && \
       [[ "$*" == *"--build-arg http_proxy= --build-arg https_proxy= --build-arg HTTP_PROXY= --build-arg HTTPS_PROXY="* ]]; then
      exit 0
    fi
    echo 'Err:1 http://deb.debian.org/debian trixie InRelease' >&2
    echo '  502  Bad Gateway [IP: 198.51.100.10 3128]' >&2
    exit 1
    ;;
  deterministic_failure)
    echo 'Dockerfile:42: unknown instruction: BROKEN' >&2
    exit 1
    ;;
  *)
    echo "unknown fake mode: $FAKE_DOCKER_MODE" >&2
    exit 9
    ;;
esac
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    args_log = tmp_path / "args.log"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "FAKE_DOCKER_MODE": mode,
            "FAKE_DOCKER_COUNTER": str(counter),
            "FAKE_DOCKER_ARGS": str(args_log),
            "CI_DOCKER_BUILD_MAX_ATTEMPTS": "3",
            "CI_DOCKER_BUILD_RETRY_DELAY_SECONDS": "0",
        }
    )
    return env, counter


def _run_wrapper(tmp_path: Path, mode: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    env, counter = _fake_docker(tmp_path, mode)
    for key in ("RUNNER_NAME", "GITHUB_RUN_ID", "GITHUB_JOB"):
        env.pop(key, None)
    result = subprocess.run(
        ["bash", str(SCRIPT), "-f", "Dockerfile.test", "--build-arg", "X=1", "."],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    return result, counter


def _run_wrapper_with_proxy_args(
    tmp_path: Path,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    env, counter = _fake_docker(tmp_path, "proxy_502_until_direct")
    proxy = "http://proxy.example:3128"
    env.update(
        {
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
        }
    )
    result = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "-f",
            "Dockerfile.test",
            "--build-arg",
            f"http_proxy={proxy}",
            "--build-arg",
            f"https_proxy={proxy}",
            "--build-arg",
            f"HTTP_PROXY={proxy}",
            "--build-arg",
            f"HTTPS_PROXY={proxy}",
            "--build-arg",
            "KEEP=1",
            "-t",
            "example/image:test",
            ".",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    return result, counter


def test_transient_registry_failure_retries_and_recovers(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "transient_then_success")

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_registry_auth_internal_server_error_is_classified_as_transient(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(
        tmp_path, "registry_auth_internal_server_error_then_success"
    )

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_uv_connect_timeout_is_classified_as_transient(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "uv_connect_timeout_then_success")

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_apt_proxy_502_is_classified_as_transient_even_with_secondary_dependency_error(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(tmp_path, "apt_proxy_502_then_success")

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_apt_proxy_connect_timeout_is_classified_as_transient(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "apt_proxy_connect_timeout_then_success")

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_buildkit_proxy_no_route_is_classified_as_transient(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "buildkit_proxy_no_route_then_success")

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "transient network/registry error; retrying" in result.stderr


def test_persistent_proxy_502_falls_back_once_with_proxy_args_cleared(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper_with_proxy_args(tmp_path)
    args_lines = (tmp_path / "args.log").read_text(encoding="utf-8").splitlines()

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "4"
    assert len(args_lines) == 4
    assert args_lines[:3] == [args_lines[0]] * 3
    assert "http://proxy.example:3128" in args_lines[0]
    assert "http://proxy.example:3128" not in args_lines[3]
    assert "--build-arg http_proxy=" in args_lines[3]
    assert "--build-arg https_proxy=" in args_lines[3]
    assert "--build-arg HTTP_PROXY=" in args_lines[3]
    assert "--build-arg HTTPS_PROXY=" in args_lines[3]
    assert "--build-arg KEEP=1" in args_lines[3]
    assert "-t example/image:test ." in args_lines[3]
    assert "proxy retries exhausted; trying one direct fallback" in result.stderr
    assert "docker-build-direct-fallback-end" in result.stderr
    assert "status=success" in result.stderr


def test_deterministic_build_failure_is_not_retried(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "deterministic_failure")

    assert result.returncode == 1
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert "non-retryable error; not retrying" in result.stderr


def test_persistent_registry_failure_exhausts_bounded_retries(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "persistent_transient")

    assert result.returncode == 1
    assert counter.read_text(encoding="utf-8").strip() == "3"
    assert "failed after 3/3 transient-network attempts" in result.stderr


def test_ci_routes_all_image_builds_through_bounded_retry_wrapper() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    wrapped_dockerfiles = re.findall(
        r"(?m)^\s*bash scripts/ci-docker-build-retry\.sh -f (\S+)", workflow
    )
    assert sorted(wrapped_dockerfiles) == sorted(
        [
            "docker/Dockerfile",
            "docker/Dockerfile.mcp-server",
            "docker/sshd/Dockerfile",
            "docker/sshd-glibc/Dockerfile",
        ]
    )
    assert "          docker build -f" not in workflow


def test_ci_e2e_uses_digest_pinned_selenium_sidecar_and_requires_execution_proof() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    helper = (ROOT / "scripts" / "ci-selenium-sidecar.sh").read_text(encoding="utf-8")
    image = (
        "ghcr.io/seleniumhq/standalone-chromium:"
        "150.0.7871.114-chromedriver-150.0.7871.114-grid-4.46.0-20260707"
        "@sha256:3400b92f1cddb2dfaaf358654e8f7d83d7be45192fb73c5f28c25faa28d36504"
    )

    assert image in workflow
    assert "Start pinned Selenium Chromium sidecar" in workflow
    assert 'bash scripts/ci-selenium-sidecar.sh start "$selenium_image"' in workflow
    assert 'bash scripts/ci-selenium-sidecar.sh replace "$E2E_SELENIUM_IMAGE"' in workflow
    assert 'docker inspect "$job_container"' in helper
    assert 'timeout -k 5 600 docker pull "$image"' in helper
    assert 'docker run -d --pull=never' in helper
    assert '--network "container:${job_container}"' in helper
    assert 'SELENIUM_REMOTE_URL=http://127.0.0.1:4444/wd/hub' in workflow
    assert "Put preinstalled ChromeDriver on PATH" in workflow
    assert "github.server_url == 'https://github.com'" in workflow
    assert "Stop Selenium Chromium sidecar" in workflow
    assert "run: bash scripts/ci-selenium-sidecar.sh finalize" in workflow
    assert 'docker rm -f "$id"' in helper
    assert 'docker container ls -a --no-trunc --filter "id=$id"' in helper
    assert 'docker rm -f "$E2E_SELENIUM_CONTAINER"' not in workflow
    assert "services:\n      selenium:" not in workflow
    assert "steps.browser_check.outputs.available" not in workflow
    assert "uv run pytest tests/test_webui_e2e.py -m e2e -q --junitxml=e2e-results.xml" in workflow
    assert "uv run pytest -m e2e -q --junitxml=e2e-results.xml" not in workflow
    assert "if tests <= 0 or skipped != 0:" in workflow


def test_webui_e2e_remote_fixture_readiness_has_shared_runner_headroom_and_diagnostics() -> None:
    source = WEBUI_E2E.read_text(encoding="utf-8")

    assert "E2E_REMOTE_FIXTURE_READY_TIMEOUT_SECONDS = 60.0" in source
    assert "E2E_REMOTE_SESSION_ATTEMPTS = 3" in source
    assert "current_url=" in source
    assert "ready_state=" in source
    assert "page_source_bytes=" in source


def test_webui_e2e_remote_mode_exposes_all_browser_tests_without_local_toolchain(
    monkeypatch,
) -> None:
    """Exercise real E2E module import with a remote URL and NO local Chromium.

    Unit CI already runs under pytest; launching a second pytest inside each
    parallel shard can spend the full 60s budget waiting for interpreter/plugin
    startup on a contended runner, not on test collection. The dedicated E2E
    job still runs actual pytest collection AND all five browser tests against
    the pinned Selenium sidecar (see the adjacent CI contract assertion).
    """
    monkeypatch.setenv("SELENIUM_REMOTE_URL", "http://selenium.invalid:4444/wd/hub")
    with patch("shutil.which", return_value=None):
        module = runpy.run_path(str(WEBUI_E2E))

    assert module["_REMOTE_URL"] == "http://selenium.invalid:4444/wd/hub"
    assert module["_DRIVER"] is None and module["_CHROMIUM"] is None
    assert module["webdriver"] is not None, "Selenium Python bindings are required"
    assert getattr(module["pytestmark"], "name", None) == "e2e"
    tests = {
        name
        for name, value in vars(module["TestWebUiE2E"]).items()
        if name.startswith("test_") and callable(value)
    }
    assert tests == {
        "test_auth_register_and_app_shell",
        "test_session_panel_and_file_browser_present",
        "test_xterm_vendor_loaded",
        "test_append_line_system_type_escapes_html",
        "test_coordination_renders_only_confirmed_priority",
    }


def test_observability_success_emits_one_start_and_success_notice(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(tmp_path, "always_success")
    output = result.stderr

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert output.count("docker-build-start") == 1
    assert output.count("docker-build-end") == 1
    assert (
        "docker-build-start phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3"
        in output
    )
    assert (
        "docker-build-end phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3 status=success"
        in output
    )
    assert re.search(r"docker-build-end [^\n]*status=success duration_s=\d+", output)


def test_observability_transient_retry_then_success_emits_two_starts_and_two_ends(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(tmp_path, "transient_then_success")
    output = result.stderr
    lines = [line for line in output.splitlines() if line.strip()]
    starts = [line for line in lines if "docker-build-start" in line]
    ends = [line for line in lines if "docker-build-end" in line]

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert len(starts) == 2
    assert len(ends) == 2
    assert "attempt=1/3" in starts[0]
    assert "attempt=2/3" in starts[1]
    assert "attempt=1/3" in ends[0]
    assert "attempt=2/3" in ends[1]
    assert "status=transient_failure" in ends[0]
    assert "status=success" in ends[1]
    assert re.search(r"status=transient_failure duration_s=\d+", ends[0])
    assert re.search(r"status=success duration_s=\d+", ends[1])
    assert lines.index(ends[0]) < lines.index(starts[1])


def test_observability_nonretryable_failure_emits_nonretryable_status(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(tmp_path, "deterministic_failure")
    output = result.stderr

    assert result.returncode == 1
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert output.count("docker-build-start") == 1
    assert output.count("docker-build-end") == 1
    assert (
        "docker-build-end phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3 status=nonretryable_failure"
        in output
    )
    assert re.search(r"status=nonretryable_failure duration_s=\d+", output)


def test_observability_exhaustion_emits_transient_failure_status(
    tmp_path: Path,
) -> None:
    result, counter = _run_wrapper(tmp_path, "persistent_transient")
    output = result.stderr
    lines = [line for line in output.splitlines() if line.strip()]
    starts = [line for line in lines if "docker-build-start" in line]
    ends = [line for line in lines if "docker-build-end" in line]

    assert result.returncode == 1
    assert counter.read_text(encoding="utf-8").strip() == "3"
    assert len(starts) == 3
    assert len(ends) == 3
    for index, attempt in enumerate(("1", "2", "3")):
        assert f"attempt={attempt}/3" in ends[index]
        assert "status=transient_failure" in ends[index]
        assert re.search(r"status=transient_failure duration_s=\d+", ends[index])
    for index in range(2):
        assert lines.index(ends[index]) < lines.index(starts[index + 1])
    assert "failed after 3/3 transient-network attempts" in output


def test_observability_sanitizes_phase_runner_run_id_and_job(
    tmp_path: Path,
) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    env["RUNNER_NAME"] = "My Runner/Box:1"
    env["GITHUB_RUN_ID"] = "42$17"
    env["GITHUB_JOB"] = "build-job"
    result = subprocess.run(
        ["bash", str(SCRIPT), "--build-arg", "X=1", "-f", "My Dockerfile:latest", "."],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    output = result.stderr

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "1"
    identity = (
        "phase=My_Dockerfile_latest runner=My_Runner_Box_1 "
        "run_id=42_17 job=build-job"
    )
    assert f"docker-build-start {identity}" in output
    assert f"docker-build-end {identity} attempt=1/3 status=success" in output
    assert "My Runner" not in output
    assert "42$17" not in output


def test_observability_empty_env_renders_unknown(tmp_path: Path) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    for key in ("RUNNER_NAME", "GITHUB_RUN_ID", "GITHUB_JOB"):
        env.pop(key, None)
    result = subprocess.run(
        ["bash", str(SCRIPT), "-f", "Dockerfile.test", "."],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert (
        "docker-build-start phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3"
        in result.stderr
    )
    assert (
        "docker-build-end phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3 status=success"
        in result.stderr
    )


def test_observability_phase_forms_and_current_dockerfiles(tmp_path: Path) -> None:
    env, _ = _fake_docker(tmp_path, "always_success")
    cases = [
        ("docker_Dockerfile", ["-f", "docker/Dockerfile"]),
        ("docker_Dockerfile.mcp-server", ["--file", "docker/Dockerfile.mcp-server"]),
        ("docker_sshd_Dockerfile", ["-f=docker/sshd/Dockerfile"]),
        ("docker_Dockerfile", ["--file=docker/Dockerfile"]),
        ("Dockerfile.test", ["--build-arg", "X=1", "-f", "Dockerfile.test", "."]),
        ("unknown", ["."]),
    ]
    for expected, args in cases:
        result = subprocess.run(
            ["bash", str(SCRIPT)] + args,
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, (expected, result.stderr)
        assert f"docker-build-start phase={expected}" in result.stderr, (expected, result.stderr)


def test_observability_argv_forwarded_to_docker_unchanged(tmp_path: Path) -> None:
    result, counter = _run_wrapper(tmp_path, "transient_then_success")
    args_lines = (tmp_path / "args.log").read_text(encoding="utf-8").splitlines()

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert args_lines == [
        "build -f Dockerfile.test --build-arg X=1 .",
        "build -f Dockerfile.test --build-arg X=1 .",
    ]


def test_observability_unchanged_defaults_and_validation_exit_codes(
    tmp_path: Path,
) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    for key in (
        "CI_DOCKER_BUILD_MAX_ATTEMPTS",
        "CI_DOCKER_BUILD_RETRY_DELAY_SECONDS",
        "RUNNER_NAME",
        "GITHUB_RUN_ID",
        "GITHUB_JOB",
    ):
        env.pop(key, None)
    result = subprocess.run(
        ["bash", str(SCRIPT), "-f", "Dockerfile.test", "."],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert (
        "docker-build-start phase=Dockerfile.test runner=unknown run_id=unknown "
        "job=unknown attempt=1/3"
        in result.stderr
    )

    invalid_env = os.environ.copy()
    invalid_env["CI_DOCKER_BUILD_MAX_ATTEMPTS"] = "0"
    result = subprocess.run(
        ["bash", str(SCRIPT), "-f", "Dockerfile.test", "."],
        cwd=ROOT,
        env=invalid_env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 2
    assert "invalid CI_DOCKER_BUILD_MAX_ATTEMPTS: 0" in result.stderr

def test_iidfile_equals_form_clears_old_output(tmp_path: Path) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    output = tmp_path / "image-id"
    output.write_text("stale")
    result = subprocess.run(
        ["bash", str(SCRIPT), f"--iidfile={output}", "."],
        cwd=ROOT, env=env, text=True, capture_output=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert counter.read_text().strip() == "1"
    assert not output.exists()


def test_iidfile_symlink_is_refused_without_touching_target(tmp_path: Path) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    target = tmp_path / "preserve"
    target.write_text("original")
    output = tmp_path / "image-id"
    output.symlink_to(target)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--iidfile", str(output), "."],
        cwd=ROOT, env=env, text=True, capture_output=True, check=False, timeout=10,
    )
    assert result.returncode == 2
    assert "unsafe --iidfile output path" in result.stderr
    assert not counter.exists()
    assert output.is_symlink()
    assert target.read_text() == "original"


def test_duplicate_iidfile_is_refused_before_build(tmp_path: Path) -> None:
    env, counter = _fake_docker(tmp_path, "always_success")
    output = tmp_path / "image-id"
    output.write_text("original")
    result = subprocess.run(
        ["bash", str(SCRIPT), "--iidfile", str(output), f"--iidfile={output}", "."],
        cwd=ROOT, env=env, text=True, capture_output=True, check=False, timeout=10,
    )
    assert result.returncode == 2
    assert "expected one nonempty --iidfile path" in result.stderr
    assert not counter.exists()
    assert output.read_text() == "original"
