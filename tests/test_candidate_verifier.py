from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import pytest

from examples.mcp_server import candidate_verifier as candidate_verifier_module
from examples.mcp_server.candidate_verifier import (
    CandidateVerificationError,
    build_candidate_verifier_script,
    build_ephemeral_verifier_argv,
    verify_candidate_via_docker,
    verify_workspace_via_docker,
)


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "candidates"
    staging = root / "project" / "task" / "candidate-staging" / "repo"
    staging.mkdir(parents=True)
    monkeypatch.setenv("MCP_TASK_CANDIDATE_ROOT", str(root))
    monkeypatch.setenv("MCP_TASK_CANDIDATE_VOLUME_NAME", "ssh-gateway-mcp-candidates")
    monkeypatch.setenv("MCP_VERIFIER_IMAGE", "registry.invalid/ssh-gateway-sshd:deadbeef")
    monkeypatch.setenv("MCP_CANDIDATE_VERIFY_TIMEOUT_SECONDS", "120")
    return staging


@pytest.mark.parametrize("case", ["disabled", "eligible", "unsupported", "stale-base", "incomplete", "mutable", "same-image"])
def test_explicit_overlay_pin_selection(monkeypatch, tmp_path, case):
    _configure(monkeypatch, tmp_path)
    base = "registry.invalid/ssh-gateway-sshd@sha256:" + "a" * 64
    overlay = "registry.invalid/verifier-overlay@sha256:" + "b" * 64
    monkeypatch.setenv("MCP_VERIFIER_IMAGE", base)
    monkeypatch.delenv("MCP_VERIFIER_OVERLAY_IMAGE", raising=False)
    monkeypatch.delenv("MCP_VERIFIER_OVERLAY_BASE", raising=False)
    checks = ["uv run --extra dev pytest -q tests/test_build_info.py"]
    if case != "disabled":
        monkeypatch.setenv("MCP_VERIFIER_OVERLAY_IMAGE",
                           "registry.invalid/overlay:latest" if case == "mutable" else base if case == "same-image" else overlay)
        if case != "incomplete":
            monkeypatch.setenv("MCP_VERIFIER_OVERLAY_BASE",
                               base.replace("a" * 64, "c" * 64) if case == "stale-base" else base)
    if case == "unsupported":
        checks.append("ruff check app")
    if case in {"incomplete", "mutable", "same-image"}:
        with pytest.raises(CandidateVerificationError) as caught:
            candidate_verifier_module._selected_verifier_image(checks)
        assert caught.value.code == "VERIFIER_ENV_UNAVAILABLE"
    else:
        expected = (overlay, base) if case == "eligible" else (base, "")
        assert candidate_verifier_module._selected_verifier_image(checks) == expected


@pytest.mark.parametrize("case", ["disabled", "qualified", "ordinary", "mutable", "same", "other-repo", "compound", "stale"])
def test_systemd_release_image_selection(monkeypatch, tmp_path, case):
    _configure(monkeypatch, tmp_path)
    base = "registry.invalid/ssh-gateway-sshd@sha256:" + "a" * 64
    alternate = "registry.invalid/mcp-server@sha256:" + "b" * 64
    monkeypatch.setenv("MCP_VERIFIER_IMAGE", base)
    monkeypatch.delenv("MCP_VERIFIER_OVERLAY_IMAGE", raising=False)
    monkeypatch.delenv("MCP_VERIFIER_OVERLAY_BASE", raising=False)
    monkeypatch.delenv("MCP_SYSTEMD_VERIFIER_IMAGE", raising=False)
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", alternate)
    checks = ["ruff check scripts", _STATIC_SYSTEMD_CHECK]
    if case != "disabled":
        monkeypatch.setenv(
            "MCP_SYSTEMD_VERIFIER_IMAGE",
            "registry.invalid/mcp-server:latest" if case == "mutable"
            else base if case == "same"
            else alternate.replace("/mcp-server@", "/other@") if case == "other-repo"
            else alternate,
        )
    if case == "ordinary":
        checks = ["ruff check scripts"]
    if case == "compound":
        checks = [_STATIC_SYSTEMD_CHECK + " && true"]
    if case == "stale":
        monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", alternate.replace("b" * 64, "c" * 64))
    if case in {"mutable", "same", "other-repo", "stale"}:
        with pytest.raises(CandidateVerificationError) as caught:
            candidate_verifier_module._selected_systemd_verifier_image(checks)
        assert caught.value.code == "VERIFIER_ENV_UNAVAILABLE"
    else:
        expected = alternate if case == "qualified" else None
        assert candidate_verifier_module._selected_systemd_verifier_image(checks) == expected


def test_systemd_release_image_uses_same_ordered_receipts_and_no_new_environment(monkeypatch, tmp_path):
    staging = _configure(monkeypatch, tmp_path)
    image = "registry.invalid/mcp-server@sha256:" + "b" * 64
    monkeypatch.setenv("MCP_SYSTEMD_VERIFIER_IMAGE", image)
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", image)
    monkeypatch.setenv("MCP_ANDROID_SDK_HOST_PATH", "/opt/android-sdk")
    checks = ["ruff check scripts", _STATIC_SYSTEMD_CHECK, "python3 -m unittest -q"]
    runs = []

    def runner(argv, **kwargs):
        if argv[:2] == ["docker", "run"]:
            runs.append(argv)
            script = kwargs["input"]
            assert _script_checks(script) == checks
            assert "IMAGE=" + image in script
            run_id = _run_id_from_script(script)
            stdout = "".join(
                _receipt_line(run_id, image, i, command) + "\n"
                for i, command in enumerate(checks)
            )
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(
        staging_root=staging, expected_sha="e" * 40, required_checks=checks, runner=runner,
    )
    assert receipt["verifier_image"] == image
    assert receipt["check_count"] == 3
    assert [c["command"] for c in receipt["checks"]] == checks
    assert all(c["verifier_image"] == image for c in receipt["checks"])
    assert len(runs) == 1
    argv = runs[0]
    assert argv[argv.index("--user") + 1] == "1000:1000"
    assert argv[argv.index("--pull") + 1] == "never"
    assert argv[argv.index("--workdir") + 1] == "/tmp"
    assert "--no-healthcheck" in argv
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in argv
    assert "--read-only" in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert len([a for a in argv if a.startswith("type=volume,")]) == 1
    assert any(a.startswith("/app/data:") for a in argv)
    assert "/var/run/docker.sock" not in " ".join(argv)
    assert image in argv


def test_systemd_release_toolchain_pins_and_build_qualification():
    import tomllib

    from scripts import qualify_systemd_verifier

    root = Path(__file__).resolve().parents[1]
    lock = tomllib.loads((root / "uv.lock").read_text())
    ruff = next(p for p in lock["package"] if p["name"] == "ruff")
    requirements = (root / "docker/systemd-verifier-requirements.txt").read_text()
    assert f"ruff=={ruff['version']} " in requirements
    expected = {
        w["hash"] for w in ruff["wheels"]
        if "manylinux_2_17_" in w["url"] and (
            "x86_64" in w["url"] or "aarch64" in w["url"]
        )
    }
    assert len(expected) == 2
    assert set(re.findall(r"sha256:[a-f0-9]{64}", requirements)) == expected
    assert hashlib.sha256(qualify_systemd_verifier._TIMER.encode()).hexdigest() == (
        "25c6da206fa8cfae5904f88ea4a51b542903626bfb9b398d4801f65e9c812508"
    )
    assert hashlib.sha256(qualify_systemd_verifier._SERVICE.encode()).hexdigest() == (
        "f3fb1d935f9a54e9a40e2e30263eb52210f690bc3170faad58944f8aac2a3fe7"
    )
    dockerfile = (root / "docker/Dockerfile.mcp-server").read_text()
    assert "ARG SYSTEMD_APT_VERSION=257.13-1~deb13u1" in dockerfile
    assert '--require-hashes --no-deps --only-binary=:all:' in dockerfile
    workflow = (root / ".github/workflows/ci.yml").read_text()
    gate = workflow.split(
        "- name: Qualify mixed static-unit checks in the existing MCP release image", 1,
    )[1].split("- name: Build sshd executor image", 1)[0]
    assert "CI_SMOKE_MCP_IMAGE_ID" in gate
    for option in ("--pull never", "--network none", "--read-only",
                   "--cap-drop ALL", "--user 1000:1000", "--no-healthcheck"):
        assert option in gate
    assert "qualify_systemd_verifier.py" in gate
    compose = (root / "docker/docker-compose.yml").read_text()
    assert "MCP_SYSTEMD_VERIFIER_IMAGE=${MCP_SYSTEMD_VERIFIER_IMAGE:-}" in compose


def _run_id_from_script(script: str) -> str:
    match = re.search(r"(?m)^RUN_ID=([0-9a-f]+)$", script)
    assert match is not None, "verifier script must embed RUN_ID"
    return match.group(1)


def _image_ref() -> str:
    return os.environ["MCP_VERIFIER_IMAGE"]


def _script_checks(script: str) -> list[str]:
    positions = [match.start() for match in re.finditer(r"(?m)^CHECK=", script)]
    positions.append(len(script))
    checks: list[str] = []
    for index in range(len(positions) - 1):
        start = positions[index] + len("CHECK=")
        block = script[start : positions[index + 1]]
        lexer = shlex.shlex(block, posix=True)
        lexer.whitespace_split = True
        checks.append(next(iter(lexer)))
    return checks


def _primary_tool_for(command: str) -> dict[str, Any]:
    try:
        first = shlex.split(command)[0]
    except (ValueError, IndexError):
        first = ""
    builtins = {"true", "false", "echo", "cd", "printf", "set", "test"}
    if first in builtins:
        return {
            "kind": "builtin",
            "name": first,
            "class": "builtin",
            "shell_path": "/bin/sh",
            "shell_sha256": "0" * 64,
            "shell_identity": "verifier-sh",
        }
    return {
        "kind": "external",
        "name": first or "tool",
        "basename": first or "tool",
        "path": f"/usr/bin/{first or 'tool'}",
        "sha256": "1" * 64,
        "version": "1.0",
    }


