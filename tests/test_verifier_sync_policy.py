"""Real shell/lock/supervisor tests for interrupted primary environment syncs."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import mcp_client_tools as tools
import pytest


@pytest.fixture
def verifier(tmp_path, monkeypatch):
    base = tmp_path / "verifier"
    base.mkdir(mode=0o700)
    source = tmp_path / "project"
    source.mkdir()
    (source / "tests").mkdir()
    (source / "keep").write_text("source\n")
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    # CI tmp_path lives below world-writable /tmp. Only bypass the ancestor
    # preflight in this fixture; the real private-root/lock checks still run.
    monkeypatch.setattr(tools, "_verifier_root_bootstrap", lambda _: [])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$CALL_LOG"
case "$1" in
  sync)
    if [ "$MODE" = interrupt ] || [ "$MODE" = hang ]; then
      mkdir -p "$UV_PROJECT_ENVIRONMENT"
      printf 'home = /usr/bin\\n' > "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg"
      printf 'broken\\n' > "$UV_PROJECT_ENVIRONMENT/partial"
      if [ "$MODE" = hang ]; then sleep 60; fi
      exit 124
    fi
    test ! -e "$UV_PROJECT_ENVIRONMENT/partial"
    mkdir -p "$UV_PROJECT_ENVIRONMENT"
    printf 'home = /usr/bin\\n' > "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg"
    printf 'ok\\n' > "$UV_PROJECT_ENVIRONMENT/ready"
    ;;
  run)
    case " $* " in *" --no-sync "*) ;; *) exit 87;; esac
    test -f "$UV_PROJECT_ENVIRONMENT/ready"
    exit "$CHECK_RC"
    ;;
  *) exit 99;;
esac
"""
    )
    uv.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    root = Path(tools._verifier_project_root(str(source)))
    log = tmp_path / "calls"
    monkeypatch.setenv("CALL_LOG", str(log))
    def invoke(mode="success", check_rc=0, timeout_seconds=30):
        script = tools._build_primary_script(
            "pytest", str(source), ["tests"], timeout_seconds=timeout_seconds
        )
        env = dict(os.environ, MODE=mode, CHECK_RC=str(check_rc))
        return subprocess.run(
            ["sh", "-c", script], env=env, capture_output=True,
            text=True, check=False, timeout=40,
        )

    return root, source, log, invoke


def test_interrupted_sync_recovers_only_generated_environment(verifier):
    root, source, log, invoke = verifier
    first = invoke("interrupt")
    assert first.returncode == 124, (first.stdout, first.stderr)
    marker = root / ".sync-incomplete-v1"
    assert marker.is_dir()
    assert (root / ".venv" / "partial").is_file()
    assert len(log.read_text().splitlines()) == 1
    lock_id = (root / ".sync.lock").stat().st_ino
    (root / "unrelated").write_text("retain\n")
    second = invoke()
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert "VERIFIER_SYNC_RECOVERED" in second.stderr
    assert not marker.exists()
    assert not (root / ".venv" / "partial").exists()
    assert (root / ".venv" / "ready").read_text() == "ok\n"
    assert (root / ".sync.lock").stat().st_ino == lock_id
    assert (root / "unrelated").read_text() == "retain\n"
    assert (source / "keep").read_text() == "source\n"
    assert len(log.read_text().splitlines()) == 3


def test_actual_watchdog_timeout_keeps_marker_until_next_request(verifier):
    root, _, log, invoke = verifier
    first = invoke("hang", timeout_seconds=12)
    assert first.returncode == 124, (first.stdout, first.stderr)
    assert "VERIFIER_CHILD_TIMEOUT: owned verifier process exceeded deadline" in first.stdout
    assert (root / ".sync-incomplete-v1").is_dir()
    assert (root / ".venv" / "partial").is_file()
    assert len(log.read_text().splitlines()) == 1
    second = invoke()
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert "VERIFIER_SYNC_RECOVERED" in second.stderr
    assert not (root / ".sync-incomplete-v1").exists()
    assert len(log.read_text().splitlines()) == 3


