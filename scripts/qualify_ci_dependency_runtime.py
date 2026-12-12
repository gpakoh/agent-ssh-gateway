"""Disposable first-ABI reuse qualification; not a production CI launcher.

Run only in the exact local CI image, with read-only rootfs and private tmpfs.
The producer is root in the isolated container; two consumers use distinct unprivileged UIDs.
No persistent cache, source installation, image build or runtime promotion.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
from pathlib import Path
from typing import BinaryIO

BASE = "sha256:e4927b147f6fcdbb5f4ccb673c72403370c41192871cf626c0692ba8090106f7"
PYTHON = Path("/opt/python311/bin/python")
UV_VERSION = "0.13.7"
VOLUME_STORE = Path("/ci-dependency-store")
CONSUMER_UIDS = (1001, 1002)
TESTS = ("tests/test_build_info.py", "tests/test_circuit_breaker.py")
SOURCE_FILES = frozenset(("pyproject.toml", "uv.lock", "README.md",
                          "tests/__init__.py", "tests/conftest.py", *TESTS))
MAX_SOURCE_BYTES = 32 * 1024**2
MAX_SOURCE_ENTRIES = 4000
MAX_RUNTIME_BYTES = 600 * 1024**2
MAX_RUNTIME_ENTRIES = 30000


def extract_source(stream: BinaryIO, destination: Path) -> None:
    """Extract only the fixed Git archive scope; reject links and aliases."""
    total = 0
    seen: set[str] = set()
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            name = member.name
            path = Path(name)
            if (not name or not path.parts or path.is_absolute() or path.as_posix() != name.rstrip("/")
                    or ".." in path.parts or name in seen):
                raise ValueError("unsafe source archive path")
            if not (name in SOURCE_FILES or path.parts[0] == "app"
                    or (member.isdir() and name == "tests")):
                raise ValueError("source archive scope exceeded")
            seen.add(name)
            total += member.size
            if (len(seen) > MAX_SOURCE_ENTRIES or total > MAX_SOURCE_BYTES
                    or member.size < 0):
                raise ValueError("source archive budget exceeded")
            target = destination / path
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                payload = archive.extractfile(member)
                if payload is None:
                    raise ValueError("source archive payload missing")
                with payload, target.open("xb") as handle:
                    shutil.copyfileobj(payload, handle, length=65536)
                if target.stat().st_size != member.size:
                    raise ValueError("source archive length mismatch")
            else:
                raise ValueError("source archive special entry")
    if not SOURCE_FILES.issubset(seen) or not (destination / "app" / "__init__.py").is_file():
        raise ValueError("source archive incomplete")


def seal_runtime(runtime: Path, *, owner: int = 0) -> int:
    """Remove group/other write bits from the freshly produced private tree.

    No consumer has started. Preflight the entire tree first; never chmod a
    symlink, foreign file/device, hardlinked file, or special entry. This is
    producer-side mode normalization, not an admission of arbitrary old data.
    """
    root = runtime.lstat()
    if not stat.S_ISDIR(root.st_mode):
        raise ValueError("runtime root is not a directory")
    pending = [runtime]
    changes: list[tuple[Path, os.stat_result]] = []
    count = logical = 0
    while pending:
        path = pending.pop()
        st = path.lstat()
        count += 1
        if count > MAX_RUNTIME_ENTRIES or st.st_uid != owner or st.st_dev != root.st_dev:
            raise ValueError("runtime seal ownership/device/entry budget")
        if stat.S_ISLNK(st.st_mode):
            continue  # runtime_snapshot separately qualifies link destinations
        if stat.S_ISDIR(st.st_mode):
            pending.extend(path.iterdir())
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink != 1:
                raise ValueError("runtime seal hardlinked file")
            logical += st.st_size
            if logical > MAX_RUNTIME_BYTES:
                raise ValueError("runtime seal byte budget")
        else:
            raise ValueError("runtime seal special entry")
        if st.st_mode & 0o022:
            changes.append((path, st))
    for path, observed in changes:
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_uid, current.st_mode, current.st_nlink) != (
            observed.st_dev, observed.st_ino, observed.st_uid, observed.st_mode, observed.st_nlink
        ):
            raise ValueError("runtime entry changed before seal")
        os.chmod(path, stat.S_IMODE(current.st_mode) & ~0o022, follow_symlinks=False)
    return len(changes)


def runtime_snapshot(runtime: Path, *, owner: int = 0,
                     interpreter: Path | None = None) -> dict[str, int | str]:
    """Bind the entire private runtime, including modes, inode and contents.

    This is qualification evidence, not an admission receipt for a future image.
    """
    digest = hashlib.sha256()
    count = logical = allocated = 0
    root = runtime.lstat()
    if not stat.S_ISDIR(root.st_mode):
        raise ValueError("runtime root is not a directory")
    # Resolve the admitted interpreter once. Its real target can be outside
    # the nominal /opt/python311/bin path because the base image uses aliases.
    # No other external runtime symlink is admitted.
    expected = interpreter.resolve(strict=True) if interpreter is not None else None
    if expected is not None:
        st = expected.stat()
        # The admitted legacy runner image has mode 0717 on the binary.
        # Its immutable root mount, not the file's write bits, is the
        # effective protection. Never extend this exception to tmpfs files.
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != owner
                or not os.statvfs("/").f_flag & os.ST_RDONLY
                or not os.statvfs(expected).f_flag & os.ST_RDONLY
                or st.st_dev != Path("/").stat().st_dev):
            raise ValueError("base interpreter is not an immutable regular file"
                             f": uid={st.st_uid} mode={stat.S_IMODE(st.st_mode):04o}")
    pending = [runtime]
    while pending:
        path = pending.pop()
        st = path.lstat()
        count += 1
        if count > MAX_RUNTIME_ENTRIES or st.st_uid != owner or st.st_dev != root.st_dev:
            raise ValueError("runtime ownership/device/entry budget")
        rel = path.relative_to(runtime).as_posix()
        if stat.S_ISLNK(st.st_mode):
            link = os.readlink(path)
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(runtime):
                if (path.parent != runtime / "bin"
                        or path.name not in {"python", "python3", "python3.11"}
                        or expected is None or resolved != expected):
                    raise ValueError(f"runtime symlink escapes trusted boundary: {rel}")
            payload = link
        else:
            if st.st_mode & 0o022:
                raise ValueError("runtime group/other writable")
            if stat.S_ISDIR(st.st_mode):
                pending.extend(sorted(path.iterdir(), reverse=True))
                payload = ""
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink != 1:
                    raise ValueError("runtime file has external hardlink possibility")
                logical += st.st_size
                if logical > MAX_RUNTIME_BYTES:
                    raise ValueError("runtime byte budget exceeded")
                with path.open("rb") as handle:
                    payload = hashlib.file_digest(handle, "sha256").hexdigest()
                after = path.lstat()
                if (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (
                    after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
                ):
                    raise ValueError("runtime file changed during observation")
            else:
                raise ValueError("runtime special entry")
        allocated += st.st_blocks * 512
        digest.update(json.dumps(
            [rel, st.st_mode, st.st_uid, st.st_gid, st.st_ino, st.st_size, payload],
            separators=(",", ":"), ensure_ascii=True,
        ).encode())
    return {"sha256": digest.hexdigest(), "entries": count,
            "logical_bytes": logical, "allocated_bytes": allocated}


def _run(args: list[str], cwd: Path, env: dict[str, str], timeout: int,
         *, consumer_uid: int | None = None) -> None:
    subprocess.run(args, cwd=cwd, env=env, timeout=timeout, check=True,
                   user=consumer_uid, group=consumer_uid,
                   extra_groups=[] if consumer_uid is not None else None)


# Source text runs inside the unprivileged interpreter, and local regressions
# exercise the very same probe without a Docker dependency.
BASE_WRITE_PROBE = """
# Check the actual mount from the consumer, then test entry creation.
# Opening a running executable is not a valid test: ETXTBSY can also
# be returned on a writable filesystem.
base_dir = pathlib.Path(sys.executable).resolve().parent
assert os.statvfs("/").f_flag & os.ST_RDONLY
assert os.statvfs(base_dir).f_flag & os.ST_RDONLY
assert base_dir.stat().st_dev == pathlib.Path("/").stat().st_dev
try:
    fd = os.open(base_dir / ".ci-runtime-write-probe",
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM), exc
else:
    os.close(fd)
    raise AssertionError("consumer can create an entry in the base interpreter directory")
