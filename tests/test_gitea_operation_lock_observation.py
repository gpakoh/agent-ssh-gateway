"""Real local flock observations; no remote dispatch or journal mutation."""
from __future__ import annotations

import fcntl
import os
import select
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.gitea_operation_lock_observation import observe_operation_lock

DIGEST = "a" * 64


@pytest.fixture
def lock_root(tmp_path):
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    return root


def _make_lock(root):
    path = root / (DIGEST + ".lock")
    path.write_bytes(b"existing bytes")
    path.chmod(0o600)
    return path


def test_missing_lock_does_not_create_anything(lock_root):
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"
    assert list(lock_root.iterdir()) == []
    missing = lock_root / "missing"
    assert observe_operation_lock(missing, DIGEST) == "unavailable"
    assert not missing.exists()


def test_free_lock_preserves_bytes_and_metadata(lock_root):
    lock = _make_lock(lock_root)
    before = lock.stat()
    assert observe_operation_lock(lock_root, DIGEST) == "not_held"
    assert lock.read_bytes() == b"existing bytes"
    after = lock.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns, after.st_size) == (
        before.st_ino, before.st_mode, before.st_mtime_ns, before.st_size,
    )
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_held_lock_is_observed_across_processes(lock_root):
    lock = _make_lock(lock_root)
    child = subprocess.Popen(
        [sys.executable, "-c", (
            "import fcntl,sys; f=open(sys.argv[1],'rb'); "
            "fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read()"
        ), str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 5)[0]
        assert child.stdout.readline().strip() == "ready"
        assert observe_operation_lock(lock_root, DIGEST) == "held"
    finally:
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=5)
            raise
    assert child.returncode == 0
    assert observe_operation_lock(lock_root, DIGEST) == "not_held"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo", "public_mode"])
def test_unsafe_lock_is_not_observed(lock_root, kind):
    lock = lock_root / (DIGEST + ".lock")
    target = lock_root / "other"
    target.write_bytes(b"protected")
    target.chmod(0o600)
    if kind == "symlink":
        lock.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, lock)
    elif kind == "directory":
        lock.mkdir()
    elif kind == "fifo":
        os.mkfifo(lock, 0o600)
    else:
        lock.write_bytes(b"public")
        lock.chmod(0o644)
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"
    assert target.read_bytes() == b"protected"


def test_unsafe_root_and_invalid_digest(lock_root):
    _make_lock(lock_root)
    alias = lock_root.parent / "alias"
    alias.symlink_to(lock_root, target_is_directory=True)
    assert observe_operation_lock(alias, DIGEST) == "unavailable"
    assert observe_operation_lock(lock_root, "../other") == "unavailable"
    lock_root.chmod(0o755)
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"


def test_replaced_lock_inode_is_not_claimed(monkeypatch, lock_root):
    lock = _make_lock(lock_root)
    original = fcntl.flock

    def replace_after_acquire(fd, flags):
        original(fd, flags)
        lock.rename(lock.with_suffix(".old"))
        _make_lock(lock_root)

    monkeypatch.setattr(fcntl, "flock", replace_after_acquire)
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"


def test_replaced_directory_inode_is_not_claimed(monkeypatch, lock_root):
    _make_lock(lock_root)
    original = fcntl.flock

    def replace_after_acquire(fd, flags):
        original(fd, flags)
        lock_root.rename(lock_root.with_name("old"))
        lock_root.mkdir(mode=0o700)
        _make_lock(lock_root)

    monkeypatch.setattr(fcntl, "flock", replace_after_acquire)
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"


def test_unsupported_flock_returns_unavailable(monkeypatch, lock_root):
    _make_lock(lock_root)

    def fail(fd, flags):
        raise OSError("unsupported lock")

    monkeypatch.setattr(fcntl, "flock", fail)
    assert observe_operation_lock(lock_root, DIGEST) == "unavailable"


def test_shared_reader_does_not_look_like_an_active_writer(lock_root):
    lock = _make_lock(lock_root)
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert observe_operation_lock(lock_root, DIGEST) == "not_held"


def test_overlapping_observers_do_not_report_each_other_as_writers(monkeypatch, lock_root):
    _make_lock(lock_root)
    entered = Event()
    release = Event()
    original = fcntl.flock

    def pause_first_observation(fd, flags):
        original(fd, flags)
        if not entered.is_set():
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(fcntl, "flock", pause_first_observation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(observe_operation_lock, lock_root, DIGEST)
        try:
            assert entered.wait(5)
            second = pool.submit(observe_operation_lock, lock_root, DIGEST)
            assert second.result(timeout=5) == "not_held"
        finally:
            release.set()
        assert first.result(timeout=5) == "not_held"