def _receipt_line(
    run_id: str,
    image: str,
    index: int,
    command: str,
    *,
    exit_code: int = 0,
    duration_ms: int = 7,
    stdout_tail: str = "",
    stderr_tail: str = "",
    primary_tool: dict[str, Any] | None = None,
    before_sha: str = "b" * 64,
    after_sha: str | None = None,
    before_bytes: int = 32,
    after_bytes: int = 32,
    before_entries: int = 1,
    after_entries: int = 1,
    cwd: str = ".",
    extra: dict[str, Any] | None = None,
) -> str:
    resolved_after_sha = before_sha if after_sha is None else after_sha
    payload: dict[str, Any] = {
        "v": 1,
        "run_id": run_id,
        "verifier_image": image,
        "check_index": index,
        "command": command,
        "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest(),
        "cwd": cwd,
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "primary_tool": primary_tool if primary_tool is not None else _primary_tool_for(command),
        "before_status_sha256": before_sha,
        "before_status_bytes": before_bytes,
        "before_status_entries": before_entries,
        "after_status_sha256": resolved_after_sha,
        "after_status_bytes": after_bytes,
        "after_status_entries": after_entries,
        "mutation_changed": before_sha != resolved_after_sha,
    }
    if extra:
        payload.update(extra)
    return candidate_verifier_module._encode_receipt_frame(payload)


def _stdout_from_script(
    script: str,
    *,
    commands: list[str] | None = None,
) -> str:
    run_id = _run_id_from_script(script)
    image = _image_ref()
    resolved_commands = commands if commands is not None else _script_checks(script)
    lines = [
        _receipt_line(run_id, image, index, command)
        for index, command in enumerate(resolved_commands)
    ]
    return "".join(line + "\n" for line in lines)


def _success_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    if len(argv) > 1 and argv[1] == "run":
        stdout = _stdout_from_script(kwargs["input"])
        return subprocess.CompletedProcess(argv, 0, stdout, "")
    return subprocess.CompletedProcess(argv, 0, "", "")


def _run_verifier_script_locally(
    tmp_path: Path,
    required_checks: list[str],
    *,
    run_id: str,
    verifier_image: str,
) -> tuple[int, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    script = build_candidate_verifier_script(
        staging_root=repo,
        expected_sha=expected_sha,
        required_checks=required_checks,
        run_id=run_id,
        verifier_image=verifier_image,
    )
    script = script.replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    result = subprocess.run(
        ["sh"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return result.returncode, result.stdout, expected_sha


def test_verifier_script_clones_read_only_source_into_disposable_tmp() -> None:
    script = build_candidate_verifier_script(
        staging_root=Path("/var/lib/mcp-candidates/project/task/attempt/candidate-staging/repo"),
        expected_sha="1" * 40,
        required_checks=["pytest -q"],
    )
    assert 'mktemp -d /tmp/mcp-candidate-verify.' in script
    assert 'git clone --no-hardlinks --no-checkout "$SOURCE" "$VERIFY_ROOT/repo"' in script
    assert '(cd "$VERIFY_ROOT/repo"' in script
    assert 'cd "$SOURCE"' not in script
    assert 'git -C "$SOURCE"' not in script
    assert "SOURCE=/candidate-src" in script
    assert "/var/lib/mcp-candidates/project/task/attempt" not in script
    assert 'pytest -q' in script
    assert "MCP_CHECK_RECEIPT_V1:" in script
    assert "MCP_FRAME_BUILDER_EOF" in script


@pytest.mark.parametrize("inherited", [False, True])
def test_verifier_gradle_home_is_private_writable_and_disposable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: bool,
) -> None:
    outside = tmp_path / "outside-gradle"
    if inherited:
        monkeypatch.setenv("GRADLE_USER_HOME", str(outside))
    else:
        monkeypatch.delenv("GRADLE_USER_HOME", raising=False)
    marker = tmp_path / "observed-home"
    check = (
        'test "$GRADLE_USER_HOME" = "$HOME/.gradle" && '
        'test -d "$GRADLE_USER_HOME" && '
        'mkdir -p "$GRADLE_USER_HOME/wrapper/dists" && '
        'touch "$GRADLE_USER_HOME/wrapper/dists/probe.lck" && '
        f'printf "%s" "$GRADLE_USER_HOME" > {shlex.quote(str(marker))}'
    )
    rc, _, _ = _run_verifier_script_locally(
        tmp_path, [check], run_id="a" * 32, verifier_image="test-image",
    )
    assert rc == 0
    observed = Path(marker.read_text(encoding="utf-8"))
    assert observed.name == ".gradle"
    assert observed.parent.name == "home"
    assert observed.parent.parent.name.startswith("mcp-candidate-verify.")
    assert not observed.parent.parent.exists()
    assert not outside.exists()


@pytest.mark.parametrize("inherited", [False, True])
def test_verifier_android_and_jvm_home_are_disposable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: bool,
) -> None:
    outside = tmp_path / "outside-android"
    inherited_options = "-Dgateway.test=kept -Duser.home=/outside" if inherited else ""
    if inherited:
        monkeypatch.setenv("ANDROID_USER_HOME", str(outside))
        monkeypatch.setenv("JAVA_TOOL_OPTIONS", inherited_options)
    else:
        monkeypatch.delenv("ANDROID_USER_HOME", raising=False)
        monkeypatch.delenv("JAVA_TOOL_OPTIONS", raising=False)
    marker = tmp_path / "observed-android-home"
    expected_options = f"{inherited_options} " if inherited else ""
    check = (
        'test "$ANDROID_USER_HOME" = "$HOME/.android" && '
        'test -d "$ANDROID_USER_HOME" && '
        f'test "$JAVA_TOOL_OPTIONS" = "{expected_options}-Duser.home=$HOME" && '
        'touch "$ANDROID_USER_HOME/metrics-probe" && '
        f'printf "%s" "$ANDROID_USER_HOME" > {shlex.quote(str(marker))}'
    )
    rc, _, _ = _run_verifier_script_locally(
        tmp_path, [check], run_id="a" * 32, verifier_image="test-image",
    )
    assert rc == 0
    observed = Path(marker.read_text(encoding="utf-8"))
    assert observed.name == ".android"
    assert observed.parent.name == "home"
    assert observed.parent.parent.name.startswith("mcp-candidate-verify.")
    assert not observed.parent.parent.exists()
    assert not outside.exists()


def test_verifier_command_is_shell_quoted_as_data() -> None:
    command = "printf '%s\n' 'a; exit 99'"
    script = build_candidate_verifier_script(
        staging_root=Path("/var/lib/mcp-candidates/repo"),
        expected_sha="2" * 40,
        required_checks=[command],
    )
    assert "CHECK=" in script
    assert 'sh -c "$CHECK"' in script


def test_ephemeral_docker_argv_has_narrow_security_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    argv = build_ephemeral_verifier_argv(
        staging_root=staging,
        volume_name="ssh-gateway-mcp-candidates",
        image="registry.invalid/ssh-gateway-sshd:deadbeef",
        timeout_seconds=120,
    )
    assert argv[:3] == ["docker", "run", "-i"]
    joined = " ".join(argv)
    for token in (
        "--rm",
        "--init",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges:true",
        "--pids-limit 256",
    ):
        assert token in joined
    assert "--network bridge" in joined
    assert "--entrypoint /usr/bin/timeout" in joined
    assert " KILL 120 /bin/sh -s" in joined
    assert "type=volume,src=ssh-gateway-mcp-candidates" in joined
    assert "dst=/candidate-src" in joined
    assert "volume-subpath=project/task/candidate-staging/repo" in joined
    assert "dst=" + str(tmp_path / "candidates") not in joined
    assert ",readonly" in joined
    assert "/var/run/docker.sock" not in joined
    assert "agent_runtime" not in joined
    assert "internal_net" not in joined
    assert "verifier_net" not in joined


@pytest.mark.parametrize("eligible", [True, False])
def test_overlay_selection_binds_actual_container_and_receipt(monkeypatch, tmp_path, eligible):
    staging = _configure(monkeypatch, tmp_path)
    base = "registry.invalid/ssh-gateway-sshd@sha256:" + "a" * 64
    overlay = "registry.invalid/verifier-overlay@sha256:" + "b" * 64
    monkeypatch.setenv("MCP_VERIFIER_IMAGE", base)
    monkeypatch.setenv("MCP_VERIFIER_OVERLAY_IMAGE", overlay)
    monkeypatch.setenv("MCP_VERIFIER_OVERLAY_BASE", base)
    expected = overlay if eligible else base
    checks = ["pytest -q tests/test_build_info.py"] if eligible else ["pytest -q tests"]
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "run":
            assert argv[argv.index("--entrypoint") + 2] == expected
            assert ("--pull" in argv) == eligible
            if eligible:
                assert argv[argv.index("--pull") + 1] == "never"
            script = kwargs["input"]
            assert ("--verify-overlay-base " + base in script) == eligible
            if eligible:
                assert script.index("--verify-overlay-base") < script.index("git clone")
            return subprocess.CompletedProcess(
                argv, 0, _receipt_line(_run_id_from_script(script), expected, 0, checks[0]), ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(staging_root=staging, expected_sha="3" * 40,
                                          required_checks=checks, runner=runner)
    assert receipt["verifier_image"] == expected
    assert receipt["checks"][0]["verifier_image"] == expected
    assert [argv[1] for argv in calls] == ["run", "rm"]


def test_ephemeral_verifier_mounts_configured_android_sdk_read_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    argv = build_ephemeral_verifier_argv(
        staging_root=staging,
        volume_name="ssh-gateway-mcp-candidates",
        image="registry.invalid/ssh-gateway-sshd:deadbeef",
        timeout_seconds=120,
        android_sdk_host_path="/opt/android-sdk",
    )
    assert (
        "type=bind,src=/opt/android-sdk,dst=/opt/android-sdk,readonly"
        in argv
    )
    assert argv.index("--mount") < argv.index("registry.invalid/ssh-gateway-sshd:deadbeef")


@pytest.mark.parametrize(
    "unsafe_path",
    ["relative/android-sdk", "/opt/sdk,ro", "/opt/../etc"],
)
def test_ephemeral_verifier_rejects_unsafe_android_sdk_bind_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unsafe_path: str
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    with pytest.raises(CandidateVerificationError) as exc_info:
        build_ephemeral_verifier_argv(
            staging_root=staging,
            volume_name="ssh-gateway-mcp-candidates",
            image="registry.invalid/ssh-gateway-sshd:deadbeef",
            timeout_seconds=120,
            android_sdk_host_path=unsafe_path,
        )
    assert exc_info.value.code == "VERIFIER_ENV_UNAVAILABLE"
    assert exc_info.value.details["mutation_occurred"] is False


def test_each_verification_cleans_only_its_execution_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), dict(kwargs)))
        if len(argv) > 1 and argv[1] == "run":
            return subprocess.CompletedProcess(
                argv, 0, _stdout_from_script(kwargs["input"]), ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    for _ in range(2):
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="3" * 40,
            required_checks=["pytest -q"],
            runner=runner,
        )

    assert [call[0][1] for call in calls] == ["run", "rm", "run", "rm"]
    run_calls = [call for call in calls if call[0][1] == "run"]
    cleanup_calls = [call for call in calls if call[0][1] == "rm"]
    assert len(run_calls) == 2
    run_names = [call[0][call[0].index("--name") + 1] for call in run_calls]
    cleanup_names = [call[0][-1] for call in cleanup_calls]
    assert len(set(run_names)) == 2
    assert cleanup_names == run_names
    assert all(name.startswith("mcp-candidate-verifier-") for name in run_names)
    assert all(call[1]["input"].endswith("exit 0") for call in run_calls)