"""


def _consumer(source: Path, runtime: Path, label: str, uid: int,
              previous_source: Path | None, *, readonly: bool = False) -> None:
    # Each source, HOME, temporary files and coverage state belong to only
    # this consumer. No pip/uv invocation or writable dependency tree.
    marker = source / "app" / "_ci_runtime_qualification_marker.py"
    with marker.open("x", encoding="utf-8") as handle:
        handle.write(f"IDENTITY = {label!r}\n")
    home = source / ".qualification-home"
    tmp = source / ".qualification-tmp"
    home.mkdir(mode=0o700)
    tmp.mkdir(mode=0o700)
    for path in [source, *source.rglob("*")]:
        os.chown(path, uid, uid, follow_symlinks=False)
    env = {"PATH": f"{runtime / 'bin'}:/usr/bin:/bin", "HOME": str(home),
           "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1",
           "COVERAGE_FILE": str(source / ".coverage"), "LC_ALL": "C.UTF-8"}
    python = str(runtime / "bin" / "python")
    probe = """
import errno
import importlib.metadata
import os
import pathlib
import sys
import app
import pytest
from app._ci_runtime_qualification_marker import IDENTITY
root, runtime, label, uid, previous, readonly = sys.argv[1:]
if readonly == '1':
    import socket
    assert os.statvfs(runtime).f_flag & os.ST_RDONLY
    assert {name for _, name in socket.if_nameindex()} == {'lo'}
