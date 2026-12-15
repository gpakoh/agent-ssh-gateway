"""Verify that isolated required checks use their bootstrapped project environment.

Regression for #866: "uv sync --frozen --extra dev" succeeded but "pytest" was
not found by the immediately following sh -c required check.  The command
being checked must be the same executable recorded in provenance.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from examples.mcp_server import candidate_verifier as verifier
from examples.mcp_server.candidate_verifier import build_candidate_verifier_script


def _committed_repo(tmp_path: Path, *, dev_extra: bool) -> tuple[Path, str]:
    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Verifier Test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True
    )
    if dev_extra:
        (repo / "pyproject.toml").write_text(
            '[project]\nname="venv-regression"\nversion="0.1.0"\n'
            '[project.optional-dependencies]\ndev=[]\n', encoding="utf-8"
        )
        (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    else:
        # A candidate-controlled directory must not become part of trusted
        # check PATH unless a project dependency bootstrap actually ran.
        probe = repo / ".venv" / "bin" / "mcp-venv-test-probe"
        probe.parent.mkdir(parents=True)
        probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        probe.chmod(0o755)
    (repo / "file.txt").write_text("safe\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "source"], cwd=repo, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo,
        check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, sha


def _run_script(
    repo: Path, sha: str, checks: list[str], *, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=checks,
        run_id="a" * 32, verifier_image="verifier-test-image"
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    return subprocess.run(
        ["sh"], input=script, text=True, capture_output=True,
        check=False, timeout=35, env=env
    )


def _check_receipt(stdout: str) -> dict[str, object]:
    encoded = next(
        line.removeprefix("MCP_CHECK_RECEIPT_V1:")
        for line in stdout.splitlines()
        if line.startswith("MCP_CHECK_RECEIPT_V1:")
    )
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def test_uv_synced_project_executable_runs_and_is_attested(tmp_path: Path) -> None:
    repo, sha = _committed_repo(tmp_path, dev_extra=True)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "sync" ] && [ "$2" = "--frozen" ] && '
        '[ "$3" = "--extra" ] && [ "$4" = "dev" ] || exit 90\n'
        'mkdir -p .venv/bin || exit 91\n'
        "cat > .venv/bin/mcp-venv-test-probe <<'PROBE'\n"
        "#!/bin/sh\n"
        '[ "$1" = "--smoke" ] || exit 92\n'
        'echo project-venv-ok\n'
        "PROBE\n"
        'chmod +x .venv/bin/mcp-venv-test-probe\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    completed = _run_script(
        repo, sha, ["mcp-venv-test-probe --smoke"], env=env
    )
    assert completed.returncode == 0, (
        completed.stdout[-1500:] + completed.stderr[-1500:]
    )
    receipt = _check_receipt(completed.stdout)
    assert receipt["exit_code"] == 0
    assert receipt["stdout_tail"].strip() == "project-venv-ok"
    tool = receipt["primary_tool"]
    assert tool["kind"] == "external"
    assert tool["name"] == "mcp-venv-test-probe"
    assert tool["path"].endswith("/repo/.venv/bin/mcp-venv-test-probe")
    assert len(tool["sha256"]) == 64


def test_unbootstrapped_candidate_venv_not_added_to_check_path(
    tmp_path: Path,
) -> None:
    repo, sha = _committed_repo(tmp_path, dev_extra=False)
    completed = _run_script(
        repo, sha, ["! command -v mcp-venv-test-probe"], env=dict(os.environ)
    )
    assert completed.returncode == 0, (
        completed.stdout[-1500:] + completed.stderr[-1500:]
    )
    assert _check_receipt(completed.stdout)["exit_code"] == 0


@pytest.mark.parametrize("status", [0, 3, 90, 91])
def test_wheelhouse_bootstrap_is_single_dispatch_and_fail_closed(tmp_path: Path, monkeypatch, status: int) -> None:
    repo, sha = _committed_repo(tmp_path, dev_extra=True)
    marker = tmp_path / "calls"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$1" >> {shlex.quote(str(marker))}\n'
        'if [ "$1" = sync ]; then mkdir -p .venv/bin; exit 0; fi\n'
        'printf "nosync=%s offline=%s nocache=%s\\n" "${UV_NO_SYNC:-}" "${UV_OFFLINE:-}" "${UV_NO_CACHE:-}"\n'
        'exit 0\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    helper = fake_bin / "bootstrap"
    helper.write_text(
        "#!/bin/sh\n"
        f'echo artifact >> {shlex.quote(str(marker))}\n'
        + ('mkdir -p "$1/.venv/bin"\n' if status in {0, 91} else "")
        + ('echo changed > "$1/file.txt"\n' if status == 91 else "")
        + f"exit {0 if status == 91 else status}\n",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    monkeypatch.setattr(verifier, "_WHEELHOUSE_HELPER", str(helper))
    monkeypatch.setattr(verifier, "_WHEELHOUSE_COMMAND", str(helper))
    image = "registry.invalid/verifier@sha256:" + "a" * 64
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha,
        required_checks=["uv run --extra dev pytest -q tests"],
        run_id="a" * 32, verifier_image=image,
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = dict(os.environ)
    for name in tuple(env):
        if name.startswith("UV_"):
            del env[name]
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(["sh"], input=script, text=True, capture_output=True,
                            check=False, timeout=35, env=env)
    if status == 0:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text().splitlines()[:2] == ["artifact", "run"]
        assert "nosync=1 offline=1 nocache=1" in _check_receipt(result.stdout)["stdout_tail"]
        assert "MCP_VERIFY_DEPENDENCY_BOOTSTRAP=wheelhouse" in result.stdout
    elif status == 3:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text().splitlines()[:3] == ["artifact", "sync", "run"]
        assert "nosync= offline= nocache=" in _check_receipt(result.stdout)["stdout_tail"]
        assert "MCP_VERIFY_DEPENDENCY_BOOTSTRAP=wheelhouse" not in result.stdout
    else:
        assert result.returncode == 82
        assert result.stdout.strip() == "MCP_VERIFY_ENV_STAGE=wheelhouse"
        assert marker.read_text().splitlines() == ["artifact"]


@pytest.mark.parametrize("command", ["uv run --extra dev pytest -q tests", "mypy app", "ruff check app"])
def test_wheelhouse_dispatch_requires_immutable_image_and_compatible_checks(command):
    digest = "registry.invalid/verifier@sha256:" + "a" * 64
    assert verifier._wheelhouse_checks_compatible(digest, [command])
    assert not verifier._wheelhouse_checks_compatible("registry.invalid/verifier:latest", [command])
    for unsafe in ("uv run --extra other pytest", "pytest; true", "uv run pytest", "pytest $(echo x)", "make test", "pytest --help\ntrue"):
        assert not verifier._wheelhouse_checks_compatible(digest, [command, unsafe])


@pytest.mark.parametrize("status,lint_rc", [(0, 0), (0, 1), (3, 0), (90, 0)])
def test_locked_ruff_candidate_skips_sync_only_on_admission(tmp_path, monkeypatch, status, lint_rc):
    repo, sha = _committed_repo(tmp_path, dev_extra=True)
    marker = tmp_path / "calls"
    image_bin = tmp_path / "image-bin"
    image_bin.mkdir()
    helper = image_bin / "admit"
    helper.write_text(
        "#!/bin/sh\n"
        f'echo "admit:$1" >> {shlex.quote(str(marker))}\n'
        '[ "$1" = "--dev-only" ] && [ -f "$2/uv.lock" ] || exit 90\n'
        f"exit {status}\n"
    )
    helper.chmod(0o755)
    ruff = image_bin / "ruff"
    ruff.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "--version" ] && { echo "ruff 0.16.1"; exit 0; }\n'
        f'echo lint >> {shlex.quote(str(marker))}\n'
        '[ ! -e .venv ] || exit 99\n'
        f"exit {lint_rc}\n"
    )
    ruff.chmod(0o755)
    fake_uv = image_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f'echo sync >> {shlex.quote(str(marker))}\n'
        '[ "$1" = sync ] || exit 91\n'
        'mkdir -p .venv/bin\n'
        'printf "#!/bin/sh\\nexit 0\\n" > .venv/bin/ruff\n'
        'chmod +x .venv/bin/ruff\n'
    )
    fake_uv.chmod(0o755)
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_HELPER", str(helper))
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_COMMAND", str(helper))
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_BIN_DIR", str(image_bin))
    monkeypatch.setattr(verifier, "_WHEELHOUSE_HELPER", str(tmp_path / "no-wheelhouse"))
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=["ruff check file.txt"],
        run_id="a" * 32, verifier_image="sha256:" + "a" * 64,
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = dict(os.environ)
    env["PATH"] = str(image_bin) + os.pathsep + env["PATH"]
    result = subprocess.run(["sh"], input=script, text=True, capture_output=True,
                            check=False, timeout=35, env=env)
    if status == 0:
        assert result.returncode == (83 if lint_rc else 0), result.stdout + result.stderr
        assert marker.read_text().splitlines() == ["admit:--dev-only", "lint"]
        assert "MCP_VERIFY_DEPENDENCY_BOOTSTRAP=locked_ruff" in result.stdout
        receipt = _check_receipt(result.stdout)
        assert receipt["command"] == "ruff check file.txt"
        assert receipt["exit_code"] == lint_rc
        assert receipt["primary_tool"]["path"] == str(ruff)
    elif status == 3:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text().splitlines() == ["admit:--dev-only", "sync"]
        assert _check_receipt(result.stdout)["primary_tool"]["path"].endswith("/.venv/bin/ruff")
    else:
        assert result.returncode == 82
        assert result.stdout.strip() == "MCP_VERIFY_ENV_STAGE=locked_ruff"
        assert marker.read_text().splitlines() == ["admit:--dev-only"]


@pytest.mark.parametrize("checks", [
    ["ruff check", "ruff check app tests"],
    ["ruff check ."],
])
def test_locked_ruff_candidate_admits_literal_lint_only(checks):
    assert verifier._locked_ruff_checks_compatible("sha256:" + "a" * 64, checks)


@pytest.mark.parametrize("checks", [
    [], ["ruff check --fix"], ["ruff check ../other"], ["ruff check /tmp"],
    ["ruff check app; true"], ["ruff check $(echo x)"], ["ruff check app\ntrue"],
    ["uv run --extra dev ruff check app"], ["ruff check app", "pytest tests"],
    ["ruff check app/../../other"],
])
def test_locked_ruff_candidate_refuses_other_checks(checks):
    assert not verifier._locked_ruff_checks_compatible("sha256:" + "a" * 64, checks)
    assert not verifier._locked_ruff_checks_compatible("verifier:latest", ["ruff check app"])


@pytest.mark.parametrize("command", [
    "pytest -q tests/test_build_info.py",
    "uv run --extra dev pytest -q -p no:cacheprovider tests/test_build_info.py tests/test_circuit_breaker.py",
    "mypy --no-incremental app/build_info.py app/circuit_breaker.py",
    "uv run --frozen --extra dev mypy app/circuit_breaker.py",
])
def test_private_overlay_initial_scope(command):
    image = "sha256:" + "a" * 64
    assert verifier._private_overlay_checks_compatible(image, [command])
    assert not verifier._private_overlay_checks_compatible("verifier:latest", [command])
    for other in ("pytest", "pytest tests", "pytest -q tests/test_other.py",
                  "ruff check app", "mypy app", "pytest --help", "pytest -p other tests/test_build_info.py",
                  "pytest tests/test_build_info.py; true", "uv run pytest tests/test_build_info.py"):
        assert not verifier._private_overlay_checks_compatible(image, [command, other])


@pytest.mark.parametrize("status,check_rc", [(0, 0), (0, 1), (3, 0), (90, 0), (91, 0)])
def test_private_overlay_single_dispatch_and_failure_contract(tmp_path, monkeypatch, status, check_rc):
    repo, sha = _committed_repo(tmp_path, dev_extra=True)
    marker = tmp_path / "calls"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    artifact = tmp_path / "installed"
    artifact.mkdir()
    helper = fake_bin / "bootstrap"
    helper.write_text(
        "#!/bin/sh\n"
        f'echo "admit:$1" >> {shlex.quote(str(marker))}\n'
        '[ "$1" = "--private-overlay" ] || exit 99\n'
        + ('mkdir -p "$2/.venv/bin"\n' if status in {0, 91} else "")
        + ('echo changed > "$2/file.txt"\n' if status == 91 else "")
        + f"exit {0 if status == 91 else status}\n"
    )
    helper.chmod(0o755)
    uv = fake_bin / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        f'echo "$1" >> {shlex.quote(str(marker))}\n'
        'if [ "$1" = sync ]; then mkdir -p .venv/bin; exit 0; fi\n'
        'printf "nosync=%s offline=%s\\n" "$UV_NO_SYNC" "$UV_OFFLINE"\n'
        f"exit {check_rc}\n"
    )
    uv.chmod(0o755)
    monkeypatch.setattr(verifier, "_PRIVATE_OVERLAY_ARTIFACT", str(artifact))
    monkeypatch.setattr(verifier, "_WHEELHOUSE_HELPER", str(helper))
    monkeypatch.setattr(verifier, "_WHEELHOUSE_COMMAND", str(helper))
    command = "uv run --extra dev pytest -q tests/test_build_info.py"
    script = build_candidate_verifier_script(
        staging_root=repo, expected_sha=sha, required_checks=[command],
        run_id="a" * 32, verifier_image="sha256:" + "a" * 64,
    ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(repo))}", 1)
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    result = subprocess.run(["sh"], input=script, text=True, capture_output=True,
                            check=False, timeout=35, env=env)
    if status == 0:
        assert result.returncode == (83 if check_rc else 0), result.stdout + result.stderr
        assert marker.read_text().splitlines()[:2] == ["admit:--private-overlay", "run"]
        assert "MCP_VERIFY_DEPENDENCY_BOOTSTRAP=private_overlay" in result.stdout
        assert "nosync=1 offline=1" in _check_receipt(result.stdout)["stdout_tail"]
        assert _check_receipt(result.stdout)["exit_code"] == check_rc
    elif status == 3:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text().splitlines()[:3] == ["admit:--private-overlay", "sync", "run"]
        assert "nosync= offline=" in _check_receipt(result.stdout)["stdout_tail"]
    else:
        assert result.returncode == 82
        assert result.stdout.strip() == "MCP_VERIFY_ENV_STAGE=private_overlay"
        assert marker.read_text().splitlines() == ["admit:--private-overlay"]


def test_uv_bootstrap_without_real_venv_fails_before_checks(tmp_path: Path) -> None:
    repo, sha = _committed_repo(tmp_path, dev_extra=True)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "mkdir -p .venv\n"
        "ln -s .. .venv/bin\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    completed = _run_script(repo, sha, ["true"], env=env)
    assert completed.returncode == 82
    assert completed.stdout.strip() == "MCP_VERIFY_ENV_STAGE=venv_missing"