def test_concurrent_verifications_do_not_reuse_or_cross_clean_container_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    overlap = Barrier(2)
    lock = Lock()
    run_names: list[str] = []
    cleanup_names: list[str] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "run":
            name = argv[argv.index("--name") + 1]
            with lock:
                run_names.append(name)
            overlap.wait(timeout=5)
        elif argv[1] == "rm":
            with lock:
                cleanup_names.append(argv[-1])
        if _kwargs.get("input"):
            return subprocess.CompletedProcess(argv, 0, _stdout_from_script(_kwargs["input"]), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def verify_once(expected_sha: str) -> None:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha=expected_sha,
            required_checks=["pytest -q"],
            runner=runner,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(verify_once, "a" * 40), pool.submit(verify_once, "b" * 40)]
        for future in futures:
            future.result(timeout=10)

    assert len(run_names) == 2
    assert len(set(run_names)) == 2
    assert sorted(cleanup_names) == sorted(run_names)


@pytest.mark.parametrize("failure_mode", ["nonzero", "cancelled"])
def test_concurrent_success_and_failure_clean_up_only_owned_containers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure_mode: str
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    overlap = Barrier(2)
    lock = Lock()
    names: list[str] = []
    removed: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "rm":
            with lock:
                removed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv[1] == "run"
        name = argv[argv.index("--name") + 1]
        with lock:
            names.append(name)
            should_fail = len(names) == 2
        overlap.wait(timeout=5)
        if should_fail and failure_mode == "cancelled":
            raise asyncio.CancelledError
        if should_fail:
            return subprocess.CompletedProcess(argv, 83, "", "controlled failure")
        return subprocess.CompletedProcess(
            argv, 0, _stdout_from_script(kwargs["input"]), ""
        )

    def verify_once(expected_sha: str) -> str:
        try:
            verify_candidate_via_docker(
                staging_root=staging,
                expected_sha=expected_sha,
                required_checks=["true"],
                runner=runner,
            )
        except CandidateVerificationError:
            return "failed"
        except asyncio.CancelledError:
            return "cancelled"
        return "passed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(verify_once, "a" * 40), pool.submit(verify_once, "b" * 40)]
        outcomes = [future.result(timeout=10) for future in futures]

    assert sorted(outcomes) == sorted(
        ["passed", "cancelled" if failure_mode == "cancelled" else "failed"]
    )
    assert len(names) == 2
    assert names[0] != names[1]
    assert sorted(removed) == sorted(names)


def test_cancellation_cleans_only_started_execution_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[1] == "run":
            raise asyncio.CancelledError
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(asyncio.CancelledError):
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="c" * 40,
            required_checks=["pytest -q"],
            runner=runner,
        )

    assert [argv[1] for argv in calls] == ["run", "rm"]
    run_name = calls[0][calls[0].index("--name") + 1]
    assert calls[1][-1] == run_name


def test_timeout_forces_container_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if len(argv) > 1 and argv[1] == "run":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError, match="timed out"):
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="4" * 40,
            required_checks=["pytest -q"],
            runner=runner,
        )
    assert [argv[1] for argv in calls] == ["run", "rm"]
    run_name = calls[0][calls[0].index("--name") + 1]
    assert calls[1][-1] == run_name


@pytest.mark.parametrize("remove", ["nonzero", "timeout", "oserror", "malformed"])
@pytest.mark.parametrize("inventory", ["absent", "present", "error", "warning", "malformed", "timeout", "oserror"])
def test_failed_remove_requires_successful_exact_name_inventory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remove: str, inventory: str,
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    calls: list[list[str]] = []
    name = ""

    def runner(argv: list[str], **kwargs: Any) -> Any:
        nonlocal name
        calls.append(list(argv))
        if argv[1] == "run":
            name = argv[argv.index("--name") + 1]
            return _success_runner(argv, **kwargs)
        if argv[1] == "rm":
            assert argv == ["docker", "rm", "-f", name]
            if remove == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if remove == "oserror":
                raise OSError("private diagnostic")
            return subprocess.CompletedProcess(argv, None if remove == "malformed" else 1, "", "")
        assert argv == [
            "docker", "ps", "-a", "--no-trunc", "--filter",
            f"name=^/{name}$", "--format", "{{.Names}}",
        ]
        assert kwargs["timeout"] == 15
        if inventory == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if inventory == "oserror":
            raise OSError("private diagnostic")
        return subprocess.CompletedProcess(
            argv, 1 if inventory == "error" else 0,
            name + "\n" if inventory == "present" else None if inventory == "malformed" else "",
            "private diagnostic" if inventory == "warning" else "",
        )

    kwargs = dict(
        staging_root=staging, expected_sha="4" * 40,
        required_checks=["true"], runner=runner,
    )
    if inventory == "absent":
        assert verify_candidate_via_docker(**kwargs)["check_count"] == 1
    else:
        with pytest.raises(CandidateVerificationError) as caught:
            verify_candidate_via_docker(**kwargs)
        assert caught.value.code == "VERIFIER_ENV_UNAVAILABLE"
        assert caught.value.retryable is False
        assert caught.value.details["cleanup_observation"] == "unproven"
        assert "private diagnostic" not in repr(caught.value.details)
    assert [argv[1] for argv in calls] == ["run", "rm", "ps"]


@pytest.mark.parametrize("failure", ["timeout", "oserror", "nonzero", "cancelled"])
def test_cleanup_uncertainty_preserves_original_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> Any:
        if argv[1] == "run":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if failure == "oserror":
                raise OSError("private diagnostic")
            if failure == "cancelled":
                raise asyncio.CancelledError
            return subprocess.CompletedProcess(argv, 83, "", "")
        return subprocess.CompletedProcess(argv, 1, "", "private diagnostic")

    args = dict(staging_root=staging, expected_sha="4" * 40, required_checks=["true"], runner=runner)
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            verify_candidate_via_docker(**args)
    else:
        with pytest.raises(CandidateVerificationError) as caught:
            verify_candidate_via_docker(**args)
        assert caught.value.code == {
            "timeout": "VERIFIER_BOOTSTRAP_FAILED", "oserror": "VERIFIER_ENV_UNAVAILABLE",
            "nonzero": "CANDIDATE_CHECK_FAILED",
        }[failure]
        assert caught.value.retryable is False
        assert caught.value.details["cleanup_observation"] == "unproven"


def test_verifier_nonzero_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        rc = 83 if len(argv) > 1 and argv[1] == "run" else 0
        return subprocess.CompletedProcess(argv, rc, "", "")

    with pytest.raises(CandidateVerificationError, match="exit code 83"):
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="5" * 40,
            required_checks=["false"],
            runner=runner,
        )


def test_verifier_exit_codes_have_operator_actionable_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    expectations = {
        80: ("VERIFIER_BOOTSTRAP_FAILED", "verifier_bootstrap", True),
        81: ("CANDIDATE_SOURCE_UNAVAILABLE", "candidate_checkout", False),
        82: ("VERIFIER_ENV_UNAVAILABLE", "verifier_env", True),
        83: ("CANDIDATE_CHECK_FAILED", "candidate_check", False),
    }

    for exit_code, (expected_code, expected_phase, expected_retryable) in expectations.items():
        def runner(
            argv: list[str],
            exit_code: int = exit_code,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            rc = exit_code if len(argv) > 1 and argv[1] == "run" else 0
            return subprocess.CompletedProcess(
                argv,
                rc,
                stdout="MCP_VERIFY_EXIT=7\nMCP_VERIFY_CHECK=0\n",
                stderr="",
            )

        with pytest.raises(CandidateVerificationError) as exc_info:
            verify_candidate_via_docker(
                staging_root=staging,
                expected_sha="5" * 40,
                required_checks=["pytest -q"],
                runner=runner,
            )

        err = exc_info.value
        assert err.code == expected_code
        assert err.phase == expected_phase
        assert err.retryable is expected_retryable
        assert err.details["phase"] == expected_phase
        assert err.details["mutation_occurred"] is False


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        ("python_missing", "python_missing"),
        ("metadata_invalid", "metadata_invalid"),
        ("uv_missing", "uv_missing"),
        ("uv_sync", "uv_sync"),
        ("requirements_invalid", "requirements_invalid"),
        ("requirements_venv", "requirements_venv"),
        ("requirements_sync", "requirements_sync"),
        ("uv_sync%2fother", None),
        ("uv_sync\nMCP_VERIFY_ENV_STAGE=metadata_invalid", None),
    ],
)
def test_verifier_exit82_reports_only_allowlisted_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str, expected: str | None
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            return subprocess.CompletedProcess(
                argv,
                82,
                f"MCP_VERIFY_ENV_STAGE={marker}\n",
                "Authorization: Bearer secret-should-not-appear\n",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="5" * 40,
            required_checks=["pytest -q"],
            runner=runner,
        )
    err = exc_info.value
    assert err.code == "VERIFIER_ENV_UNAVAILABLE"
    assert err.phase == "verifier_env"
    assert err.details.get("bootstrap_stage") == expected
    assert "secret-should-not-appear" not in str(err.details)


def test_verifier_script_82_uv_failure_reports_stage_without_raw_output(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo,
        check=True,
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname="verifier-probe"\nversion="0.1.0"\n'
        '[project.optional-dependencies]\ndev=[]\n',
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo, text=True, capture_output=True, check=True,
    ).stdout.strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        '#!/bin/sh\necho "Authorization: Bearer secret-uv-token" >&2\nexit 7\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    script = build_candidate_verifier_script(
        staging_root=repo,
        expected_sha=sha,
        required_checks=["true"],
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        ["sh"],
        input=script, text=True, capture_output=True, check=False,
        timeout=30, env=env,
    )
    assert result.returncode == 82
    assert result.stdout.strip() == "MCP_VERIFY_ENV_STAGE=uv_sync"
    assert "secret-uv-token" not in result.stdout + result.stderr