assert os.geteuid() == int(uid) and os.getegid() == int(uid)
if previous:
    try:
        (pathlib.Path(previous) / 'cross-source-write-probe').touch(exist_ok=False)
    except PermissionError:
        pass
    else:
        raise AssertionError('consumer can write another source')
assert pathlib.Path(app.__file__).resolve().is_relative_to(root)
assert pathlib.Path(pytest.__file__).resolve().is_relative_to(runtime)
assert sys.prefix == runtime and IDENTITY == label
""" + BASE_WRITE_PROBE + """
try:
    importlib.metadata.distribution("agent-ssh-gateway")
except importlib.metadata.PackageNotFoundError:
    pass
else:
    raise AssertionError("project unexpectedly installed in dependency runtime")
try:
    with open(pathlib.Path(runtime) / "pyvenv.cfg", "ab"):
        raise AssertionError("consumer can write runtime configuration")
except OSError as exc:
    assert exc.errno in ((errno.EROFS, errno.EACCES, errno.EPERM) if readonly == '1' else (errno.EACCES, errno.EPERM))
try:
    (pathlib.Path(runtime) / "consumer-write-probe").touch(exist_ok=False)
except OSError as exc:
    assert exc.errno in ((errno.EROFS, errno.EACCES, errno.EPERM) if readonly == '1' else (errno.EACCES, errno.EPERM))
else:
    raise AssertionError("consumer can create runtime entries")