def test_environment_symlink_is_unlinked_without_following(verifier, tmp_path):
    root, _, _, invoke = verifier
    assert invoke("interrupt").returncode == 124
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("retain\n")
    (root / ".venv" / "link").symlink_to(outside, target_is_directory=True)
    result = invoke()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert (outside / "keep").read_text() == "retain\n"
    assert not (root / ".venv" / "link").exists()


def test_failed_check_does_not_invalidate_or_repeat_environment(verifier):
    root, _, log, invoke = verifier
    failed = invoke(check_rc=1)
    assert failed.returncode == 1, (failed.stdout, failed.stderr)
    assert not (root / ".sync-incomplete-v1").exists()
    venv = root / ".venv"
    inode = venv.stat().st_ino
    (venv / "sentinel").touch()
    assert len(log.read_text().splitlines()) == 2
    assert invoke().returncode == 0
    assert venv.stat().st_ino == inode
    assert (venv / "sentinel").is_file()
    assert len(log.read_text().splitlines()) == 4


def test_partial_reclaim_resumes_exact_admitted_inode(verifier):
    root, _, _, invoke = verifier
    assert invoke("interrupt").returncode == 124
    venv = root / ".venv"
    info = venv.stat()
    lease = root / ".sync-incomplete-v1" / f"{info.st_dev}-{info.st_ino}"
    lease.mkdir(mode=0o700)
    (venv / "pyvenv.cfg").unlink()
    result = invoke()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not lease.exists()
    assert not (venv / "partial").exists()


@pytest.mark.parametrize("bad", ["unknown_venv", "symlink_venv", "changed_lease", "bad_marker"])
def test_unknown_or_retargeted_state_is_not_removed(verifier, tmp_path, bad):
    root, _, log, invoke = verifier
    assert invoke("interrupt").returncode == 124
    venv = root / ".venv"
    marker = root / ".sync-incomplete-v1"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("safe\n")
    if bad == "unknown_venv":
        (venv / "pyvenv.cfg").unlink()
    elif bad == "symlink_venv":
        venv.rename(root / "original")
        venv.symlink_to(outside, target_is_directory=True)
    elif bad == "changed_lease":
        (marker / "0-0").mkdir(mode=0o700)
    else:
        (marker / "unrecognized").touch()
    result = invoke()
    assert result.returncode == 90, (result.stdout, result.stderr)
    assert "VERIFIER_BOOTSTRAP_FAILED" in result.stderr
    assert (outside / "keep").read_text() == "safe\n"
    assert marker.is_dir()
    assert len(log.read_text().splitlines()) == 1
    expected = root / "original" if bad == "symlink_venv" else venv
    assert (expected / "partial").is_file()


def test_real_uv_sync_and_no_sync_execution(tmp_path, monkeypatch):
    if shutil.which("uv") is None:
        pytest.skip("uv executable unavailable")
    base = tmp_path / "verifier"
    base.mkdir(mode=0o700)
    source = tmp_path / "project"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "verifier-fixture"\nversion = "0.0.0"\n'
        'requires-python = ">=3.11"\ndependencies = []\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setattr(tools, "_verifier_root_bootstrap", lambda _: [])
    locked = subprocess.run(
        ["uv", "lock", "--offline"], cwd=source,
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert locked.returncode == 0, (locked.stdout, locked.stderr)
    root = Path(tools._verifier_project_root(str(source)))
    monkeypatch.setitem(
        tools._UV_TOOL_MAP, "pytest",
        ["python3", "-c", "import sys; print(sys.prefix)"],
    )
    monkeypatch.setattr(tools, "_tool_cache_args", lambda *_: [])
    script = tools._build_primary_script(
        "pytest", str(source), ["pyproject.toml"], timeout_seconds=30,
    )
    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True,
        check=False, timeout=40,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert str(root / ".venv") in result.stdout.splitlines()
    assert not (root / ".sync-incomplete-v1").exists()
    assert not (source / ".venv").exists()