def test_required_check_failure_exposes_check_name_and_sanitized_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        rc = 83 if len(argv) > 1 and argv[1] == "run" else 0
        return subprocess.CompletedProcess(
            argv,
            rc,
            stdout=(
                "MCP_VERIFY_EXIT=1\n"
                "MCP_VERIFY_CHECK=1\n"
                "tests/test_a.py:12: in test_thing\n"
                "E   assert 1 == 2\n"
                "fatal: /tmp/secret-key.pem permission denied\n"
            ),
            stderr="",
        )

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="5" * 40,
            required_checks=["pytest -q", "ruff check ."],
            runner=runner,
        )

    err = exc_info.value
    assert err.code == "CANDIDATE_CHECK_FAILED"
    assert err.phase == "candidate_check"
    assert err.retryable is False
    assert err.details["failed_check"] == "ruff check ."
    assert err.details["check_index"] == 1
    assert err.details["phase"] == "candidate_check"
    assert err.details["exit_code"] == 83
    assert err.details["check_exit_code"] == 1
    assert err.details["mutation_occurred"] is False
    tail = err.details["output_tail"]
    assert "/tmp/secret-key.pem" not in tail
    assert "[PATH]" in tail
    assert "assert 1 == 2" in tail


def test_verifier_output_tail_redacts_paths_and_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        rc = 83 if len(argv) > 1 and argv[1] == "run" else 0
        return subprocess.CompletedProcess(
            argv,
            rc,
            stdout=(
                "MCP_VERIFY_EXIT=1\n"
                "MCP_VERIFY_CHECK=0\n"
                "Authorization: Basic dXNlcjpzZWNyZXQ=\n"
                "Token: ghp_topsecretvalue\n"
                "/media/1TB/Python/gpt-browser-bridge/app/main.py:42\n"
            ),
            stderr="",
        )

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="5" * 40,
            required_checks=["pytest -q", "ruff check ."],
            runner=runner,
        )

    tail = exc_info.value.details["output_tail"]
    assert "dXNlcjpzZWNyZXQ=" not in tail
    assert "ghp_topsecretvalue" not in tail
    assert "[REDACTED]" in tail
    assert "/media/1TB" not in tail
    assert "[PATH]" in tail


def test_verifier_source_must_stay_under_candidate_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(CandidateVerificationError, match="escapes candidate root") as exc_info:
        verify_candidate_via_docker(
            staging_root=outside,
            expected_sha="6" * 40,
            required_checks=[],
            runner=lambda *_args, **_kwargs: None,
        )
    err = exc_info.value
    assert err.code == "CANDIDATE_VOLUME_SUBPATH_INVALID"
    assert err.phase == "source_resolution"
    assert err.details["mutation_occurred"] is False