print("CI_RUNTIME_SOURCE_ISOLATION_PASS", label, flush=True)
"""
    _run([python, "-B", "-c", probe, str(source), str(runtime), label,
          str(uid), str(previous_source) if previous_source else "",
          "1" if readonly else "0"],
         source, env, 30, consumer_uid=uid)
    _run([python, "-B", "-m", "pytest", "-q", *TESTS],
         source, env, 120, consumer_uid=uid)
    if (source / ".venv").exists():
        raise ValueError("consumer created a separate environment")


def produce_runtime(root: Path, source: Path, runtime: Path, interpreter: Path) -> tuple[dict[str, int | str], int]:
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("existing CI uv unavailable")
    version = subprocess.check_output([uv, "--version"], text=True, timeout=10).split()
    if version[:2] != ["uv", UV_VERSION]:
        raise ValueError("unexpected CI uv version")
    producer = root / "producer"
    producer.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(source / name, producer / name)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(producer),
           "TMPDIR": str(producer), "UV_PROJECT_ENVIRONMENT": str(runtime),
           "UV_PYTHON_DOWNLOADS": "never", "UV_LINK_MODE": "copy",
           "UV_NO_PROGRESS": "1", "LC_ALL": "C.UTF-8"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        if key in os.environ:
            env[key] = os.environ[key]
    _run([uv, "sync", "--frozen", "--extra", "dev", "--no-install-project",
          "--no-config", "--no-cache", "--no-build", "--python", str(PYTHON)],
         producer, env, 600)
    sealed_entries = seal_runtime(runtime)
    before = runtime_snapshot(runtime, interpreter=interpreter)
    return before, sealed_entries


def volume_mount_check(store: Path, mounts: list[str], *, readonly: bool) -> None:
    """Require one exact mount, no nested mounts, and matching effective mode."""
    matching = []
    for row in mounts:
        fields = row.split()
        if len(fields) < 6:
            raise ValueError("invalid mountinfo")
        path = fields[4]
        if path == str(store):
            matching.append(fields[5].split(","))
        elif path.startswith(str(store) + "/"):
            raise ValueError("unexpected nested runtime mount")
    mode = "ro" if readonly else "rw"
    if len(matching) != 1 or mode not in matching[0]:
        raise ValueError("runtime volume mount mode mismatch")
    if bool(os.statvfs(store).f_flag & os.ST_RDONLY) != readonly:
        raise ValueError("runtime volume effective mode mismatch")
    if store.stat().st_dev == Path("/").stat().st_dev:
        raise ValueError("runtime volume is not separate from rootfs")


def probe_readonly_volume(store: Path) -> None:
    # The producer owns this directory. Test the mount itself as root,
    # independently of the unprivileged consumer's DAC permissions.
    try:
        fd = os.open(store / ".ci-runtime-write-probe",
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise ValueError("runtime volume write probe did not return EROFS") from exc
    else:
        os.close(fd)
        raise ValueError("runtime volume accepted a write")


def volume_receipt(source: Path, snapshot: dict[str, int | str], interpreter: Path) -> str:
    payload = {"base": BASE, "interpreter": str(interpreter), "python": platform.python_version(),
               "soabi": sysconfig.get_config_var("SOABI"), "libc": platform.libc_ver(),
               "uv": UV_VERSION, "lock": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
               "manifest": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
               "snapshot": snapshot, "install_mode": "dependency-only-dev-no-build"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def volume_phase(mode: str, root: Path, source: Path, interpreter: Path,
                 mounts: list[str], args: list[str]) -> None:
    store = VOLUME_STORE
    runtime = store / "runtime"
    volume_mount_check(store, mounts, readonly=mode == "consume")
    if mode == "produce":
        if args or any(store.iterdir()):
            raise ValueError("producer requires an empty private volume")
        before, sealed = produce_runtime(root, source, runtime, interpreter)
        print("CI_RUNTIME_VOLUME_RECEIPT", volume_receipt(source, before, interpreter), flush=True)
        print(json.dumps({"result": "CI_RUNTIME_VOLUME_PRODUCED", "runtime": before,
                          "sealed_entries": sealed, "dependency_installations": 1}), flush=True)
        return
    if mode != "consume" or len(args) != 2 or args[0] not in ("source-a", "source-b"):
        raise ValueError("invalid volume phase")
    label, expected = args
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("invalid producer receipt")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("consumer network is not isolated")
    if any(key.lower().endswith("_proxy") and value for key, value in os.environ.items()):
        raise ValueError("consumer inherited proxy configuration")
    if set(x.name for x in store.iterdir()) != {"runtime"}:
        raise ValueError("unexpected volume entries")
    probe_readonly_volume(store)
    before = runtime_snapshot(runtime, interpreter=interpreter)
    if volume_receipt(source, before, interpreter) != expected:
        raise ValueError("producer receipt mismatch")
    _consumer(source, runtime, label, CONSUMER_UIDS[("source-a", "source-b").index(label)],
              None, readonly=True)
    after = runtime_snapshot(runtime, interpreter=interpreter)
    if after != before or volume_receipt(source, after, interpreter) != expected:
        raise ValueError("dependency runtime changed after isolated consumer")
    print("CI_RUNTIME_VOLUME_CONSUMER_PASS", label, expected, flush=True)


def main() -> None:
    if (os.geteuid() != 0 or sys.version_info[:3] != (3, 11, 18)
            or platform.machine() != "x86_64" or platform.libc_ver()[0] != "glibc"
            or not os.statvfs("/").f_flag & os.ST_RDONLY):
        raise ValueError("qualification requires exact glibc 3.11 read-only container")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(row.split()[4] == "/tmp" and " - tmpfs " in row for row in mounts):
        raise ValueError("qualification requires disposable tmpfs")
    interpreter = PYTHON.resolve(strict=True)
    if Path(sys.executable).resolve(strict=True) != interpreter:
        raise ValueError("running interpreter differs from admitted base")
    os.umask(0o022)
    # The container owns the tmpfs lifetime; no root traversal of consumer-
    # owned directories on exit (CAP_DAC_OVERRIDE is deliberately absent).
    root = Path(tempfile.mkdtemp(prefix="ci-runtime-", dir="/tmp"))
    root.chmod(0o755)
    source = root / "input"
    source.mkdir()
    extract_source(sys.stdin.buffer, source)
    if len(sys.argv) > 1:
        volume_phase(sys.argv[1], root, source, interpreter, mounts, sys.argv[2:])
        return
    runtime = root / "runtime"
    before, sealed_entries = produce_runtime(root, source, runtime, interpreter)
    previous = None
    for label, uid in zip(("source-a", "source-b"), CONSUMER_UIDS, strict=True):
        private = root / label
        shutil.copytree(source, private)
        _consumer(private, runtime, label, uid, previous)
        previous = private
        if runtime_snapshot(runtime, interpreter=interpreter) != before:
            raise ValueError("dependency runtime changed after consumer")
    print(json.dumps({"result": "CI_RUNTIME_REUSE_QUALIFICATION_PASS",
                      "base_local_image": BASE, "python": platform.python_version(),
                      "soabi": sysconfig.get_config_var("SOABI"), "libc": platform.libc_ver(),
                      "uv": UV_VERSION, "runtime": before, "consumers": 2,
                      "base_interpreter": str(interpreter),
                      "dependency_installations": 1, "sealed_entries": sealed_entries,
                      "lock_sha256": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
                      "manifest_sha256": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
                      "rootfs_read_only": True, "runtime_mount_read_only": False,
                      "persistent_artifact": False, "production_enabled": False},
                     sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
