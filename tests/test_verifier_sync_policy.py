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
    if [ "$MODE" = alias ]; then ln "$MCP_TEST_ALIAS_SOURCE" "$UV_PROJECT_ENVIRONMENT/alias"; fi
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


def test_legacy_hardlinked_environment_migrates_under_existing_lock(verifier, tmp_path, monkeypatch):
    root, source, log, invoke = verifier
    cache = tmp_path / "cached-wheel-payload"
    cache.write_text("unchanged")
    assert invoke().returncode == 0
    venv = root / ".venv"
    # Also covers a legacy writer or check introducing an alias after an
    # earlier successful sync. A cached policy stamp would miss this.
    (venv / "ready").unlink()
    os.link(cache, venv / "ready")
    old_lock = (root / ".sync.lock").stat().st_ino
    (root / "unrelated").write_text("keep")
    monkeypatch.setenv("UV_LINK_MODE", "hardlink")
    result = invoke()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "VERIFIER_SYNC_RECOVERED" in result.stderr
    assert "--link-mode copy" in log.read_text().splitlines()[-2]
    assert (venv / "ready").stat().st_ino != cache.stat().st_ino
    assert cache.read_text() == "unchanged"
    assert (root / ".sync.lock").stat().st_ino == old_lock
    assert (root / "unrelated").read_text() == "keep"
    assert (source / "keep").read_text() == "source\n"
    assert not (root / ".sync-incomplete-v1").exists()
    stable = venv.stat().st_ino
    (venv / "sentinel").touch()
    assert invoke().returncode == 0
    assert venv.stat().st_ino == stable
    assert (venv / "sentinel").is_file()


def test_legacy_unlinked_environment_is_preserved_without_recreating(verifier):
    root, _, _, invoke = verifier
    assert invoke().returncode == 0
    venv = root / ".venv"
    (venv / "sentinel").touch()
    inode = venv.stat().st_ino
    result = invoke()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert venv.stat().st_ino == inode
    assert (venv / "sentinel").exists()
    assert not (root / ".sync-incomplete-v1").exists()


def test_unsafe_legacy_environment_preserves_unknown_entry(verifier):
    root, _, log, invoke = verifier
    assert invoke().returncode == 0
    unknown = root / ".venv" / "unknown-fifo"
    os.mkfifo(unknown)
    before = log.read_text()
    result = invoke()
    assert result.returncode == 90, (result.stdout, result.stderr)
    assert log.read_text() == before
    assert (root / ".venv" / "ready").exists()
    assert unknown.exists()
    assert not (root / ".sync-incomplete-v1").exists()


def test_linked_result_never_executes_check_and_retains_recovery_journal(
    verifier, tmp_path, monkeypatch,
):
    root, _, log, invoke = verifier
    cache = tmp_path / "cached-payload"
    cache.write_text("unchanged")
    monkeypatch.setenv("MCP_TEST_ALIAS_SOURCE", str(cache))
    result = invoke("alias")
    assert result.returncode == 90, (result.stdout, result.stderr)
    assert "hardlinked environment after copy install" in result.stderr
    assert len(log.read_text().splitlines()) == 1
    assert (root / ".sync-incomplete-v1").is_dir()
    assert cache.read_text() == "unchanged"
    assert invoke().returncode == 0
    assert not (root / ".venv" / "alias").exists()
    assert cache.read_text() == "unchanged"
    assert not (root / ".sync-incomplete-v1").exists()


def test_real_uv_primary_migrates_legacy_cache_alias(tmp_path, monkeypatch):
    import sys
    import zipfile

    if shutil.which("uv") is None:
        pytest.skip("actual uv executable required")
    base = tmp_path / "verifier"
    base.mkdir(mode=0o700)
    source = tmp_path / "project"
    source.mkdir()
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    cache = tmp_path / "uv-cache"
    dist = "primary_copy_fixture-1.0.dist-info"
    payload = b"immutable-fixture-data"
    with zipfile.ZipFile(wheels / "primary_copy_fixture-1.0-py3-none-any.whl", "w") as archive:
        archive.writestr("primary_copy_fixture.py", "def main(): print('PRIMARY_COPY_OK')\n")
        archive.writestr("primary_copy_payload.bin", payload)
        archive.writestr(f"{dist}/METADATA", "Metadata-Version: 2.1\nName: primary-copy-fixture\nVersion: 1.0\n")
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/entry_points.txt", "[console_scripts]\npytest = primary_copy_fixture:main\n")
        archive.writestr(f"{dist}/RECORD", "")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "primary-copy-test"\nversion = "0.0.0"\n'
        'requires-python = ">=3.11"\ndependencies = ["primary-copy-fixture==1.0"]\n'
        '[tool.uv]\npackage = false\n',
    )
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    monkeypatch.setattr(tools, "_verifier_root_bootstrap", lambda _: [])
    root = Path(tools._verifier_project_root(str(source)))
    root.mkdir(mode=0o700)
    env = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    env.update(
        UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_NO_INDEX="1", UV_NO_CONFIG="1",
        UV_LINK_MODE="hardlink", UV_CACHE_DIR=str(cache), UV_FIND_LINKS=str(wheels),
        UV_PYTHON=sys.executable, UV_PROJECT_ENVIRONMENT=str(root / ".venv"),
    )

    def uv(*args):
        result = subprocess.run(
            ["uv", *args], cwd=source, env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)

    uv("lock", "--offline")
    uv("sync", "--frozen", "--all-extras", "--link-mode", "hardlink")
    cached, = cache.rglob("primary_copy_payload.bin")
    installed, = (root / ".venv").rglob("primary_copy_payload.bin")
    # Same-filesystem uv may still fall back on platforms without hardlink
    # support. Create a real legacy alias ourselves if that happens.
    if installed.stat().st_ino != cached.stat().st_ino:
        installed.unlink()
        os.link(cached, installed)
    assert installed.stat().st_ino == cached.stat().st_ino
    before = {path.name: path.read_bytes() for path in source.iterdir()}
    script = tools._build_primary_script("pytest", str(source), ["pyproject.toml"])
    result = subprocess.run(
        ["sh", "-c", script], env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "VERIFIER_SYNC_RECOVERED" in result.stderr
    assert "PRIMARY_COPY_OK" in result.stdout
    installed, = (root / ".venv").rglob("primary_copy_payload.bin")
    assert installed.stat().st_ino != cached.stat().st_ino
    assert installed.stat().st_nlink == 1
    installed.write_bytes(b"changed")
    assert cached.read_bytes() == payload
    assert {path.name: path.read_bytes() for path in source.iterdir()} == before
    assert not (root / ".sync-incomplete-v1").exists()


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