def test_workspace_materializer_routes_registered_source_through_bundle_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
    (source / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=source, check=True)
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    original_materialize = candidate_verifier_module.materialize_registered_commit_bundle
    captured: list[dict[str, Any]] = []

    def recording_materialize(**kwargs: Any) -> None:
        captured.append(dict(kwargs))
        original_materialize(**kwargs)

    monkeypatch.setattr(
        candidate_verifier_module,
        "materialize_registered_commit_bundle",
        recording_materialize,
    )

    with candidate_verifier_module._materialize_workspace_source(source, expected_sha) as staging:
        assert len(captured) == 1
        call = captured[0]
        assert call["source_root"] == source.resolve()
        assert call["expected_sha"] == expected_sha
        assert call["destination"] == staging
        env = call["base_env"]
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert sorted(path.name for path in staging.iterdir()) == ["source.bundle"]
        bundle = staging / "source.bundle"
        original_bundle = bundle.read_bytes()

        # Source changes cannot affect the self-contained snapshot. Run the
        # real verifier shell from that bundle, not from a host-side clone.
        (source / "file.txt").write_text("newer\n")
        subprocess.run(["git", "commit", "-qam", "newer"], cwd=source, check=True)
        script = build_candidate_verifier_script(
            staging_root=staging,
            expected_sha=expected_sha,
            required_checks=['test "$(cat file.txt)" = base && test "$(git rev-parse HEAD)" = ' + expected_sha],
            source_bundle=True,
        )
        script = script.replace("SOURCE=/candidate-src/source.bundle", f"SOURCE={shlex.quote(str(bundle))}", 1)
        result = subprocess.run(
            ["sh"], input=script, text=True, capture_output=True, check=False, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert sorted(path.name for path in staging.iterdir()) == ["source.bundle"]
        assert bundle.read_bytes() == original_bundle
        assert (source / "file.txt").read_text() == "newer\n"

        # A header-readable but corrupt pack must not reach checks.
        bundle.write_bytes(original_bundle[:-1] + bytes([original_bundle[-1] ^ 1]))
        failed = subprocess.run(
            ["sh"], input=script, text=True, capture_output=True, check=False, timeout=30,
        )
        assert failed.returncode == 81
        assert "MCP_CHECK_RECEIPT_V1:" not in failed.stdout
    assert staging.is_dir()
    assert bundle.exists()  # changed transport evidence is preserved


@pytest.mark.parametrize("layout", ["normal", "unknown", "replacement", "replaced_during_build"])
def test_workspace_materializer_avoids_host_object_database_clone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str,
) -> None:
    _configure(monkeypatch, tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
    (source / "file.txt").write_text("base\n")
    subprocess.run(["git", "add", "file.txt"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=source, check=True)
    expected_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    from examples.mcp_server import registered_source_clone

    phases = []
    real_run = registered_source_clone._run
    candidate_root = Path(os.environ["MCP_TASK_CANDIDATE_ROOT"])

    def recording_run(argv, **kwargs):
        phase = kwargs["phase"]
        phases.append(phase)
        result = real_run(argv, **kwargs)
        if layout == "replaced_during_build" and phase == "verify_bundle_head":
            staged = next((candidate_root / "verified-workspaces").glob("verified-workspace-*"))
            staged.rename(staged.with_name(staged.name + "-retained"))
            staged.mkdir()
            (staged / "foreign").write_text("preserve")
        return result

    monkeypatch.setattr(registered_source_clone, "_run", recording_run)
    if layout == "replaced_during_build":
        with pytest.raises(CandidateVerificationError) as error:
            with candidate_verifier_module._materialize_workspace_source(source, expected_sha):
                pytest.fail("changed destination admitted")
        assert error.value.details["materialization_phase"] == "validate_destination"
        assert len(list((candidate_root / "verified-workspaces").glob("*/foreign"))) == 1
        assert "clone_bundle" not in phases
        return

    with candidate_verifier_module._materialize_workspace_source(source, expected_sha) as staging:
        assert sorted(path.name for path in staging.iterdir()) == ["source.bundle"]
        assert subprocess.check_output(
            ["git", "bundle", "list-heads", str(staging / "source.bundle")], text=True,
        ).strip() == f"{expected_sha} refs/heads/source"
        assert "verify_self_contained_bundle" in phases
        assert "clone_bundle" not in phases
        if layout == "unknown":
            (staging / "foreign").write_text("preserve")
        elif layout == "replacement":
            retained = staging.with_name(staging.name + "-retained")
            staging.rename(retained)
            staging.mkdir()
            (staging / "foreign").write_text("preserve")
    if layout == "normal":
        assert not staging.exists()
    else:
        assert (staging / "foreign").read_text() == "preserve"
        if layout == "unknown":
            assert (staging / "source.bundle").is_file()
        else:
            assert (retained / "source.bundle").is_file()


@pytest.mark.parametrize("cleanup", [
    "removed", "absent", "unproven", "cancelled", "timeout_absent", "oserror_absent",
    "timeout_removed", "oserror_removed",
])
def test_workspace_verifier_materializes_external_workspace_under_candidate_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cleanup: str
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    candidate_root = staging.parents[3]
    repo = tmp_path / "outside-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), dict(kwargs)))
        if len(argv) > 1 and argv[1] == "run":
            if cleanup == "cancelled":
                raise asyncio.CancelledError
            if cleanup.startswith("timeout_"):
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if cleanup.startswith("oserror_"):
                raise OSError("private diagnostic")
            return subprocess.CompletedProcess(
                argv, 0, _stdout_from_script(kwargs["input"]), ""
            )
        if argv[1] == "rm" and cleanup not in {"removed", "timeout_removed", "oserror_removed"}:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[1] == "ps" and cleanup in {"unproven", "cancelled"}:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    args = dict(
        workspace_root=repo, expected_sha=expected_sha, required_checks=["true"], runner=runner,
    )
    if cleanup == "unproven" or cleanup.endswith("_absent"):
        with pytest.raises(CandidateVerificationError) as caught:
            verify_workspace_via_docker(**args)
        assert caught.value.details["cleanup_observation"] == "unproven"
        assert caught.value.retryable is False
        if cleanup.endswith("_absent"):
            assert caught.value.details["cleanup_inventory"] == "absent"
            assert caught.value.code == (
                "VERIFIER_BOOTSTRAP_FAILED" if cleanup.startswith("timeout_") else "VERIFIER_ENV_UNAVAILABLE"
            )
    elif cleanup in {"timeout_removed", "oserror_removed"}:
        with pytest.raises(CandidateVerificationError) as caught:
            verify_workspace_via_docker(**args)
        assert caught.value.retryable is True
        assert "cleanup_observation" not in caught.value.details
    elif cleanup == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            verify_workspace_via_docker(**args)
    else:
        verify_workspace_via_docker(**args)

    run_calls = [call for call in calls if len(call[0]) > 1 and call[0][1] == "run"]
    assert len(run_calls) == 1
    argv, kwargs = run_calls[0]
    joined = " ".join(argv)
    assert "volume-subpath=verified-workspaces/verified-workspace-" in joined
    assert str(repo) not in joined
    assert str(repo) not in kwargs["input"]
    assert "SOURCE=/candidate-src/source.bundle" in kwargs["input"]
    remaining = list((candidate_root / "verified-workspaces").iterdir())
    if cleanup in {"unproven", "cancelled", "timeout_absent", "oserror_absent"}:
        retained, = remaining
        assert list(retained.iterdir()) == [retained / "source.bundle"]
        assert subprocess.check_output(
            ["git", "bundle", "list-heads", str(retained / "source.bundle")], text=True,
        ).strip() == f"{expected_sha} refs/heads/source"
    else:
        assert remaining == []


def test_empty_check_contract_skips_dependency_bootstrap() -> None:
    script = build_candidate_verifier_script(
        staging_root=Path("/var/lib/mcp-candidates/repo"),
        expected_sha="7" * 40,
        required_checks=[],
    )
    assert "CHECKS_PRESENT=0" in script
    assert 'if [ "$CHECKS_PRESENT" = "1" ]' in script


def test_nonempty_check_contract_enables_dependency_bootstrap() -> None:
    script = build_candidate_verifier_script(
        staging_root=Path("/var/lib/mcp-candidates/repo"),
        expected_sha="8" * 40,
        required_checks=["pytest -q"],
    )
    assert "CHECKS_PRESENT=1" in script


def test_signal_terminates_verifier_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()

    script = build_candidate_verifier_script(
        staging_root=repo,
        expected_sha=sha,
        required_checks=['kill -TERM "$PPID"; exit 0'],
    )
    script = script.replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    result = subprocess.run(
        ["sh"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 85


def test_two_check_success_returns_structured_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    receipt = verify_candidate_via_docker(
        staging_root=staging,
        expected_sha="9" * 40,
        required_checks=["true", "git status"],
        runner=_success_runner,
    )
    assert receipt["expected_sha"] == "9" * 40
    assert receipt["verifier_image"] == _image_ref()
    assert receipt["check_count"] == 2
    checks = receipt["checks"]
    assert len(checks) == 2
    assert [check["check_index"] for check in checks] == [0, 1]
    assert checks[0]["command"] == "true"
    assert checks[1]["command"] == "git status"
    assert checks[0]["cwd"] == "."
    assert checks[0]["exit_code"] == 0
    assert checks[0]["duration_ms"] >= 0
    assert re.fullmatch(r"[0-9a-f]{64}", checks[0]["command_sha256"])
    assert re.fullmatch(r"[0-9a-f]{64}", checks[0]["before_status_sha256"])
    assert re.fullmatch(r"[0-9a-f]{64}", checks[0]["after_status_sha256"])
    assert checks[0]["before_status_bytes"] == 32
    assert checks[0]["mutation_changed"] is False
    assert checks[0]["verifier_image"] == _image_ref()
    assert checks[0]["primary_tool"]["kind"] in ("builtin", "external")


def test_failure_after_success_includes_check_evidence_and_failed_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    commands = ["pytest -q", "ruff check ."]

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            stdout = (
                _receipt_line(run_id, image, 0, commands[0], stdout_tail="collected 10 items")
                + "\n"
                + _receipt_line(
                    run_id,
                    image,
                    1,
                    commands[1],
                    exit_code=1,
                    stderr_tail="W291: line too long\nE   assert 1 == 2\n",
                )
                + "\n"
                + "MCP_VERIFY_EXIT=1\nMCP_VERIFY_CHECK=1\n"
            )
            return subprocess.CompletedProcess(argv, 83, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="a" * 40,
            required_checks=commands,
            runner=runner,
        )

    err = exc_info.value
    assert err.code == "CANDIDATE_CHECK_FAILED"
    assert err.phase == "candidate_check"
    assert err.details["exit_code"] == 83
    assert err.details["check_index"] == 1
    assert err.details["failed_check"] == "ruff check ."
    assert err.details["check_exit_code"] == 1
    evidence = err.details["check_evidence"]
    assert [item["check_index"] for item in evidence] == [0, 1]
    assert evidence[0]["exit_code"] == 0
    failed_receipt = err.details["failed_receipt"]
    assert failed_receipt["check_index"] == 1
    assert failed_receipt["exit_code"] == 1
    assert "E   assert 1 == 2" in failed_receipt["stderr_tail"]
    assert "assert 1 == 2" in err.details["output_tail"]


@pytest.mark.parametrize("missing_check", ["pytest -q", "ruff check .", "mypy app/evaluation.py"])
def test_missing_primary_executable_has_typed_verifier_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_check: str
) -> None:
    """Real #882 consumer failure: shell exit 127 is not a source test failure."""
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            stdout = (
                _receipt_line(
                    run_id, _image_ref(), 0, missing_check,
                    exit_code=127,
                    primary_tool={"kind": "unresolved", "reason": "not_found_on_trusted_path"},
                    stderr_tail="/bin/sh: command not found",
                )
                + "\nMCP_VERIFY_EXIT=127\nMCP_VERIFY_CHECK=0\n"
            )
            return subprocess.CompletedProcess(argv, 83, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as caught:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="ee" * 20,
            required_checks=[missing_check],
            runner=runner,
        )
    err = caught.value
    assert err.code == "VERIFIER_TOOL_UNAVAILABLE"
    assert err.phase == "verifier_env"
    assert err.retryable is False
    assert err.details["mutation_occurred"] is False
    assert err.details["check_index"] == 0
    assert err.details["check_exit_code"] == 127
    assert err.details["execution_plane"] == "isolated_candidate_verifier"
    assert err.details["provenance_reason"] == "not_found_on_trusted_path"
    assert err.details["failed_receipt"]["primary_tool"] == {
        "kind": "unresolved", "reason": "not_found_on_trusted_path",
    }


@pytest.mark.parametrize("module", ["pytest", "ruff", "mypy"])
def test_real_verifier_python_module_missing_is_environment_failure(
    tmp_path: Path, module: str,
) -> None:
    """An existing interpreter without its check module is not a code failure."""
    import venv

    empty_env = tmp_path / "empty-env"
    venv.EnvBuilder(with_pip=False).create(empty_env)
    python = empty_env / "bin" / "python"
    command = f"{python} -m {module} --version"
    run_id = "8824" * 8
    image = "registry.invalid/ssh-gateway-sshd:deadbeef"
    rc, stdout, _ = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image,
    )
    assert rc == 83
    err = candidate_verifier_module._structured_verifier_failure(
        rc, [command], stdout, "", run_id=run_id, verifier_image=image,
    )
    assert err.details["check_exit_code"] == 1
    assert err.details["failed_receipt"]["primary_tool"]["kind"] == "external"
    assert err.code == "VERIFIER_TOOL_UNAVAILABLE"
    assert err.phase == "verifier_env"
    assert err.retryable is False
    assert err.details["mutation_occurred"] is False
    assert err.details["execution_plane"] == "isolated_candidate_verifier"
    assert err.details["provenance_reason"] == "python_module_missing"
    assert err.details["missing_module"] == module


@pytest.mark.parametrize(
    ("command", "stderr", "stdout", "exit_code", "primary_name", "bound"),
    [
        ("python -m pytest -q", "/usr/bin/python: No module named other", "", 1, "python", True),
        ("python -m pytest -q", "/opt/other/python: No module named pytest", "", 1, "python", True),
        ("python -m pytest -q", "Traceback:\nModuleNotFoundError: No module named pytest", "", 1, "python", True),
        ("python -m pytest -q", "/usr/bin/python: No module named pytest", "collected 1 item", 1, "python", True),
        ("python -m pytest -q", "/usr/bin/python: No module named pytest", "", 2, "python", True),
        ("python -m pytest -q && true", "/usr/bin/python: No module named pytest", "", 1, "python", True),
        ("python -m pytest -q", "/usr/bin/python: No module named pytest", "", 1, "other", True),
        ("python -m pytest -q", "/usr/bin/python: No module named pytest", "", 1, "python", False),
    ],
)
def test_missing_python_module_diagnostic_requires_bound_direct_invocation(
    command: str, stderr: str, stdout: str, exit_code: int, primary_name: str, bound: bool,
) -> None:
    run_id = "8825" * 8
    image = "registry.invalid/ssh-gateway-sshd:deadbeef"
    frame = _receipt_line(
        run_id if bound else "0" * 32, image, 0, command,
        exit_code=exit_code,
        stdout_tail=stdout,
        stderr_tail=stderr,
        primary_tool=_primary_tool_for(primary_name),
        extra={"missing_python_check_module": "pytest"},
    )
    err = candidate_verifier_module._structured_verifier_failure(
        83, [command],
        frame + f"\nMCP_VERIFY_EXIT={exit_code}\nMCP_VERIFY_CHECK=0\n",
        "", run_id=run_id, verifier_image=image,
    )
    assert err.code == "CANDIDATE_CHECK_FAILED"
    assert err.details["mutation_occurred"] is False
    assert "missing_module" not in err.details


_STATIC_SYSTEMD_CHECK = (
    "systemd-analyze --generators=no --man=no --recursive-errors=no verify "
    "tests/fixtures/ci-buildkit-arming-witness.timer "
    "tests/fixtures/ci-buildkit-arming-witness.service"
)


def test_missing_static_systemd_tool_stops_before_checkout_and_prior_checks(tmp_path: Path):
    # No git, uv, python, systemd-analyze or even mktemp on this image PATH.
    # A missing fixed OS tool must be classified before touching source.
    run_id = "8826" * 8
    image = "registry.invalid/ssh-gateway-sshd@sha256:" + "a" * 64
    marker = tmp_path / "prior-check-ran"
    commands = [f"printf ran > {shlex.quote(str(marker))}", _STATIC_SYSTEMD_CHECK]
    script = build_candidate_verifier_script(
        staging_root=tmp_path / "nonexistent-source",
        expected_sha="a" * 40, required_checks=commands,
        run_id=run_id, verifier_image=image,
    )
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    result = subprocess.run(
        ["/bin/sh"], input=script, text=True, capture_output=True,
        env={**os.environ, "PATH": str(empty_path)}, timeout=10, check=False,
    )
    assert result.returncode == 87, result
    assert not marker.exists()
    err = candidate_verifier_module._structured_verifier_failure(
        result.returncode, commands, result.stdout, result.stderr,
        run_id=run_id, verifier_image=image,
    )
    assert err.code == "VERIFIER_TOOL_UNAVAILABLE"
    assert err.phase == "verifier_env"
    assert not err.retryable
    assert err.details["check_index"] == 1
    assert err.details["failed_check"] == _STATIC_SYSTEMD_CHECK
    assert err.details["missing_tool"] == "systemd-analyze"
    assert err.details["checks_executed"] == 0
    assert err.details["dependency_bootstrap_started"] is False
    assert err.details["mutation_occurred"] is False
    assert "failed_receipt" not in err.details
    for bad_stdout, bad_run, bad_image in [
        ("", run_id, image),
        (result.stdout * 2, run_id, image),
        (result.stdout, "b" * 32, image),
        (result.stdout, run_id, image + "-other"),
    ]:
        invalid = candidate_verifier_module._structured_verifier_failure(
            87, commands, bad_stdout, "", run_id=bad_run, verifier_image=bad_image,
        )
        assert invalid.code == "VERIFIER_EVIDENCE_UNAVAILABLE"


@pytest.mark.parametrize("command", [
    "systemd-analyze --generators=no --man=no --recursive-errors=no verify tests/unit.timer",
    _STATIC_SYSTEMD_CHECK,
])
def test_static_systemd_check_uses_image_tool_with_normal_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str,
):
    bin_dir = tmp_path / "image-bin"
    bin_dir.mkdir()
    executable = bin_dir / "systemd-analyze"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = --version ]; then printf 'systemd 257\\n'; exit 0; fi\n"
        "test \"$1\" = --generators=no && test \"$2\" = --man=no && "
        "test \"$3\" = --recursive-errors=no && test \"$4\" = verify\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + ":" + os.environ["PATH"])
    run_id = "8827" * 8
    image = "registry.invalid/ssh-gateway-sshd@sha256:" + "b" * 64
    rc, stdout, _ = _run_verifier_script_locally(
        tmp_path, ["true", command], run_id=run_id, verifier_image=image,
    )
    assert rc == 0, stdout
    receipts = candidate_verifier_module._parse_check_receipts(
        stdout, run_id=run_id, verifier_image=image, required_checks=["true", command],
    )
    tool = receipts[1]["primary_tool"]
    assert tool["kind"] == "external"
    assert tool["name"] == "systemd-analyze"
    assert tool["sha256"] == hashlib.sha256(executable.read_bytes()).hexdigest()
    assert tool["version"] == "systemd 257"


def test_static_systemd_check_cannot_be_shadowed_by_candidate_venv(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname="verifier-probe"\nversion="0.1.0"\n'
        '[project.optional-dependencies]\ndev=[]\n'
    )
    (repo / "uv.lock").write_text("version = 1\n")
    (repo / ".gitignore").write_text(".venv/\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    image_bin = tmp_path / "image-bin"
    image_bin.mkdir()
    systemd = image_bin / "systemd-analyze"
    systemd.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'systemd 257'; fi\nexit 0\n")
    systemd.chmod(0o755)
    shadow_marker = tmp_path / "shadow-executed"
    fake_uv = image_bin / "uv"
    fake_uv.write_text(
        '#!/bin/sh\nmkdir -p .venv/bin\n'
        'printf "#!/bin/sh\\nexit 0\\n" > .venv/bin/project-probe\n'
        f'printf "%s\\n" {shlex.quote("#!/bin/sh")} '
        f'{shlex.quote("touch " + shlex.quote(str(shadow_marker)))} '
        "'exit 1' > .venv/bin/systemd-analyze\n"
        'chmod +x .venv/bin/project-probe .venv/bin/systemd-analyze\n'
    )
    fake_uv.chmod(0o755)
    checks = ["project-probe", _STATIC_SYSTEMD_CHECK, "project-probe"]
    run_id = "8828" * 8
    # Deliberately use the ordinary dependency-bootstrap path, not an overlay.
    image = "registry.invalid/ssh-gateway-sshd:test"
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=checks,
        run_id=run_id, verifier_image=image,
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    result = subprocess.run(
        ["/bin/sh"], input=script, text=True, capture_output=True,
        env={**os.environ, "PATH": str(image_bin) + ":" + os.environ["PATH"]},
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not shadow_marker.exists()
    receipts = candidate_verifier_module._parse_check_receipts(
        result.stdout, run_id=run_id, verifier_image=image, required_checks=checks,
    )
    assert [receipt["exit_code"] for receipt in receipts] == [0, 0, 0]
    assert receipts[1]["primary_tool"]["sha256"] == hashlib.sha256(systemd.read_bytes()).hexdigest()
    assert receipts[1]["primary_tool"]["version"] == "systemd 257"
    assert receipts[0]["primary_tool"]["sha256"] == receipts[2]["primary_tool"]["sha256"]


@pytest.mark.parametrize("command", [
    _STATIC_SYSTEMD_CHECK + " && true",
    _STATIC_SYSTEMD_CHECK + "\ntrue",
    _STATIC_SYSTEMD_CHECK + " --root=/",
    _STATIC_SYSTEMD_CHECK + " ../outside.service",
    _STATIC_SYSTEMD_CHECK + " /etc/systemd/system/a.service",
    "echo systemd-analyze",
    "systemd-analyze verify tests/example.timer",
    "systemd-analyze --generators=no --man=no --recursive-errors=no verify tests/*.timer",
])
def test_static_systemd_preflight_does_not_reinterpret_shell_or_other_contracts(command: str):
    script = build_candidate_verifier_script(
        staging_root=Path("/not-used"), expected_sha="a" * 40, required_checks=[command],
    )
    assert "MCP_VERIFY_TOOL_PREFLIGHT_V1:" not in script


def test_real_verifier_script_missing_executable_reports_environment_plane(tmp_path: Path) -> None:
    """Exercise actual POSIX shell and verifier-owned frame, not a mocked receipt."""
    command = "mcp-verifier-nonexistent-executable-882 --version"
    run_id = "8821" * 8
    image = "registry.invalid/ssh-gateway-sshd:deadbeef"
    rc, stdout, _source_head = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image
    )
    assert rc == 83
    err = candidate_verifier_module._structured_verifier_failure(
        rc, [command], stdout, "", run_id=run_id, verifier_image=image
    )
    assert err.code == "VERIFIER_TOOL_UNAVAILABLE"
    assert err.details["check_exit_code"] == 127
    assert err.details["failed_receipt"]["primary_tool"] == {
        "kind": "unresolved", "reason": "not_found_on_trusted_path",
    }
    assert err.details["mutation_occurred"] is False


@pytest.mark.parametrize("prior_checks", [[], ["true"]])
def test_real_verifier_failure_prefix_preserves_missing_tool_evidence(
    tmp_path: Path, prior_checks: list[str]
) -> None:
    command = "mcp-verifier-nonexistent-executable-882 --version"
    commands = [*prior_checks, command, "true"]
    run_id = "8822" * 8
    image = "registry.invalid/ssh-gateway-sshd:deadbeef"
    rc, stdout, _source_head = _run_verifier_script_locally(
        tmp_path, commands, run_id=run_id, verifier_image=image
    )
    assert rc == 83
    err = candidate_verifier_module._structured_verifier_failure(
        rc, commands, stdout, "", run_id=run_id, verifier_image=image
    )
    assert err.code == "VERIFIER_TOOL_UNAVAILABLE"
    assert err.details["check_index"] == len(prior_checks)
    assert err.details["failed_receipt"]["exit_code"] == 127
    assert len(err.details["check_evidence"]) == len(prior_checks) + 1
    assert err.details["mutation_occurred"] is False


@pytest.mark.parametrize("invalid", ["wrong_marker", "duplicate_marker", "success_only", "after_failure"])
def test_failed_prefix_rejects_inconsistent_receipt_evidence(invalid: str) -> None:
    commands = ["true", "missing --version", "true"]
    run_id = "8823" * 8
    image = "registry.invalid/ssh-gateway-sshd:deadbeef"
    first = _receipt_line(run_id, image, 0, commands[0])
    failed = _receipt_line(
        run_id, image, 1, commands[1], exit_code=127,
        primary_tool={"kind": "unresolved", "reason": "not_found_on_trusted_path"},
    )
    frames = [first, failed]
    markers = "MCP_VERIFY_EXIT=127\nMCP_VERIFY_CHECK=1\n"
    if invalid == "wrong_marker":
        markers = "MCP_VERIFY_EXIT=127\nMCP_VERIFY_CHECK=0\n"
    elif invalid == "duplicate_marker":
        markers += "MCP_VERIFY_CHECK=1\n"
    elif invalid == "success_only":
        frames = [first]
    else:
        frames.append(_receipt_line(run_id, image, 2, commands[2]))
    err = candidate_verifier_module._structured_verifier_failure(
        83, commands, "\n".join(frames) + "\n" + markers, "",
        run_id=run_id, verifier_image=image,
    )
    assert err.code == "CANDIDATE_CHECK_FAILED"
    assert "failed_receipt" not in err.details
    assert "check_evidence" not in err.details


def test_existing_primary_tool_exit_127_remains_candidate_check_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exit 127 alone cannot prove the primary executable is unavailable."""
    staging = _configure(monkeypatch, tmp_path)
    cmd = "pytest -q"

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            stdout = (
                _receipt_line(run_id, _image_ref(), 0, cmd, exit_code=127)
                + "\nMCP_VERIFY_EXIT=127\nMCP_VERIFY_CHECK=0\n"
            )
            return subprocess.CompletedProcess(argv, 83, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as caught:
        verify_candidate_via_docker(
            staging_root=staging, expected_sha="ed" * 20,
            required_checks=[cmd], runner=runner,
        )
    assert caught.value.code == "CANDIDATE_CHECK_FAILED"
    assert caught.value.phase == "candidate_check"


def test_missing_tool_diagnostic_rejects_unverified_extra_provenance_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Untrusted command metadata must not leak into a trusted tool-unavailable error."""
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            stdout = (
                _receipt_line(
                    run_id, _image_ref(), 0, "pytest -q", exit_code=127,
                    primary_tool={
                        "kind": "unresolved",
                        "reason": "not_found_on_trusted_path",
                        "secret": "private-verifier-token",
                    },
                )
                + "\nMCP_VERIFY_EXIT=127\nMCP_VERIFY_CHECK=0\n"
            )
            return subprocess.CompletedProcess(argv, 83, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as caught:
        verify_candidate_via_docker(
            staging_root=staging, expected_sha="ec" * 20,
            required_checks=["pytest -q"], runner=runner,
        )
    assert caught.value.code != "VERIFIER_TOOL_UNAVAILABLE"
    assert "private-verifier-token" not in str(caught.value.details)


def test_malicious_fake_frame_in_stdout_cannot_spoof_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            real = "".join(
                _receipt_line(run_id, image, index, command) + "\n"
                for index, command in enumerate(["pytest -q", "ruff check ."])
            )
            fake = _receipt_line("0" * 32, image, 0, "pytest -q") + "\n"
            return subprocess.CompletedProcess(argv, 0, real + fake, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="b" * 40,
            required_checks=["pytest -q", "ruff check ."],
            runner=runner,
        )
    assert exc_info.value.code == "VERIFIER_RECEIPT_INVALID"


def test_fake_frame_inside_check_output_tail_is_not_parsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            spoof = (
                "MCP_CHECK_RECEIPT_V1:not-a-real-frame\n"
                "job output line two\n"
            )
            line = _receipt_line(run_id, image, 0, "pytest -q", stdout_tail=spoof)
            return subprocess.CompletedProcess(argv, 0, line + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(
        staging_root=staging,
        expected_sha="c" * 40,
        required_checks=["pytest -q"],
        runner=runner,
    )
    assert receipt["check_count"] == 1
    tail = receipt["checks"][0]["stdout_tail"]
    assert "MCP_CHECK_RECEIPT_V1:" in tail
    assert "not-a-real-frame" in tail
    assert "job output line two" in tail


def test_success_receipt_redacts_authorization_tokens_and_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            line = _receipt_line(
                run_id,
                image,
                0,
                "pytest -q",
                stdout_tail=(
                    "Authorization: Basic dXNlcjpzZWNyZXQ=\n"
                    "Token: ghp_topsecretvalue\n"
                    "tests passed\n"
                ),
                stderr_tail="/media/1TB/Python/gpt-browser-bridge/app/main.py:42\n",
            )
            return subprocess.CompletedProcess(argv, 0, line + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(
        staging_root=staging,
        expected_sha="d" * 40,
        required_checks=["pytest -q"],
        runner=runner,
    )
    stdout_tail = receipt["checks"][0]["stdout_tail"]
    stderr_tail = receipt["checks"][0]["stderr_tail"]
    assert "dXNlcjpzZWNyZXQ=" not in stdout_tail
    assert "ghp_topsecretvalue" not in stdout_tail
    assert "[REDACTED]" in stdout_tail
    assert "/media/1TB" not in stderr_tail
    assert "[PATH]" in stderr_tail


def test_quoted_and_newline_commands_round_trip_in_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    commands = ["printf '%s\\n' 'x y'", "echo 'a\nb'"]

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            stdout = _stdout_from_script(kwargs["input"], commands=commands)
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(
        staging_root=staging,
        expected_sha="e" * 40,
        required_checks=commands,
        runner=runner,
    )
    assert receipt["check_count"] == len(commands)
    for index, command in enumerate(commands):
        assert receipt["checks"][index]["command"] == command
    assert "a\nb" in receipt["checks"][1]["command"]


@pytest.mark.parametrize(
    "code",
    [
        "VERIFIER_EVIDENCE_UNAVAILABLE",
        "VERIFIER_RECEIPT_INVALID",
        "VERIFIER_PROVENANCE_UNRESOLVED",
        "VERIFIER_TOOL_UNAVAILABLE",
    ],
)
def test_all_verifier_receipt_failures_keep_typed_error_codes(code: str) -> None:
    from examples.mcp_server.tool_results import ERROR_CODES, tool_error

    assert code in ERROR_CODES
    error = tool_error(
        tool="gitea_push_verified_commit",
        code=code,
        message="verifier denied push before mutation",
        details={"phase": "receipt_validation", "mutation_occurred": False},
        source="gitea",
    )
    assert error["error"]["code"] == code
    assert error["error"]["details"]["mutation_occurred"] is False


def test_provenance_accepts_python_git_uv_and_shell_builtin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    commands = ["python3 -m pytest", "git status", "uv run pytest -q", "true"]
    tools = {
        "python3 -m pytest": {
            "kind": "external",
            "name": "python3",
            "basename": "python3",
            "path": "/usr/bin/python3",
            "sha256": "a" * 64,
            "version": "3.12.5",
        },
        "git status": {
            "kind": "external",
            "name": "git",
            "basename": "git",
            "path": "/usr/bin/git",
            "sha256": "b" * 64,
            "version": "2.43.0",
        },
        "uv run pytest -q": {
            "kind": "external",
            "name": "uv",
            "basename": "uv",
            "path": "/usr/local/bin/uv",
            "sha256": "c" * 64,
            "version": "0.5.11",
        },
        "true": {
            "kind": "builtin",
            "name": "true",
            "class": "builtin",
            "shell_path": "/bin/sh",
            "shell_sha256": "d" * 64,
            "shell_identity": "verifier-sh",
        },
    }

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            lines = [
                _receipt_line(run_id, image, index, command, primary_tool=tools[command])
                for index, command in enumerate(commands)
            ]
            return subprocess.CompletedProcess(
                argv, 0, "".join(line + "\n" for line in lines), ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    receipt = verify_candidate_via_docker(
        staging_root=staging,
        expected_sha="f" * 40,
        required_checks=commands,
        runner=runner,
    )
    for index, command in enumerate(commands):
        assert receipt["checks"][index]["primary_tool"] == tools[command]
        assert receipt["checks"][index]["exit_code"] == 0


def test_unresolved_provenance_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            unresolved = {"kind": "unresolved", "reason": "not_found_on_trusted_path"}
            line = _receipt_line(run_id, image, 0, "mystery-tool -q", primary_tool=unresolved)
            return subprocess.CompletedProcess(argv, 0, line + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="a0" * 20,
            required_checks=["mystery-tool -q"],
            runner=runner,
        )
    assert exc_info.value.code == "VERIFIER_PROVENANCE_UNRESOLVED"
    assert exc_info.value.phase == "receipt_validation"
    assert exc_info.value.details["check_index"] == 0
    assert exc_info.value.details["provenance_reason"] == "not_found_on_trusted_path"
    assert exc_info.value.details["mutation_occurred"] is False


@pytest.mark.parametrize(
    "variant", ["missing", "duplicate", "out_of_order", "wrong_command"]
)
def test_parser_rejects_missing_duplicate_out_of_order_wrong_command_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    variant: str,
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    commands = ["true", "pytest -q"]

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            if variant == "missing":
                stdout = ""
            elif variant == "duplicate":
                stdout = (
                    _receipt_line(run_id, image, 0, commands[0])
                    + "\n"
                    + _receipt_line(run_id, image, 0, commands[0])
                    + "\n"
                )
            elif variant == "out_of_order":
                stdout = (
                    _receipt_line(run_id, image, 1, commands[1])
                    + "\n"
                    + _receipt_line(run_id, image, 0, commands[0])
                    + "\n"
                )
            else:  # wrong_command
                stdout = _receipt_line(run_id, image, 0, "false") + "\n"
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="1f" * 20,
            required_checks=commands,
            runner=runner,
        )
    assert exc_info.value.code == "VERIFIER_RECEIPT_INVALID"


def test_mutation_digest_changes_when_check_creates_file(tmp_path: Path) -> None:
    run_id = "cafe" * 8
    image = "registry.invalid/verifier:test"
    returncode, stdout, _expected_sha = _run_verifier_script_locally(
        tmp_path,
        ["touch created.txt"],
        run_id=run_id,
        verifier_image=image,
    )
    assert returncode == 0
    checks = candidate_verifier_module._parse_check_receipts(
        stdout,
        run_id=run_id,
        verifier_image=image,
        required_checks=["touch created.txt"],
    )
    assert len(checks) == 1
    check = checks[0]
    assert check["command"] == "touch created.txt"
    assert check["exit_code"] == 0
    assert check["mutation_changed"] is True
    assert check["before_status_sha256"] != check["after_status_sha256"]
    assert check["after_status_entries"] == 1
    assert check["primary_tool"]["kind"] == "external"


@pytest.mark.parametrize(
    "command",
    [
        "git diff --check HEAD",
        "(git diff --check HEAD)",
        "( git diff --check HEAD )",
    ],
)
def test_parenthesized_successful_git_check_has_attested_primary_tool(
    tmp_path: Path, command: str,
) -> None:
    # A single subshell group is legitimate POSIX syntax. The old parser
    # treated '(git' (or '(') as a binary, denying successful checks.
    run_id = "cafebaef" * 4
    image = "registry.invalid/verifier:test"
    rc, stdout, _sha = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image,
    )
    assert rc == 0
    checks = candidate_verifier_module._parse_check_receipts(
        stdout, run_id=run_id, verifier_image=image, required_checks=[command],
    )
    assert len(checks) == 1
    tool = checks[0]["primary_tool"]
    assert tool["kind"] == "external"
    assert tool["name"] == "git"
    assert re.fullmatch(r"[0-9a-f]{64}", tool["sha256"])


def test_unresolved_reason_is_fixed_enum_without_secret_reflection() -> None:
    with pytest.raises(CandidateVerificationError) as exc:
        candidate_verifier_module._validated_provenance(
            {"kind": "unresolved", "reason": "secret=ghp_untrusted_value"},
            check_index=3,
        )
    assert exc.value.code == "VERIFIER_PROVENANCE_UNRESOLVED"
    assert exc.value.details["check_index"] == 3
    assert exc.value.details["provenance_reason"] == "unclassified"
    assert "ghp_untrusted_value" not in str(exc.value.details)


def test_parenthesized_unknown_primary_still_denied(
    tmp_path: Path,
) -> None:
    # The shell exits successfully via 'true', but the first tool is unknown.
    # A fallback to shell identity must NOT convert it into trusted evidence.
    run_id = "baaddead" * 4
    image = "registry.invalid/verifier:test"
    command = "(no-such-tool-with-fallback || true)"
    rc, stdout, _sha = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image,
    )
    assert rc == 0
    with pytest.raises(CandidateVerificationError) as exc:
        candidate_verifier_module._parse_check_receipts(
            stdout, run_id=run_id, verifier_image=image, required_checks=[command],
        )
    assert exc.value.code == "VERIFIER_PROVENANCE_UNRESOLVED"
    assert exc.value.details["mutation_occurred"] is False


def test_verifier_script_emits_real_builtin_provenance(tmp_path: Path) -> None:
    run_id = "beef" * 8
    image = "registry.invalid/verifier:test"
    returncode, stdout, _expected_sha = _run_verifier_script_locally(
        tmp_path,
        ["true"],
        run_id=run_id,
        verifier_image=image,
    )
    assert returncode == 0
    checks = candidate_verifier_module._parse_check_receipts(
        stdout,
        run_id=run_id,
        verifier_image=image,
        required_checks=["true"],
    )
    primary = checks[0]["primary_tool"]
    assert primary["kind"] == "builtin"
    assert primary["name"] == "true"
    assert re.fullmatch(r"[0-9a-f]{64}", primary["shell_sha256"])
    assert primary["shell_identity"] == "verifier-sh"


def test_verifier_receipt_records_versioned_python_interpreter(tmp_path: Path) -> None:
    """A real versioned interpreter must have the same provenance as python3."""
    import sys
    import venv

    env = tmp_path / "versioned-env"
    venv.EnvBuilder(with_pip=False).create(env)
    interpreter = env / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    assert interpreter.is_file()
    expected_version = subprocess.run(
        [str(interpreter), "--version"], check=True, text=True, capture_output=True,
    ).stdout.strip()
    command = f"{shlex.quote(str(interpreter))} --version"
    run_id = "8826" * 8
    image = "registry.invalid/verifier:test"
    rc, stdout, _ = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image,
    )
    assert rc == 0
    check = candidate_verifier_module._parse_check_receipts(
        stdout, run_id=run_id, verifier_image=image, required_checks=[command],
    )[0]
    primary = check["primary_tool"]
    assert primary["kind"] == "external"
    assert primary["basename"] == interpreter.name
    assert primary["sha256"] == hashlib.sha256(interpreter.read_bytes()).hexdigest()
    assert primary["version"] == expected_version
    assert check["stdout_tail"].strip() == expected_version


def test_verifier_receipt_does_not_report_failed_version_probe_as_version(
    tmp_path: Path,
) -> None:
    """Probe failure is not tool version evidence even when the check passes."""
    tool = tmp_path / "ruff"
    tool.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "probe failed" >&2; exit 1; fi\nexit 0\n',
        encoding="utf-8",
    )
    tool.chmod(0o755)
    command = f"{shlex.quote(str(tool))} check ."
    run_id = "8827" * 8
    image = "registry.invalid/verifier:test"
    rc, stdout, _ = _run_verifier_script_locally(
        tmp_path, [command], run_id=run_id, verifier_image=image,
    )
    assert rc == 0
    primary = candidate_verifier_module._parse_check_receipts(
        stdout, run_id=run_id, verifier_image=image, required_checks=[command],
    )[0]["primary_tool"]
    assert primary["kind"] == "external"
    assert primary["basename"] == "ruff"
    assert "version" not in primary


def test_total_evidence_is_bounded(tmp_path: Path) -> None:
    run_id = "dead" * 8
    image = "registry.invalid/verifier:test"
    noisy = (
        'i=0; while [ "$i" -lt 500 ]; do '
        'printf "line-%04d-%0400d\\n" "$i" "$i"; '
        "i=$((i + 1)); done"
    )
    returncode, stdout, _expected_sha = _run_verifier_script_locally(
        tmp_path,
        [noisy],
        run_id=run_id,
        verifier_image=image,
    )
    assert returncode == 0
    checks = candidate_verifier_module._parse_check_receipts(
        stdout,
        run_id=run_id,
        verifier_image=image,
        required_checks=[noisy],
    )
    frame_lines = [line for line in stdout.splitlines() if line.startswith("MCP_CHECK_RECEIPT_V1:")]
    assert len(frame_lines) == 1
    assert sum(len(line) for line in frame_lines) <= candidate_verifier_module._max_total_receipt_chars(1)
    assert len(checks[0]["stdout_tail"]) <= candidate_verifier_module._RECEIPT_TAIL_CHARS
    assert len(checks[0]["stderr_tail"]) <= candidate_verifier_module._RECEIPT_TAIL_CHARS


def test_oversized_fake_frame_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "run":
            run_id = _run_id_from_script(kwargs["input"])
            image = _image_ref()
            huge = "x" * 20_000
            line = _receipt_line(run_id, image, 0, "pytest -q", stdout_tail=huge)
            return subprocess.CompletedProcess(argv, 0, line + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CandidateVerificationError) as exc_info:
        verify_candidate_via_docker(
            staging_root=staging,
            expected_sha="ab" * 20,
            required_checks=["pytest -q"],
            runner=runner,
        )
    assert exc_info.value.code == "VERIFIER_RECEIPT_INVALID"


def test_workspace_verifier_forwards_receipt_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staging = _configure(monkeypatch, tmp_path)
    receipt = verify_workspace_via_docker(
        workspace_root=staging,
        expected_sha="1b" * 20,
        required_checks=["true"],
        runner=_success_runner,
    )
    assert receipt["expected_sha"] == "1b" * 20
    assert receipt["verifier_image"] == _image_ref()
    assert receipt["check_count"] == 1
    assert receipt["checks"][0]["command"] == "true"


@pytest.mark.parametrize(("marker", "expected"), [
    ("requirements-dev.txt:resolution", ("requirements-dev.txt", "resolution")),
    ("requirements.txt:build", ("requirements.txt", "build")),
    ("requirements-test.txt:download", ("requirements-test.txt", "download")),
    ("requirements.txt:install", ("requirements.txt", "install")),
    ("requirements.txt:unknown", ("requirements.txt", "unknown")),
    ("requirements.txt:raw-secret", None),
    ("../private.txt:build", None),
    ("requirements.txt:build\nMCP_VERIFY_REQUIREMENTS_FAILURE=requirements.txt:resolution", None),
    ("requirements.txt:build\nMCP_VERIFY_REQUIREMENTS_FAILURE=invalid", None),
])
def test_requirements_failure_details_are_fixed_enum_only(marker, expected):
    err = candidate_verifier_module._structured_verifier_failure(
        82, ["true"],
        "MCP_VERIFY_ENV_STAGE=requirements_sync\nMCP_VERIFY_REQUIREMENTS_FAILURE=" + marker + "\n",
        "arbitrary private diagnostic that is not a recognizable credential\n",
    )
    assert err.code == "VERIFIER_ENV_UNAVAILABLE"
    assert err.details["bootstrap_stage"] == "requirements_sync"
    assert err.details["mutation_occurred"] is False
    assert "output_tail" not in err.details
    if expected is None:
        assert "requirements_file" not in err.details
        assert "bootstrap_failure_class" not in err.details
    else:
        assert (err.details["requirements_file"], err.details["bootstrap_failure_class"]) == expected


def test_requirements_marker_does_not_apply_to_other_bootstrap_stage():
    err = candidate_verifier_module._structured_verifier_failure(
        82, ["true"],
        "MCP_VERIFY_ENV_STAGE=uv_sync\nMCP_VERIFY_REQUIREMENTS_FAILURE=requirements.txt:build\n",
        "private diagnostic",
    )
    assert err.details["bootstrap_stage"] == "uv_sync"
    assert "bootstrap_failure_class" not in err.details
    assert "requirements_file" not in err.details
    assert "output_tail" not in err.details


@pytest.mark.parametrize(("diagnostic", "expected"), [
    ("  × No solution found when resolving dependencies:", "resolution"),
    ("error: Failed to build package", "build"),
    ("  × Failed to download package", "download"),
    ("error: Failed to install package", "install"),
    ("build log says error: Failed to build package", "unknown"),
    ("error: Failed to build package\nerror: Failed to download package", "unknown"),
    ("arbitrary install error", "unknown"),
])
def test_requirements_bootstrap_reports_bounded_class_without_raw_diagnostics(
    tmp_path: Path, diagnostic: str, expected: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "requirements-dev.txt").write_text("pytest\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = venv ]; then\n'
        '  for last do :; done\n'
        '  mkdir -p "$last/bin"\n'
        '  ln -s "$(command -v python3)" "$last/bin/python3"\n'
        '  exit 0\n'
        'fi\n'
        'printf "%s" "private-package-identity" >&2\n'
        'printf "%09000d\\n" 0 >&2\n'
        f'printf "%s\\n" {shlex.quote(diagnostic)} >&2\n'
        'printf "%s\\n" "MCP_VERIFY_ENV_STAGE=spoof" >&2\n'
        'exit 7\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=["false"],
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        ["sh"], input=script, text=True, capture_output=True, timeout=30, env=env,
    )
    assert result.returncode == 82
    assert result.stdout.splitlines() == [
        f"MCP_VERIFY_REQUIREMENTS_FAILURE=requirements-dev.txt:{expected}",
        "MCP_VERIFY_ENV_STAGE=requirements_sync",
    ]
    assert result.stderr == ""
    assert subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"], text=True,
    ) == ""


@pytest.mark.parametrize("mode", ["success", "requirements_only", "install_failure", "symlink", "locked"])
def test_root_requirements_bootstrap_in_disposable_verifier(tmp_path: Path, mode: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    if mode != "requirements_only":
        (repo / "pyproject.toml").write_text('[project]\nname="requirements-probe"\nversion="0.1"\n')
    (repo / "requirements.txt").write_text("pytest==9.1.1\n")
    (repo / "requirements-dev.txt").write_text("ruff==0.11.9\n")
    if mode == "symlink":
        (repo / "requirements-dev.txt").unlink()
        (repo / "requirements-dev.txt").symlink_to("requirements.txt")
    if mode == "locked":
        (repo / "uv.lock").write_text("version = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "uv-calls"
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
        'if [ "$1" = venv ]; then\n'
        '  for last do :; done\n'
        '  mkdir -p "$last/bin"\n'
        '  ln -s "$(command -v python3)" "$last/bin/python3"\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$1 $2" = "pip install" ]; then\n'
        + ('  echo "Authorization: Bearer private-install-secret" >&2; exit 7\n'
           if mode == "install_failure" else
           '  test "$3" = --python || exit 9\n'
           '  target=$(dirname "$4")\n'
           '  printf "#!/bin/sh\\nexit 0\\n" > "$target/requirements-probe"\n'
           '  chmod +x "$target/requirements-probe"\n'
           '  exit 0\n')
        + 'fi\nexit 9\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    check = "true" if mode == "locked" else "requirements-probe"
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=[check],
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        ["sh"], input=script, text=True, capture_output=True, timeout=30, env=env,
    )
    assert "private-install-secret" not in result.stdout + result.stderr
    if mode in {"success", "requirements_only"}:
        assert result.returncode == 0, result.stdout + result.stderr
        invocations = calls.read_text().splitlines()
        assert len(invocations) == 3
        assert invocations[0].startswith("venv ")
        assert invocations[1].endswith("/requirements.txt")
        assert invocations[2].endswith("/requirements-dev.txt")
        assert "MCP_CHECK_RECEIPT_V1:" in result.stdout
    elif mode == "locked":
        assert result.returncode == 0
        assert not calls.exists()
    else:
        assert result.returncode == 82
        assert result.stdout.splitlines() == (
            ["MCP_VERIFY_REQUIREMENTS_FAILURE=requirements.txt:unknown",
             "MCP_VERIFY_ENV_STAGE=requirements_sync"]
            if mode == "install_failure"
            else ["MCP_VERIFY_ENV_STAGE=requirements_invalid"]
        )
        if mode == "symlink":
            assert not calls.exists()
    assert subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"], text=True
    ) == ""