"""Disposable first-ABI reuse qualification; not a production CI launcher.

Run only in the exact local CI image, with read-only rootfs and private tmpfs.
The producer is root in the isolated container; two consumers use distinct unprivileged UIDs.
No persistent cache, source installation, image build or runtime promotion.
"""
from __future__ import annotations

import errno
import fcntl
import gzip
import hashlib
import http.client
import io
import json
import os
import platform
import posixpath
import re
import shutil
import socket
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Barrier
from typing import IO, BinaryIO

BASE = "sha256:e4927b147f6fcdbb5f4ccb673c72403370c41192871cf626c0692ba8090106f7"
PYTHON = Path("/opt/python311/bin/python")
BASE_PYTHON_VERSION = "3.11.18"
MANAGED_PYTHON_VERSION = "3.12.16"
UV_VERSION = "0.13.7"
VOLUME_STORE = Path("/ci-dependency-store")
BACKEND_WHEEL = "setuptools-84.2.1-py3-none-any.whl"
BACKEND_HASH = "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"
PROJECT_NAME = "agent-ssh-gateway"
BUILD_CONTRACT = {"requires": ["setuptools>=68.0"], "build-backend": "setuptools.build_meta"}
PRIVATE_BUDGET = 8 * 1024**2
# Exact generated uv/coverage hooks observed in the locked verifier.
SHARED_HOOK_PINS = {
    "_virtualenv.pth": "69ac3d8f27e679c81b94ab30b3b56e9cd138219b1ba94a1fa3606d5a76a1433d",
    "_virtualenv.py": "cfb3db86aaa53bb62b5ff764970bec2d71c9228590a0ebec57f6ec926cc0bf1a",
    "a1_coverage.pth": "ef2ed06d19867ec669c09a804060666a9cd5e383af0a9d11aa2de79b77d448e8",
}
CONSUMER_UIDS = (1001, 1002)
TESTS = ("tests/test_build_info.py", "tests/test_circuit_breaker.py")
SOURCE_FILES = frozenset(("pyproject.toml", "uv.lock", "README.md", "Makefile",
                          "tests/__init__.py", "tests/conftest.py", *TESTS))
MAX_SOURCE_BYTES = 32 * 1024**2
MAX_SOURCE_ENTRIES = 4000
MAX_RUNTIME_BYTES = 600 * 1024**2
MAX_RUNTIME_ENTRIES = 30000


def abi_profile(version: str) -> dict[str, str]:
    """The two exact target ABIs; the orchestrator version is not a cache key."""
    if version not in (BASE_PYTHON_VERSION, MANAGED_PYTHON_VERSION):
        raise ValueError("unqualified Python target version")
    minor = "311" if version == BASE_PYTHON_VERSION else "312"
    return {"implementation": "cpython", "version": version, "machine": "x86_64",
            "libc": "glibc", "libc_version": "2.35",
            "soabi": f"cpython-{minor}-x86_64-linux-gnu"}


def validate_target_abi(observed: object, version: str) -> dict[str, str]:
    expected = abi_profile(version)
    if observed != expected:
        raise ValueError("target Python ABI mismatch")
    return expected


def current_abi() -> dict[str, str]:
    libc, libc_version = platform.libc_ver()
    return {"implementation": sys.implementation.name,
            "version": platform.python_version(), "machine": platform.machine(),
            "libc": libc, "libc_version": libc_version,
            "soabi": str(sysconfig.get_config_var("SOABI"))}


def managed_interpreter_identity(snapshot: dict[str, int | str] | None,
                                 reviewed_sha256: str | None) -> dict[str, int | str]:
    """Bind the entire extracted interpreter separately from dependencies.

    This is identity validation, not authorization to execute a downloaded
    interpreter. Native acquisition must supply a reviewed pin and observe
    the tree on the actual mount; this helper does not acquire or run it.
    """
    if (reviewed_sha256 is None or re.fullmatch(r"[0-9a-f]{64}", reviewed_sha256) is None
            or snapshot is None or set(snapshot) != {
                "archive_sha256", "sha256", "entries", "logical_bytes", "allocated_bytes"}
            or snapshot["archive_sha256"] != reviewed_sha256):
        raise ValueError("missing exact managed interpreter archive identity")
    tree_hash = snapshot["sha256"]
    if not isinstance(tree_hash, str) or re.fullmatch(r"[0-9a-f]{64}", tree_hash) is None:
        raise ValueError("invalid managed interpreter tree digest")
    for key, maximum in (("entries", MAX_PYTHON_TREE_ENTRIES),
                         ("logical_bytes", MAX_PYTHON_TREE_BYTES),
                         ("allocated_bytes", MAX_RUNTIME_BYTES)):
        value = snapshot[key]
        if type(value) is not int or not 0 < value <= maximum:
            raise ValueError("invalid managed interpreter tree budget")
    return dict(snapshot)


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
                     interpreter: Path | None = None,
                     managed_tree: Path | None = None) -> dict[str, int | str]:
    """Bind the local tree, including inode identity and allocation evidence."""
    return _runtime_snapshots(runtime, owner=owner, interpreter=interpreter,
                              managed_tree=managed_tree)[0]


def portable_tree_sha256(runtime: Path, *, owner: int = 0,
                         interpreter: Path | None = None,
                         managed_tree: Path | None = None) -> str:
    """Observe portable content, never a substitute for a local mount lease."""
    return _runtime_snapshots(runtime, owner=owner, interpreter=interpreter,
                              managed_tree=managed_tree)[1]


def _runtime_snapshots(runtime: Path, *, owner: int,
                       interpreter: Path | None,
                       managed_tree: Path | None) -> tuple[dict[str, int | str], str]:
    """Use one validated traversal for both identity domains."""
    digest = hashlib.sha256()
    portable = hashlib.sha256(b"gateway-ci-runtime-tree-v1\x00")
    count = logical = allocated = 0
    root = runtime.lstat()
    if not stat.S_ISDIR(root.st_mode):
        raise ValueError("runtime root is not a directory")
    # Resolve the admitted interpreter once. Its real target can be outside
    # the nominal /opt/python311/bin path because the base image uses aliases.
    # No other external runtime symlink is admitted.
    expected = interpreter.resolve(strict=True) if interpreter is not None else None
    if managed_tree is not None:
        # Only the exact separately verified interpreter in this same volume.
        # The producer is still writable, but sealed and not exposed to consumers.
        if (managed_tree != VOLUME_STORE / "managed/python"
                or runtime != VOLUME_STORE / "runtime"
                or managed_tree.resolve(strict=True) != managed_tree
                or interpreter != managed_tree / "bin/python3.12"
                or expected is None or not expected.is_relative_to(managed_tree)):
            raise ValueError("unexpected managed interpreter boundary")
        st = expected.stat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_nlink != 1
                or st.st_mode & 0o022 or not st.st_mode & 0o111
                or st.st_dev != root.st_dev
                or bool(os.statvfs(expected).f_flag & os.ST_RDONLY)
                != bool(os.statvfs(runtime).f_flag & os.ST_RDONLY)):
            raise ValueError("unsafe managed interpreter target")
    elif expected is not None:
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
    aliases = {"python", "python3", "python3.12" if managed_tree is not None else "python3.11"}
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
                        or path.name not in aliases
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
        # Directory sizes and inode numbers are filesystem-local. Regular
        # file lengths, modes, numeric ownership and exact link text are not.
        portable.update(json.dumps(
            [rel, st.st_mode, st.st_uid, st.st_gid,
             st.st_size if stat.S_ISREG(st.st_mode) else None, payload],
            separators=(",", ":"), ensure_ascii=True,
        ).encode())
    return ({"sha256": digest.hexdigest(), "entries": count,
             "logical_bytes": logical, "allocated_bytes": allocated}, portable.hexdigest())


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


MANAGED_WRITE_PROBE = """
base_dir = pathlib.Path(sys.executable).resolve().parent
tree = pathlib.Path(runtime).parent / 'managed/python'
assert base_dir.is_relative_to(tree)
assert pathlib.Path(sys.base_prefix) == tree
assert sys.version_info[:3] == (3, 12, 16)
assert os.statvfs("/").f_flag & os.ST_RDONLY
assert os.statvfs(base_dir).f_flag & os.ST_RDONLY
assert base_dir.stat().st_dev == pathlib.Path(runtime).stat().st_dev
try:
    (base_dir / ".ci-runtime-write-probe").touch(exist_ok=False)
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
else:
    raise AssertionError("consumer can write managed interpreter")
"""


def editable_version(source: Path) -> str:
    """Same static build contract and backend pin as verifier_editable_image."""
    for name in ("uv.toml", "setup.py", "setup.cfg"):
        path = source / name
        if path.exists() or path.is_symlink():
            raise ValueError("unsupported editable build override")
    metadata = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata.get("project")
    if (metadata.get("build-system") != BUILD_CONTRACT or not isinstance(project, dict)
            or project.get("name") != PROJECT_NAME or project.get("dynamic")
            or any(key in project for key in ("scripts", "gui-scripts", "entry-points"))
            or not isinstance(project.get("version"), str)):
        raise ValueError("unsupported editable project contract")
    return project["version"]


def backend_digest(directory: Path) -> str:
    root = directory.lstat()
    if (not stat.S_ISDIR(root.st_mode) or root.st_uid != 0 or root.st_mode & 0o022
            or {p.name for p in directory.iterdir()} != {BACKEND_WHEEL}):
        raise ValueError("unexpected backend directory")
    wheel = directory / BACKEND_WHEEL
    st = wheel.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022
            or st.st_nlink != 1 or st.st_dev != root.st_dev or not 0 < st.st_size <= 4 * 1024**2):
        raise ValueError("unsafe backend wheel")
    with wheel.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if digest != BACKEND_HASH:
        raise ValueError("backend wheel hash mismatch")
    return digest


def acquire_backend(root: Path, runtime: Path, directory: Path) -> str:
    directory.mkdir()
    requirements = root / "backend-requirements.txt"
    requirements.write_text(f"setuptools==84.2.1 --hash=sha256:{BACKEND_HASH}\n")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(root),
           "TMPDIR": str(root), "PIP_CONFIG_FILE": "/dev/null",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        if key in os.environ:
            env[key] = os.environ[key]
    _run([str(runtime / "bin/python"), "-B", "-m", "pip", "download",
          "--no-cache-dir", "--only-binary=:all:", "--no-deps", "--require-hashes",
          "--index-url", "https://pypi.org/simple", "--dest", str(directory),
          "-r", str(requirements)], root, env, 120)
    seal_runtime(directory)
    return backend_digest(directory)


def shared_hooks(site: Path) -> dict[str, str]:
    """Admit only exact known startup hooks; never run unknown shared .pth."""
    paths = {p.name for p in site.glob("*.pth")}
    unknown = paths - {"_virtualenv.pth", "a1_coverage.pth"}
    if unknown:
        raise ValueError(f"shared site requires unqualified .pth processing: {sorted(unknown)}")
    if "_virtualenv.pth" in paths:
        paths.add("_virtualenv.py")
    elif (site / "_virtualenv.py").exists() or (site / "_virtualenv.py").is_symlink():
        raise ValueError("unpaired virtualenv hook")
    pins = {}
    for name in sorted(paths):
        path = site / name
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or not 0 < st.st_size <= 16384):
            raise ValueError(f"unsafe shared hook: {name}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != SHARED_HOOK_PINS[name]:
            raise ValueError(f"shared hook hash mismatch: {name} sha256={digest}")
        pins[name] = digest
    return pins


def shared_site(runtime: Path, version: str = BASE_PYTHON_VERSION) -> Path:
    profile = abi_profile(version)
    minor = ".".join(profile["version"].split(".")[:2])
    site = runtime / f"lib/python{minor}/site-packages"
    if site.resolve(strict=True) != site or not site.is_dir():
        raise ValueError("unexpected shared site path")
    shared_hooks(site)
    return site


PRIVATE_HOOK_INSTALL = """
import hashlib
import json
import pathlib
import sys
import sysconfig
site = pathlib.Path(sys.argv[1])
pins = json.loads(sys.argv[2])
private = pathlib.Path(sysconfig.get_path('purelib'))
assert private.is_relative_to(sys.prefix)
assert site.is_absolute()
# The shared path is processed before a1_coverage.pth. Copy only fixed,
# content-verified startup files, not site-packages or arbitrary hooks.
for name, expected in pins.items():
    assert name in {'_virtualenv.pth', '_virtualenv.py', 'a1_coverage.pth'}
    data = (site / name).read_bytes()
    assert len(data) <= 16384 and hashlib.sha256(data).hexdigest() == expected
    with (private / name).open('xb') as f:
        f.write(data)
with (private / '_gateway_shared_runtime.pth').open('x', encoding='utf-8') as f:
    f.write(str(site) + '\\n')
"""


DISTRIBUTIONS_PROBE = """
import importlib.metadata as m
import json
import re
pairs = [(re.sub(r'[-_.]+', '-', d.metadata['Name']).lower(), d.version)
         for d in m.distributions()]
assert len({name for name, _ in pairs}) == len(pairs), 'duplicate distributions'
print(json.dumps(sorted(pairs)))
"""


def distribution_set(python: Path, cwd: Path, env: dict[str, str], uid: int) -> list[list[str]]:
    result = subprocess.check_output(
        [str(python), "-I", "-B", "-c", DISTRIBUTIONS_PROBE], cwd=cwd, env=env,
        user=uid, group=uid, extra_groups=[], timeout=30)
    value = json.loads(result)
    if not isinstance(value, list):
        raise ValueError("invalid distribution observation")
    return value


def editable_launch_cwd(source: Path, *, owner: int = 0) -> Path:
    cwd = source.parent
    observed = cwd.lstat()
    if (not cwd.is_absolute() or cwd.resolve(strict=True) != cwd
            or not stat.S_ISDIR(observed.st_mode) or observed.st_uid != owner
            or observed.st_mode & 0o022 or not observed.st_mode & 0o001):
        raise ValueError("editable requires trusted traversable scratch parent")
    return cwd


def private_editable(source: Path, runtime: Path, backend: Path, uid: int,
                     env: dict[str, str], label: str, *, interpreter: Path = PYTHON,
                     python_version: str = BASE_PYTHON_VERSION) -> Path:
    version = editable_version(source)
    site = shared_site(runtime, python_version)
    if not os.statvfs(site).f_flag & os.ST_RDONLY or not os.statvfs(backend).f_flag & os.ST_RDONLY:
        raise ValueError("editable requires read-only artifacts")
    backend_digest(backend)
    private = source / ".venv"
    home = Path(env["HOME"])
    # subprocess chdir precedes UID drop on this base; root deliberately
    # lacks DAC_OVERRIDE and must not enter the private mode-0700 HOME.
    # The unrelated root-owned scratch parent is traversable, not writable.
    cwd = editable_launch_cwd(source)
    uv = shutil.which("uv")
    if not uv or subprocess.check_output([uv, "--version"], text=True, timeout=10).split()[:2] != ["uv", UV_VERSION]:
        raise ValueError("unexpected editable uv toolchain")
    if private.exists() or private.is_symlink():
        raise ValueError("private environment already exists")
    baseline = distribution_set(runtime / "bin/python", cwd, env, uid)
    if not baseline or any(pair[0] == PROJECT_NAME for pair in baseline):
        raise ValueError("shared environment contains project or is empty")
    offline = dict(env, UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
                   UV_NO_PROGRESS="1", UV_CACHE_DIR=str(home / "uv-cache"))
    _run([str(interpreter), "-B", "-m", "venv", "--without-pip", str(private)],
         cwd, offline, 60, consumer_uid=uid)
    python = private / "bin/python"
    _run([uv, "pip", "install", "--offline", "--no-cache", "--no-config",
          "--no-index", "--no-deps", "--link-mode", "copy", "--find-links",
          str(backend), "--python", str(python), "--editable", str(source)],
         cwd, offline, 120, consumer_uid=uid)
    # Recreate only the verified startup hooks in private site-packages.
    # The root orchestrator never writes consumer-owned paths.
    hooks = shared_hooks(site)
    _run([str(python), "-I", "-B", "-c", PRIVATE_HOOK_INSTALL, str(site),
          json.dumps(hooks, sort_keys=True)], cwd, offline, 30, consumer_uid=uid)
    expected = sorted([*baseline, [PROJECT_NAME, version]])
    if distribution_set(python, cwd, offline, uid) != expected:
        raise ValueError("private editable distribution set differs")
    probe = """
import importlib.metadata as m
import json
import pathlib
import sys
import app
import pytest
from app.version import get_package_version
from app._ci_runtime_qualification_marker import IDENTITY
source, runtime, private = map(pathlib.Path, sys.argv[1:4])
version, label = sys.argv[4:]
d = m.distribution('agent-ssh-gateway')
assert d.version == version == get_package_version()
assert json.loads(d.read_text('direct_url.json')) == {'url': source.as_uri(), 'dir_info': {'editable': True}}
assert pathlib.Path(d.locate_file('')).is_relative_to(private)
assert pathlib.Path(app.__file__).resolve() == source / 'app/__init__.py'
assert pathlib.Path(pytest.__file__).resolve().is_relative_to(runtime)
assert sys.prefix == str(private) and IDENTITY == label
print('CI_RUNTIME_EDITABLE_METADATA_PASS', label, version, flush=True)
"""
    _run([str(python), "-I", "-B", "-c", probe, str(source), str(runtime),
          str(private), version, label], cwd, offline, 30, consumer_uid=uid)
    print("CI_RUNTIME_PRIVATE_HOOKS_PASS", label, json.dumps(hooks, sort_keys=True), flush=True)
    return python


# Only commands actually used by the current CI recipes. Never copy a
# shared generated script: its shebang points at the dependency-only venv.
CI_ENTRYPOINTS = {
    "pytest": "_pytest.config:_console_main",
    "coverage": "coverage.cmdline:main",
    "mypy": "mypy.__main__:console_entry",
    "pip-audit": "pip_audit._cli:audit",
}
PRIVATE_CLI_INSTALL = """
import importlib.metadata as m
import json
import os
import pathlib
import sys
entries = json.loads(sys.argv[1])
runtime = pathlib.Path(sys.argv[2])
private = pathlib.Path(sys.prefix)
python = private / 'bin/python'
assert pathlib.Path(sys.executable) == python
assert all(c not in str(python) for c in (' ', '\\n', '\\r'))
available = m.entry_points(group='console_scripts')
# Validate every requested entry before creating anything.
for name, target in entries.items():
    matches = [ep for ep in available if ep.name == name]
    assert len(matches) == 1 and matches[0].value == target, name
    assert not (private / 'bin' / name).exists()
    assert not (private / 'bin' / name).is_symlink()
ruff = runtime / 'bin/ruff'
assert not (private / 'bin/ruff').exists()
assert not (private / 'bin/ruff').is_symlink()
for name, target in entries.items():
    module, func = target.split(':')
    script = (f'#!{python} -B\\nimport sys\\n'
              f'assert sys.prefix == {str(private)!r}\\n'
              f'from {module} import {func}\\n'
              f'if __name__ == "__main__":\\n    sys.exit({func}())\\n')
    path = private / 'bin' / name
    with path.open('x', encoding='utf-8') as f:
        f.write(script)
    path.chmod(0o755)
(private / 'bin/ruff').symlink_to(ruff)
"""


def check_shared_ruff(runtime: Path, *, owner: int = 0) -> Path:
    binary = runtime / "bin/ruff"
    st = binary.lstat()
    if (binary.resolve(strict=True) != binary or not stat.S_ISREG(st.st_mode)
            or st.st_uid != owner or st.st_nlink != 1
            or st.st_mode & 0o022 or not st.st_mode & 0o001
            or st.st_dev != runtime.stat().st_dev
            or not os.statvfs(binary).f_flag & os.ST_RDONLY):
        raise ValueError("unqualified shared ruff binary")
    with binary.open("rb") as handle:
        if handle.read(4) != b"\x7fELF":
            raise ValueError("shared ruff is not ELF")
    return binary


def command_env(env: dict[str, str], private: Path, uv: Path) -> dict[str, str]:
    # No shared bin fallback: Python commands must run their private wrapper.
    return dict(env, PATH=f"{private / 'bin'}:{uv.parent}:/usr/bin:/bin",
                VIRTUAL_ENV=str(private), UV_PROJECT_ENVIRONMENT=str(private),
                UV_NO_SYNC="1", UV_FROZEN="1", UV_OFFLINE="1",
                UV_PYTHON_DOWNLOADS="never", UV_NO_PROGRESS="1",
                UV_CACHE_DIR=str(Path(env["HOME"]) / "uv-cache"))


def qualify_commands(source: Path, runtime: Path, python: Path, uid: int,
                     env: dict[str, str], label: str) -> None:
    uv_name = shutil.which("uv")
    if not uv_name:
        raise ValueError("missing CI uv")
    uv = Path(uv_name)
    private = python.parent.parent
    cwd = editable_launch_cwd(source)
    ruff = check_shared_ruff(runtime)
    offline = command_env(env, private, uv)
    baseline = distribution_set(python, cwd, offline, uid)
    _run([str(python), "-I", "-B", "-c", PRIVATE_CLI_INSTALL,
          json.dumps(CI_ENTRYPOINTS, sort_keys=True), str(runtime)],
         cwd, offline, 30, consumer_uid=uid)
    if (private / "bin/ruff").readlink() != ruff:
        raise ValueError("private ruff target mismatch")
    probe = """
import importlib.metadata as m
import pathlib
import sys
import app
assert sys.prefix == sys.argv[1]
assert pathlib.Path(sys.executable) == pathlib.Path(sys.argv[1]) / 'bin/python'
assert pathlib.Path(app.__file__).resolve().is_relative_to(sys.argv[2])
assert m.version('agent-ssh-gateway') == sys.argv[3]
"""
    version = editable_version(source)
    _run([str(uv), "run", "python", "-I", "-B", "-c", probe,
          str(private), str(source), version], source, offline, 30, consumer_uid=uid)
    # Exercise the actual canonical Makefile recipe with the same shard
    # floor override as CI, but a bounded tracked test subset.
    junit = source / "qualification-junit.xml"
    _run(["make", "test-unit", f"PYTEST_UNIT_TARGETS={' '.join(TESTS)}",
          "PYTEST_UNIT_COV_FAIL_UNDER=0", f"PYTEST_UNIT_ARGS=--junitxml={junit}"],
         source, offline, 120, consumer_uid=uid)
    _run([str(python), "-I", "-B", "-c",
          "import sys,xml.etree.ElementTree as ET;"
          "s=ET.parse(sys.argv[1]).getroot().findall('.//testsuite');"
          "assert s and sum(int(x.get('tests',0)) for x in s)==28;"
          "assert all(int(x.get(k,0))==0 for x in s for k in ('errors','failures','skipped'))",
          str(junit)], cwd, offline, 30, consumer_uid=uid)
    # An actual subprocess, using the private interpreter in isolated
    # mode, must create separate data via the copied coverage startup hook.
    config = source / "qualification-coveragerc"
    prefix = source / ".coverage.subprocess"
    _run([str(python), "-I", "-B", "-c",
          "import pathlib,sys; pathlib.Path(sys.argv[1]).open('x').write('[run]\\nparallel = true\\nsource = app\\n')",
          str(config)], cwd, offline, 30, consumer_uid=uid)
    coverage_env = dict(offline, COVERAGE_PROCESS_START=str(config), COVERAGE_FILE=str(prefix))
    _run([str(uv), "run", "python", "-I", "-B", "-c",
          "import subprocess,sys; subprocess.run([sys.executable,'-I','-B','-c',"
          "'from app._ci_runtime_qualification_marker import IDENTITY; assert IDENTITY'],check=True)"],
         source, coverage_env, 30, consumer_uid=uid)
    data = sorted(source.glob(".coverage.subprocess.*"))
    if not data or len(data) > 8:
        raise ValueError("coverage subprocess did not produce bounded data")
    combined = dict(offline, COVERAGE_FILE=str(source / ".coverage.combined"))
    _run([str(uv), "run", "coverage", "combine", "--keep", *map(str, data),
          str(source / ".coverage")], source, combined, 30, consumer_uid=uid)
    _run([str(uv), "run", "coverage", "report", "-m",
          "--include=*/app/_ci_runtime_qualification_marker.py", "--fail-under=100"],
         source, combined, 30, consumer_uid=uid)
    _run([str(uv), "run", "ruff", "check", "app/build_info.py", "app/circuit_breaker.py", *TESTS],
         source, offline, 30, consumer_uid=uid)
    _run([str(uv), "run", "mypy", "app/build_info.py", "app/circuit_breaker.py"],
         source, offline, 90, consumer_uid=uid)
    _run([str(uv), "run", "pip-audit", "--version"], source, offline, 30, consumer_uid=uid)
    if distribution_set(python, cwd, offline, uid) != baseline:
        raise ValueError("CI command execution changed private distribution set")
    _run([str(uv), "run", "python", "-I", "-B", "-c", probe,
          str(private), str(source), version], source, offline, 30, consumer_uid=uid)
    print("CI_RUNTIME_COMMAND_EQUIVALENCE_PASS", label, flush=True)


def private_allocated(private: Path) -> int:
    total = count = 0
    pending = [private]
    while pending:
        path = pending.pop()
        st = path.lstat()
        count += 1
        total += st.st_blocks * 512
        if total > PRIVATE_BUDGET or count > 2000:
            raise ValueError("private editable environment budget exceeded")
        if stat.S_ISDIR(st.st_mode):
            pending.extend(path.iterdir())
        elif not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            raise ValueError("unexpected private editable entry")
    return total


def _consumer(source: Path, runtime: Path, label: str, uid: int,
              previous_source: Path | None, *, readonly: bool = False,
              backend: Path | None = None, commands: bool = False,
              managed_tree: Path | None = None) -> None:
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
""" + (BASE_WRITE_PROBE if managed_tree is None else MANAGED_WRITE_PROBE) + """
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
    if backend is not None:
        python = str(private_editable(
            source, runtime, backend, uid, env, label,
            interpreter=PYTHON if managed_tree is None else managed_tree / "bin/python3.12",
            python_version=BASE_PYTHON_VERSION if managed_tree is None else MANAGED_PYTHON_VERSION))
    if commands:
        if backend is None:
            raise ValueError("command qualification requires private editable")
        qualify_commands(source, runtime, Path(python), uid, env, label)
    else:
        _run([python, "-B", "-m", "pytest", "-q", *TESTS],
             source, env, 120, consumer_uid=uid)
    if backend is not None:
        print("CI_RUNTIME_PRIVATE_ALLOCATED_BYTES", label, private_allocated(source / ".venv"), flush=True)
    elif (source / ".venv").exists():
        raise ValueError("consumer created a separate environment")


def produce_runtime(root: Path, source: Path, runtime: Path, interpreter: Path, *,
                    managed_tree: Path | None = None) -> tuple[dict[str, int | str], int]:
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
          "--no-config", "--no-cache", "--no-build", "--python", str(interpreter)],
         producer, env, 600)
    sealed_entries = seal_runtime(runtime)
    before = runtime_snapshot(runtime, interpreter=interpreter, managed_tree=managed_tree)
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


def volume_receipt(source: Path, snapshot: dict[str, int | str], interpreter: Path,
                   backend: str | None = None, *, target_version: str = BASE_PYTHON_VERSION,
                   observed_abi: dict[str, str] | None = None,
                   interpreter_snapshot: dict[str, int | str] | None = None,
                   reviewed_archive_sha256: str | None = None) -> str:
    profile = abi_profile(target_version)
    if observed_abi is not None:
        validate_target_abi(observed_abi, target_version)
    if target_version == MANAGED_PYTHON_VERSION:
        if observed_abi is None:
            raise ValueError("missing observed managed Python ABI")
        managed = managed_interpreter_identity(interpreter_snapshot, reviewed_archive_sha256)
    else:
        if interpreter_snapshot is not None or reviewed_archive_sha256 is not None:
            raise ValueError("managed interpreter identity on base ABI")
        managed = None
    payload = {"base": BASE, "interpreter": str(interpreter), "abi": profile,
               "uv": UV_VERSION, "lock": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
               "manifest": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
               "snapshot": snapshot, "install_mode": "dependency-only-dev-no-build"}
    if managed is not None:
        payload["managed_interpreter"] = managed
    if backend is not None:
        payload["backend_sha256"] = backend
        payload["install_mode"] = "shared-deps-private-editable"
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def portable_artifact_receipt(source: Path, runtime_sha256: str, backend_hash: str, *,
                              target_version: str,
                              managed_sha256: str | None = None) -> str:
    """Content identity for the fixed mount layout; not publication authority."""
    profile = abi_profile(target_version)
    if backend_hash != BACKEND_HASH:
        raise ValueError("unqualified portable backend")
    if re.fullmatch(r"[0-9a-f]{64}", runtime_sha256) is None:
        raise ValueError("invalid portable runtime digest")
    managed = None
    if target_version == MANAGED_PYTHON_VERSION:
        if managed_sha256 is None or re.fullmatch(r"[0-9a-f]{64}", managed_sha256) is None:
            raise ValueError("missing portable managed interpreter digest")
        managed = {"tree_sha256": managed_sha256, "archive_sha256": PYTHON312_ARCHIVE_SHA256,
                   "path": str(VOLUME_STORE / "managed/python")}
    elif managed_sha256 is not None:
        raise ValueError("unexpected portable managed interpreter on base ABI")
    payload = {"schema": "gateway-ci-portable-artifact-v1", "base": BASE, "uv": UV_VERSION,
               "abi": profile, "runtime_path": str(VOLUME_STORE / "runtime"),
               "runtime_sha256": runtime_sha256, "managed": managed,
               "manifest": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
               "lock": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
               "backend_sha256": backend_hash, "build_contract": BUILD_CONTRACT,
               "install_mode": "shared-deps-private-editable"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def observe_portable_artifact(source: Path, runtime: Path, interpreter: Path,
                              backend_hash: str, *, managed_tree: Path | None = None) -> str:
    runtime_hash = portable_tree_sha256(runtime, interpreter=interpreter, managed_tree=managed_tree)
    managed_hash = portable_tree_sha256(managed_tree) if managed_tree is not None else None
    return portable_artifact_receipt(
        source, runtime_hash, backend_hash, managed_sha256=managed_hash,
        target_version=MANAGED_PYTHON_VERSION if managed_tree is not None else BASE_PYTHON_VERSION,
    )


PUBLICATION_SCHEMA = "gateway-ci-runtime-publication-v1"
PUBLICATION_MARKER = "publication.json"
PUBLICATION_PENDING = ".publication.pending"
PUBLICATION_MAX_BYTES = 4096


def _publication_payload(target_version: str) -> set[str]:
    abi_profile(target_version)
    return ({"runtime", "backend", "managed"} if target_version == MANAGED_PYTHON_VERSION
            else {"runtime", "backend"})


def publication_key(source: Path, *, target_version: str = BASE_PYTHON_VERSION) -> str:
    """Versioned producer inputs, not an observed artifact identity."""
    payload: dict[str, object] = {
        "schema": PUBLICATION_SCHEMA, "trust_domain": PROJECT_NAME,
        "base": BASE, "abi": abi_profile(target_version), "uv": UV_VERSION,
        "manifest": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
        "lock": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
        "backend_sha256": BACKEND_HASH, "build_contract": BUILD_CONTRACT,
        "runtime_path": str(VOLUME_STORE / "runtime"),
        "backend_path": str(VOLUME_STORE / "backend"),
        "install_recipe": "frozen-dev-dependency-only-copy-no-build-no-cache-no-config",
    }
    if target_version == MANAGED_PYTHON_VERSION:
        payload["managed"] = {"archive_sha256": PYTHON312_ARCHIVE_SHA256,
                              "archive_url": PYTHON312_CATALOG_URL,
                              "path": str(VOLUME_STORE / "managed/python")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _publication_directory(store: Path) -> int:
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_publication_directory(store, fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_publication_directory(store: Path, fd: int) -> None:
    st = os.fstat(fd)
    current = store.lstat()
    if (not stat.S_ISDIR(current.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & 0o022 or (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino)):
        raise ValueError("unsafe or changed publication directory")


def _publication_entries(fd: int) -> set[str]:
    names = set()
    with os.scandir(fd) as entries:
        for entry in entries:
            names.add(entry.name)
            if len(names) > 4:
                raise ValueError("publication entry budget exceeded")
    return names


def _publication_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _check_publication_payload(fd: int, payload_names: set[str]) -> None:
    parent = os.fstat(fd)
    for name in payload_names:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISDIR(st.st_mode) or st.st_dev != parent.st_dev
                or st.st_uid != parent.st_uid or st.st_mode & 0o022):
            raise ValueError("unsafe publication payload directory")
    if "managed" in payload_names:
        managed_fd = os.open("managed", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            if _publication_entries(managed_fd) != {"python"}:
                raise ValueError("unexpected managed publication entries")
        finally:
            os.close(managed_fd)


def _read_publication(fd: int, key: str, target_version: str) -> tuple[str, str]:
    payload_names = _publication_payload(target_version)
    if _publication_entries(fd) != payload_names | {PUBLICATION_MARKER}:
        raise ValueError("incomplete or unexpected publication entries")
    _check_publication_payload(fd, payload_names)
    marker_fd = os.open(PUBLICATION_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(marker_fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or st.st_uid != os.geteuid() or st.st_dev != os.fstat(fd).st_dev
                or st.st_mode & 0o222 or not 0 < st.st_size <= PUBLICATION_MAX_BYTES):
            raise ValueError("unsafe publication marker")
        raw = handle.read(PUBLICATION_MAX_BYTES + 1)
        after = os.stat(PUBLICATION_MARKER, dir_fd=fd, follow_symlinks=False)
        if (len(raw) != st.st_size or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("publication marker changed")
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or set(payload) != {"schema", "key", "local", "portable"}
            or payload["schema"] != PUBLICATION_SCHEMA or payload["key"] != key
            or not _publication_digest(key)):
        raise ValueError("publication schema or key mismatch")
    local, portable = payload["local"], payload["portable"]
    if not _publication_digest(local) or not _publication_digest(portable):
        raise ValueError("invalid publication receipt")
    return str(local), str(portable)


@contextmanager
def _publication_lock(store: Path, *, exclusive: bool, timeout: float = 720) -> Iterator[int]:
    """Cooperative lease on the stable volume directory, not on a replaceable file."""
    if not 0 < timeout <= 720:
        raise ValueError("invalid publication lock timeout")
    fd = _publication_directory(store)
    try:
        deadline = time.monotonic() + timeout
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("publication lock timeout") from None
                time.sleep(min(0.05, remaining))
        _check_publication_directory(store, fd)
        yield fd
        _check_publication_directory(store, fd)
    finally:
        os.close(fd)


@contextmanager
def publication_lease(store: Path, key: str, *, target_version: str = BASE_PYTHON_VERSION,
                      timeout: float = 720) -> Iterator[tuple[str, str]]:
    """Pin a verified publication while its synchronous consumer is active.

    All cooperating writers and future retention logic must take the same
    exclusive lock. This does not prove detached child or Docker mount lifetime.
    """
    with _publication_lock(store, exclusive=False, timeout=timeout) as fd:
        receipt = _read_publication(fd, key, target_version)
        yield receipt
        if _read_publication(fd, key, target_version) != receipt:
            raise ValueError("publication changed during consumer")


def read_publication(store: Path, key: str, *,
                     target_version: str = BASE_PYTHON_VERSION) -> tuple[str, str]:
    with publication_lease(store, key, target_version=target_version) as receipt:
        return receipt


def reopen_publication(store: Path, key: str, expected: tuple[str, str],
                       observe: Callable[[], tuple[str, str]], *,
                       target_version: str = BASE_PYTHON_VERSION,
                       timeout: float = 720) -> tuple[str, str]:
    """Warm-only independent admission: never create or repair a missing artifact."""
    with _publication_lock(store, exclusive=True, timeout=timeout) as fd:
        if _read_publication(fd, key, target_version) != expected:
            raise ValueError("reopen publication receipt mismatch")
        if observe() != expected or _read_publication(fd, key, target_version) != expected:
            raise ValueError("observed reopen publication receipt mismatch")
        return expected


def probe_consumer_lease(store: Path) -> None:
    """An independent process can share the pin, but cannot take the writer lock."""
    st = store.lstat()
    code = """
import fcntl
import os
import sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) != (int(sys.argv[2]), int(sys.argv[3])):
        raise RuntimeError("lease inode changed")
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    # This descriptor is independently opened, not inherited from the parent.
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise RuntimeError("exclusive publication lock unexpectedly acquired")
finally:
    os.close(fd)
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(store), str(st.st_dev),
                    str(st.st_ino)], timeout=10, check=True)


def publish_once(store: Path, key: str, build: Callable[[], tuple[str, str]],
                 observe: Callable[[], tuple[str, str]], *,
                 timeout: float = 720,
                 target_version: str = BASE_PYTHON_VERSION) -> tuple[str, str, str]:
    """Cooperating producers on one disposable local volume; never repair or prune.

    The volume directory itself is the stable lock inode. The marker is
    published last; persist intent before calling the builder, even an empty
    interrupted build is not a cache miss.
    This is not a distributed lease or a power-loss durability guarantee.
    """
    if not _publication_digest(key) or not 0 < timeout <= 720:
        raise ValueError("invalid publication key or timeout")
    payload_names = _publication_payload(target_version)
    with _publication_lock(store, exclusive=True, timeout=timeout) as fd:
        if _publication_entries(fd):
            receipts = _read_publication(fd, key, target_version)
            if observe() != receipts or _read_publication(fd, key, target_version) != receipts:
                raise ValueError("observed publication receipt mismatch")
            _check_publication_directory(store, fd)
            return "reused", *receipts
        # A producer may die before creating its first payload or while an
        # installer child still runs. Keep the intent even in that case.
        marker_fd = os.open(PUBLICATION_PENDING, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600, dir_fd=fd)
        with os.fdopen(marker_fd, "wb") as handle:
            handle.write(json.dumps({"schema": PUBLICATION_SCHEMA, "key": key,
                                     "state": "building"},
                                    sort_keys=True, separators=(",", ":")).encode())
            handle.flush()
            os.fsync(handle.fileno())
            os.fsync(fd)
            local, portable = build()
            _check_publication_directory(store, fd)
            if _publication_entries(fd) != payload_names | {PUBLICATION_PENDING}:
                raise ValueError("incomplete publication payload")
            _check_publication_payload(fd, payload_names)
            if not _publication_digest(local) or not _publication_digest(portable):
                raise ValueError("invalid publication receipt")
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"schema": PUBLICATION_SCHEMA, "key": key,
                                     "local": local, "portable": portable},
                                    sort_keys=True, separators=(",", ":")).encode())
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
            current = os.stat(PUBLICATION_PENDING, dir_fd=fd, follow_symlinks=False)
            held = os.fstat(handle.fileno())
            if ((current.st_dev, current.st_ino) != (held.st_dev, held.st_ino)
                    or held.st_nlink != 1):
                raise ValueError("publication intent changed")
            os.rename(PUBLICATION_PENDING, PUBLICATION_MARKER, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
        _check_publication_directory(store, fd)
        if _read_publication(fd, key, target_version) != (local, portable):
            raise ValueError("publication receipt changed")
        return "published", local, portable


def qualify_publication(store: Path, key: str, build: Callable[[], tuple[str, str]],
                        observe: Callable[[], tuple[str, str]], *,
                        target_version: str = BASE_PYTHON_VERSION) -> None:
    barrier = Barrier(2)

    def request() -> tuple[str, str, str]:
        barrier.wait(timeout=10)
        return publish_once(store, key, build, observe, target_version=target_version)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(request) for _ in range(2)]
        results = [future.result() for future in futures]
    if (sorted(result[0] for result in results) != ["published", "reused"]
            or results[0][1:] != results[1][1:]):
        raise ValueError("single-flight publication qualification failed")
    _, local, portable = results[0]
    print("CI_RUNTIME_PUBLICATION_SINGLE_FLIGHT_PASS", key, local, portable, flush=True)
    print("CI_RUNTIME_VOLUME_RECEIPT", local, flush=True)
    print("CI_RUNTIME_PORTABLE_RECEIPT", portable, flush=True)


def qualify_single_flight(root: Path, source: Path, interpreter: Path) -> None:
    store = VOLUME_STORE
    runtime, backend = store / "runtime", store / "backend"
    key = publication_key(source)

    def observe() -> tuple[str, str]:
        snapshot = runtime_snapshot(runtime, interpreter=interpreter)
        build_hash = backend_digest(backend)
        return (volume_receipt(source, snapshot, interpreter, build_hash),
                observe_portable_artifact(source, runtime, interpreter, build_hash))

    def build() -> tuple[str, str]:
        before, sealed = produce_runtime(root, source, runtime, interpreter)
        build_hash = acquire_backend(root, runtime, backend)
        local = volume_receipt(source, before, interpreter, build_hash)
        portable = observe_portable_artifact(source, runtime, interpreter, build_hash)
        print(json.dumps({"result": "CI_RUNTIME_VOLUME_PRODUCED", "runtime": before,
                          "sealed_entries": sealed, "dependency_installations": 1}), flush=True)
        return local, portable

    qualify_publication(store, key, build, observe)


def volume_phase(mode: str, root: Path, source: Path, interpreter: Path,
                 mounts: list[str], args: list[str]) -> None:
    store = VOLUME_STORE
    runtime = store / "runtime"
    commands = mode == "consume-commands"
    if commands:
        mode = "consume-editable"
    editable = mode in ("produce-editable", "consume-editable")
    if editable:
        mode = mode.removesuffix("-editable")
        editable_version(source)
    backend = store / "backend"
    volume_mount_check(store, mounts, readonly=mode == "consume")
    if mode == "produce":
        if args or any(store.iterdir()):
            raise ValueError("producer requires an empty private volume")
        if editable:
            qualify_single_flight(root, source, interpreter)
            return
        before, sealed = produce_runtime(root, source, runtime, interpreter)
        receipt = volume_receipt(source, before, interpreter)
        print("CI_RUNTIME_VOLUME_RECEIPT", receipt, flush=True)
        print(json.dumps({"result": "CI_RUNTIME_VOLUME_PRODUCED", "runtime": before,
                          "sealed_entries": sealed, "dependency_installations": 1}), flush=True)
        return
    if mode != "consume" or len(args) != (3 if commands else 2) or args[0] not in ("source-a", "source-b"):
        raise ValueError("invalid volume phase")
    label, expected = args[:2]
    expected_portable = args[2] if commands else None
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("invalid producer receipt")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("consumer network is not isolated")
    if any(key.lower().endswith("_proxy") and value for key, value in os.environ.items()):
        raise ValueError("consumer inherited proxy configuration")
    with (publication_lease(store, publication_key(source)) if editable else nullcontext(None)) as published:
        if editable:
            if published is None or published[0] != expected or (commands and published[1] != expected_portable):
                raise ValueError("publication receipt mismatch")
            probe_consumer_lease(store)
            print("CI_RUNTIME_CONSUMER_LEASE_PASS", label, flush=True)
        elif set(x.name for x in store.iterdir()) != {"runtime"}:
            raise ValueError("unexpected volume entries")
        probe_readonly_volume(store)
        before = runtime_snapshot(runtime, interpreter=interpreter)
        build_hash = backend_digest(backend) if editable else None
        if volume_receipt(source, before, interpreter, build_hash) != expected:
            raise ValueError("producer receipt mismatch")
        if commands and (build_hash is None or observe_portable_artifact(
                source, runtime, interpreter, build_hash) != expected_portable):
            raise ValueError("portable artifact receipt mismatch")
        _consumer(source, runtime, label, CONSUMER_UIDS[("source-a", "source-b").index(label)],
                  None, readonly=True, backend=backend if editable else None, commands=commands)
        after = runtime_snapshot(runtime, interpreter=interpreter)
        after_build = backend_digest(backend) if editable else None
        if after != before or volume_receipt(source, after, interpreter, after_build) != expected:
            raise ValueError("dependency runtime changed after isolated consumer")
        if commands:
            if after_build is None or observe_portable_artifact(
                    source, runtime, interpreter, after_build) != expected_portable:
                raise ValueError("portable artifact changed after consumer")
    if commands:
        print("CI_RUNTIME_PORTABLE_CONSUMER_PASS", label, expected_portable, flush=True)
    print("CI_RUNTIME_VOLUME_CONSUMER_PASS", label, expected, flush=True)


PYTHON312_KEY = "cpython-3.12.16-linux-x86_64-gnu"


# Bounds apply before decompression, during tar parsing (including headers
# and PAX metadata), and to the extracted regular-file payload separately.
MAX_PYTHON_ARCHIVE_BYTES = 64 * 1024**2
MAX_PYTHON_TAR_BYTES = 320 * 1024**2
MAX_PYTHON_TREE_BYTES = 256 * 1024**2
MAX_PYTHON_TREE_ENTRIES = 20000


class BoundedTarReader(io.RawIOBase):
    def __init__(self, stream: gzip.GzipFile, limit: int):
        super().__init__()
        self.stream = stream
        self.remaining = limit

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            raise ValueError("unbounded Python tar read")
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError("Python tar expansion budget exceeded")
        return data


def _archive_identity(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode,
            st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def unpack_python312_archive(archive_path: Path, destination: Path,
                             expected_sha256: str, *, owner: int = 0) -> dict[str, int | str]:
    """Prepare a fresh interpreter tree; never acquire or execute an interpreter.

    The caller must supply a separately reviewed, exact upstream pin. A failure
    retains only the disposable partial destination, not an admitted runtime.
    """
    if re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise ValueError("missing reviewed Python archive SHA-256")
    if destination.exists() or destination.is_symlink():
        raise ValueError("Python archive destination must be fresh")
    parent = destination.parent
    parent_stat = parent.lstat()
    if (parent.resolve(strict=True) != parent or not stat.S_ISDIR(parent_stat.st_mode)
            or parent_stat.st_uid != owner or parent_stat.st_mode & 0o022):
        raise ValueError("untrusted Python archive destination parent")
    fd = os.open(archive_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        observed = os.fstat(handle.fileno())
        if (not stat.S_ISREG(observed.st_mode) or observed.st_uid != owner
                or observed.st_nlink != 1 or observed.st_mode & 0o022
                or not 0 < observed.st_size <= MAX_PYTHON_ARCHIVE_BYTES):
            raise ValueError("unsafe Python archive file")
        if hashlib.file_digest(handle, "sha256").hexdigest() != expected_sha256:
            raise ValueError("Python archive SHA-256 mismatch")
        if _archive_identity(os.fstat(handle.fileno())) != _archive_identity(observed):
            raise ValueError("Python archive changed before extraction")
        handle.seek(0)
        destination.mkdir(mode=0o755)
        destination.chmod(0o755)
        seen: dict[str, str] = {}
        nodes: set[Path] = set()
        links: list[tuple[Path, str]] = []
        total = 0
        with gzip.GzipFile(fileobj=handle, mode="rb") as decompressed:
            reader = BoundedTarReader(decompressed, MAX_PYTHON_TAR_BYTES)
            with tarfile.open(fileobj=reader, mode="r|") as archive:
                for member in archive:
                    name = member.name
                    path = Path(name)
                    if (not path.parts or path.parts[0] != "python"
                            or path.is_absolute() or path.as_posix() != name.rstrip("/")
                            or ".." in path.parts or name in seen or len(name) > 1024
                            or "\\" in name or "\x00" in name
                            or len(path.parts) > 32):
                        raise ValueError("unsafe Python archive member path")
                    # Count implicit directories before creating them as well.
                    nodes.update((path, *(a for a in path.parents if a.parts)))
                    if len(nodes) > MAX_PYTHON_TREE_ENTRIES:
                        raise ValueError("Python archive entry budget exceeded")
                    if any(seen.get(a.as_posix()) in {"file", "link"} for a in path.parents):
                        raise ValueError("Python archive member has non-directory ancestor")
                    target = destination / path
                    if member.mode & 0o7000 or member.sparse is not None or member.size < 0:
                        raise ValueError("unsafe Python archive member metadata")
                    if member.isdir():
                        if member.size:
                            raise ValueError("Python archive directory has payload")
                        target.mkdir(parents=True, exist_ok=True, mode=0o755)
                        seen[name] = "dir"
                    elif member.isfile():
                        total += member.size
                        if total > MAX_PYTHON_TREE_BYTES:
                            raise ValueError("Python archive payload budget exceeded")
                        target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                        payload = archive.extractfile(member)
                        if payload is None:
                            raise ValueError("Python archive payload missing")
                        with payload, target.open("xb") as output:
                            shutil.copyfileobj(payload, output, length=65536)
                        if target.stat().st_size != member.size:
                            raise ValueError("Python archive payload length mismatch")
                        target.chmod(0o755 if member.mode & 0o111 else 0o644)
                        seen[name] = "file"
                    elif member.issym():
                        link = member.linkname
                        resolved = posixpath.normpath(posixpath.join(path.parent.as_posix(), link))
                        if (member.size or not link or len(link) > 1024
                                or link.startswith("/") or "\\" in link or "\x00" in link
                                or not (resolved == "python" or resolved.startswith("python/"))
                                or target.exists() or target.is_symlink()):
                            raise ValueError("unsafe Python archive symlink")
                        target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                        links.append((target, link))
                        seen[name] = "link"
                    else:
                        raise ValueError("Python archive special or hardlinked entry")
                # Drain the tar stream buffer before closing; a zero header
                # must not conceal a second payload in already-read bytes.
                while chunk := archive.fileobj.read(65536):
                    if any(chunk):
                        raise ValueError("nonzero trailing Python tar data")
            # Consume remaining bytes to validate the gzip trailer and bound
            # any hidden trailing decompression, even after the tar terminator.
            while chunk := reader.read(65536):
                if any(chunk):
                    raise ValueError("nonzero trailing Python tar data")
        for target, link in links:
            target.symlink_to(link)
        tree = destination / "python"
        for target, _ in links:
            try:
                resolved_path = target.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValueError("unresolved Python archive symlink") from exc
            if not resolved_path.is_relative_to(tree):
                raise ValueError("Python archive symlink escapes interpreter tree")
        executable = tree / "bin/python3.12"
        if (not executable.is_file() or not executable.resolve(strict=True).is_relative_to(tree)
                or not executable.stat().st_mode & 0o111):
            raise ValueError("Python archive lacks executable interpreter")
        if not (tree / "lib/python3.12/os.py").is_file():
            raise ValueError("Python archive lacks standard library")
        if (_archive_identity(os.fstat(handle.fileno())) != _archive_identity(observed)
                or _archive_identity(archive_path.lstat()) != _archive_identity(observed)):
            raise ValueError("Python archive changed during extraction")
        # Inherited default ACLs can widen mkdir modes despite umask.
        # Normalize only the freshly extracted, preflighted private tree.
        seal_runtime(tree, owner=owner)
        snapshot = runtime_snapshot(tree, owner=owner)
        return {"archive_sha256": expected_sha256, **snapshot}


def select_python312_catalog(rows: object) -> str:
    """Select one exact native catalog entry, never a caller-provided mirror."""
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid native Python catalog")
    matches = [row for row in rows if row.get("key") == PYTHON312_KEY]
    if len(matches) != 1:
        raise ValueError("native Python 3.12 catalog entry is missing or ambiguous")
    row = matches[0]
    expected = {"version": "3.12.16", "implementation": "cpython", "os": "linux",
                "arch": "x86_64", "libc": "gnu", "variant": "default",
                "path": None, "symlink": None}
    if any(key not in row or row[key] != value for key, value in expected.items()):
        raise ValueError("native Python catalog identity mismatch")
    url = row.get("url")
    # uv's catalog can use the Astral release redirector or original release
    # origin. Require the exact version, arch, archive form and same build date.
    pattern = (r"https://(?:releases\.astral\.sh/github/python-build-standalone|"
               r"github\.com/astral-sh/python-build-standalone)/releases/download/"
               r"([0-9]{8})/cpython-3\.12\.16(?:%2B|\+)\1-x86_64-unknown-linux-gnu"
               r"-install_only(?:_stripped)?\.tar\.gz")
    if not isinstance(url, str) or re.fullmatch(pattern, url) is None:
        raise ValueError("unqualified native Python catalog URL")
    return url


PYTHON312_CATALOG_URL = (
    "https://releases.astral.sh/github/python-build-standalone/releases/download/"
    "20261026/cpython-3.12.16%2B20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
)
# Untrusted corroboration only. The diagnostic must independently reveal the
# expected digest from the existing native uv built-in download catalog.
PYTHON312_CROSSCHECK = "ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20"


# Pin confirmed by native uv's own negative checksum diagnostic in CI31654
# and accepted by the runner owner (Infra #956 event 77411).
PYTHON312_ARCHIVE_SHA256 = PYTHON312_CROSSCHECK
RELEASE_HOSTS = frozenset({"releases.astral.sh", "github.com",
                           "release-assets.githubusercontent.com", "objects.githubusercontent.com"})


def validate_release_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in RELEASE_HOSTS
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443) or parts.fragment):
        raise ValueError("unqualified Python release redirect")


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes],
                         code: int, msg: str, headers: http.client.HTTPMessage,
                         newurl: str) -> urllib.request.Request | None:
        validate_release_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def acquire_python312_archive(root: Path) -> Path:
    """Acquire one exact pinned artifact via the existing CI network."""
    validate_release_url(PYTHON312_CATALOG_URL)
    path = root / "python312.tar.gz"
    opener = urllib.request.build_opener(ReleaseRedirect())
    request = urllib.request.Request(PYTHON312_CATALOG_URL, headers={
        "User-Agent": "gateway-ci-runtime-qualification/1",
        "Accept-Encoding": "identity",
    })
    total = 0
    digest = hashlib.sha256()
    with opener.open(request, timeout=30) as response:
        validate_release_url(response.geturl())
        if response.status != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
            raise ValueError("unexpected Python release response")
        length = response.headers.get("Content-Length")
        if length is not None and (not length.isdecimal() or not 0 < int(length) <= MAX_PYTHON_ARCHIVE_BYTES):
            raise ValueError("Python archive transfer budget exceeded")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            while chunk := response.read(65536):
                total += len(chunk)
                if total > MAX_PYTHON_ARCHIVE_BYTES:
                    raise ValueError("Python archive transfer budget exceeded")
                digest.update(chunk)
                output.write(chunk)
    if total == 0 or (length is not None and total != int(length)):
        raise ValueError("Python archive transfer length mismatch")
    if digest.hexdigest() != PYTHON312_ARCHIVE_SHA256:
        raise ValueError("Python archive download SHA-256 mismatch")
    print("CI_RUNTIME_PYTHON312_DOWNLOAD_PASS", total, digest.hexdigest(), flush=True)
    return path


def managed_tree_snapshot(store: Path) -> dict[str, int | str]:
    tree = store / "managed" / "python"
    return managed_interpreter_identity({
        "archive_sha256": PYTHON312_ARCHIVE_SHA256,
        **runtime_snapshot(tree),
    }, PYTHON312_ARCHIVE_SHA256)


def stable_managed_identity(snapshot: dict[str, int | str]) -> dict[str, int | str]:
    identity = managed_interpreter_identity(snapshot, PYTHON312_ARCHIVE_SHA256)
    # st_blocks is accounting, not content identity. Delayed allocation,
    # writeback and filesystem bookkeeping may change it without a write
    # to the file by a consumer. Keep its bounded measurement in evidence.
    del identity["allocated_bytes"]
    return identity


def verify_managed_unchanged(before: dict[str, int | str], after: dict[str, int | str],
                             phase: str) -> None:
    if before != after:
        print("CI_RUNTIME_PYTHON312_SNAPSHOT_DIFF", phase,
              json.dumps({"before": before, "after": after}, sort_keys=True), flush=True)
    if stable_managed_identity(before) != stable_managed_identity(after):
        raise ValueError(f"managed interpreter identity changed during {phase}")


def interpreter_receipt(snapshot: dict[str, int | str]) -> str:
    payload = {"base": BASE, "uv": UV_VERSION, "url": PYTHON312_CATALOG_URL,
               "abi": abi_profile(MANAGED_PYTHON_VERSION),
               "interpreter": stable_managed_identity(snapshot)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


MANAGED_ABI_PROBE = """
import ctypes
import json
import os
import pathlib
import platform
import sqlite3
import ssl
import sys
import sysconfig
tree = pathlib.Path(sys.argv[1])
assert os.geteuid() == int(sys.argv[2]) == os.getegid()
assert pathlib.Path(sys.executable).resolve().is_relative_to(tree)
assert pathlib.Path(sys.base_prefix) == tree
assert pathlib.Path(ssl.__file__).resolve().is_relative_to(tree)
assert sqlite3.connect(':memory:').execute('select 1').fetchone() == (1,)
assert ctypes.CDLL(None)
libc, libc_version = platform.libc_ver()
print(json.dumps({'implementation': sys.implementation.name,
                  'version': platform.python_version(), 'machine': platform.machine(),
                  'libc': libc, 'libc_version': libc_version,
                  'soabi': sysconfig.get_config_var('SOABI')}, sort_keys=True))
"""


def probe_managed_interpreter(root: Path, tree: Path, uid: int, *, readonly: bool) -> None:
    python = tree / "bin/python3.12"
    home = root / "managed-home"
    home.mkdir(mode=0o700)
    os.chown(home, uid, uid)
    env = {"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
           "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    raw = subprocess.check_output(
        [str(python), "-I", "-B", "-c", MANAGED_ABI_PROBE, str(tree), str(uid)],
        cwd=root, env=env, user=uid, group=uid, extra_groups=[], timeout=30)
    validate_target_abi(json.loads(raw), MANAGED_PYTHON_VERSION)
    if readonly:
        private = home / "venv"
        _run([str(python), "-B", "-m", "venv", "--without-pip", str(private)],
             root, env, 60, consumer_uid=uid)
        probe = """
import errno, os, pathlib, socket, sys
tree, private = map(pathlib.Path, sys.argv[1:3])
assert sys.prefix == str(private) and sys.base_prefix == str(tree)
assert sys.version_info[:3] == (3, 12, 16)
assert os.geteuid() == int(sys.argv[3])
assert pathlib.Path(sys.executable).resolve().is_relative_to(tree)
assert os.statvfs(tree).f_flag & os.ST_RDONLY
assert {name for _, name in socket.if_nameindex()} == {'lo'}
try:
    (tree / 'consumer-write-probe').touch(exist_ok=False)
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
else:
    raise AssertionError('managed interpreter write accepted')
"""
        _run([str(private / "bin/python"), "-I", "-B", "-c", probe,
              str(tree), str(private), str(uid)], root, env, 30, consumer_uid=uid)
        # Root deliberately lacks DAC_OVERRIDE; measure no private HOME
        # from here. The consumer's tmpfs is removed with its container.
    print("CI_RUNTIME_PYTHON312_ABI_PASS", uid, json.dumps(abi_profile(MANAGED_PYTHON_VERSION)),
          flush=True)


def managed_interpreter_phase(mode: str, root: Path, mounts: list[str], args: list[str]) -> None:
    store = VOLUME_STORE
    tree = store / "managed" / "python"
    readonly = mode == "consume-python312"
    volume_mount_check(store, mounts, readonly=readonly)
    if mode == "produce-python312":
        if args or any(store.iterdir()):
            raise ValueError("managed producer requires empty private volume")
        path = acquire_python312_archive(root)
        before = unpack_python312_archive(path, store / "managed", PYTHON312_ARCHIVE_SHA256)
        verify_managed_unchanged(before, managed_tree_snapshot(store), "before ABI probe")
        probe_managed_interpreter(root, tree, CONSUMER_UIDS[0], readonly=False)
        after = managed_tree_snapshot(store)
        verify_managed_unchanged(before, after, "producer ABI probe")
        receipt = interpreter_receipt(after)
        print("CI_RUNTIME_VOLUME_RECEIPT", receipt, flush=True)
        print("CI_RUNTIME_PYTHON312_PRODUCED", json.dumps(after, sort_keys=True), flush=True)
        return
    if not readonly or len(args) != 2 or args[0] not in ("source-a", "source-b"):
        raise ValueError("invalid managed consumer phase")
    label, expected = args
    if re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("invalid managed receipt")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("managed consumer network is not isolated")
    if any(key.lower().endswith("_proxy") and value for key, value in os.environ.items()):
        raise ValueError("managed consumer inherited proxy configuration")
    if ({p.name for p in store.iterdir()} != {"managed"}
            or {p.name for p in (store / "managed").iterdir()} != {"python"}):
        raise ValueError("unexpected managed volume entries")
    probe_readonly_volume(store)
    before = managed_tree_snapshot(store)
    if interpreter_receipt(before) != expected:
        raise ValueError("managed interpreter producer receipt mismatch")
    probe_managed_interpreter(root, tree, CONSUMER_UIDS[("source-a", "source-b").index(label)], readonly=True)
    verify_managed_unchanged(before, managed_tree_snapshot(store), label)
    print("CI_RUNTIME_PYTHON312_CONSUMER_PASS", label, expected, flush=True)


def managed_dependency_identity(snapshot: dict[str, int | str]) -> dict[str, int | str]:
    if set(snapshot) != {"sha256", "entries", "logical_bytes", "allocated_bytes"}:
        raise ValueError("incomplete managed dependency snapshot")
    digest = snapshot["sha256"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid managed dependency digest")
    for key, maximum in (("entries", MAX_RUNTIME_ENTRIES), ("logical_bytes", MAX_RUNTIME_BYTES),
                         ("allocated_bytes", MAX_RUNTIME_BYTES)):
        value = snapshot[key]
        if type(value) is not int or not 0 < value <= maximum:
            raise ValueError("invalid managed dependency budget")
    return {k: v for k, v in snapshot.items() if k != "allocated_bytes"}


def managed_dependency_receipt(source: Path, dependencies: dict[str, int | str],
                               managed: dict[str, int | str], backend_hash: str) -> str:
    if backend_hash != BACKEND_HASH:
        raise ValueError("unqualified backend")
    return hashlib.sha256(json.dumps({
        "interpreter_receipt": interpreter_receipt(managed),
        "dependencies": managed_dependency_identity(dependencies),
        "manifest": hashlib.sha256((source / "pyproject.toml").read_bytes()).hexdigest(),
        "lock": hashlib.sha256((source / "uv.lock").read_bytes()).hexdigest(),
        "backend_sha256": backend_hash,
        "install_mode": "managed-shared-deps-private-editable",
    }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def managed_dependency_phase(mode: str, root: Path, source: Path,
                             mounts: list[str], args: list[str]) -> None:
    store = VOLUME_STORE
    tree = store / "managed/python"
    python = tree / "bin/python3.12"
    runtime = store / "runtime"
    backend = store / "backend"
    readonly = mode == "consume-managed-commands"
    volume_mount_check(store, mounts, readonly=readonly)
    editable_version(source)
    key = publication_key(source, target_version=MANAGED_PYTHON_VERSION)
    if mode == "produce-managed-editable":
        if args or any(store.iterdir()):
            raise ValueError("managed dependency producer requires empty volume")
        def build() -> tuple[str, str]:
            archive = acquire_python312_archive(root)
            managed = unpack_python312_archive(archive, store / "managed", PYTHON312_ARCHIVE_SHA256)
            verify_managed_unchanged(managed, managed_tree_snapshot(store), "before managed ABI")
            probe_managed_interpreter(root, tree, CONSUMER_UIDS[0], readonly=False)
            verify_managed_unchanged(managed, managed_tree_snapshot(store), "after managed ABI")
            deps, sealed = produce_runtime(root, source, runtime, python, managed_tree=tree)
            build_hash = acquire_backend(root, runtime, backend)
            verify_managed_unchanged(managed, managed_tree_snapshot(store), "dependency production")
            after_deps = runtime_snapshot(runtime, interpreter=python, managed_tree=tree)
            if managed_dependency_identity(deps) != managed_dependency_identity(after_deps):
                raise ValueError("managed dependencies changed during backend acquisition")
            receipt = managed_dependency_receipt(source, after_deps, managed, build_hash)
            portable = observe_portable_artifact(source, runtime, python, build_hash, managed_tree=tree)
            print("CI_RUNTIME_MANAGED_DEPENDENCIES_PRODUCED", json.dumps({
                "interpreter": managed, "runtime": after_deps, "sealed_entries": sealed,
                "dependency_installations": 1, "interpreter_downloads": 1,
            }, sort_keys=True), flush=True)
            return receipt, portable

        def observe() -> tuple[str, str]:
            managed = managed_tree_snapshot(store)
            deps = runtime_snapshot(runtime, interpreter=python, managed_tree=tree)
            build_hash = backend_digest(backend)
            return (managed_dependency_receipt(source, deps, managed, build_hash),
                    observe_portable_artifact(source, runtime, python, build_hash, managed_tree=tree))

        qualify_publication(store, key, build, observe, target_version=MANAGED_PYTHON_VERSION)
        return
    if not readonly or len(args) != 3 or args[0] not in ("source-a", "source-b"):
        raise ValueError("invalid managed dependency consumer phase")
    label, expected, expected_portable = args
    if re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("invalid managed dependency receipt")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("managed dependency consumer network is not isolated")
    if any(key.lower().endswith("_proxy") and value for key, value in os.environ.items()):
        raise ValueError("managed dependency consumer inherited proxy configuration")
    with publication_lease(store, key, target_version=MANAGED_PYTHON_VERSION) as published:
        if published != (expected, expected_portable):
            raise ValueError("managed publication receipt mismatch")
        probe_consumer_lease(store)
        print("CI_RUNTIME_CONSUMER_LEASE_PASS", label, flush=True)
        if {p.name for p in (store / "managed").iterdir()} != {"python"}:
            raise ValueError("unexpected managed dependency volume entries")
        probe_readonly_volume(store)
        managed = managed_tree_snapshot(store)
        deps = runtime_snapshot(runtime, interpreter=python, managed_tree=tree)
        build_hash = backend_digest(backend)
        if managed_dependency_receipt(source, deps, managed, build_hash) != expected:
            raise ValueError("managed dependency producer receipt mismatch")
        if observe_portable_artifact(source, runtime, python, build_hash,
                                     managed_tree=tree) != expected_portable:
            raise ValueError("portable managed artifact receipt mismatch")
        uid = CONSUMER_UIDS[("source-a", "source-b").index(label)]
        probe_managed_interpreter(root, tree, uid, readonly=True)
        _consumer(source, runtime, label, uid, None, readonly=True,
                  backend=backend, commands=True, managed_tree=tree)
        after_managed = managed_tree_snapshot(store)
        verify_managed_unchanged(managed, after_managed, label)
        after_deps = runtime_snapshot(runtime, interpreter=python, managed_tree=tree)
        if deps != after_deps:
            print("CI_RUNTIME_MANAGED_DEPENDENCY_SNAPSHOT_DIFF", label,
                  json.dumps({"before": deps, "after": after_deps}, sort_keys=True), flush=True)
        if managed_dependency_receipt(source, after_deps, after_managed,
                                      backend_digest(backend)) != expected:
            raise ValueError("managed dependency identity changed after consumer")
        if observe_portable_artifact(source, runtime, python, backend_digest(backend),
                                     managed_tree=tree) != expected_portable:
            raise ValueError("portable managed artifact changed after consumer")
    print("CI_RUNTIME_PORTABLE_CONSUMER_PASS", label, expected_portable, flush=True)
    print("CI_RUNTIME_MANAGED_DEPENDENCY_CONSUMER_PASS", label, expected, flush=True)


def reopen_runtime_phase(mode: str, source: Path, interpreter: Path,
                         mounts: list[str], args: list[str]) -> None:
    """Independent warm-only request, with no producer and no writable volume."""
    if mode not in ("reopen-editable", "reopen-managed-editable"):
        raise ValueError("invalid reopen mode")
    if len(args) != 2 or not all(_publication_digest(value) for value in args):
        raise ValueError("invalid reopen receipts")
    store = VOLUME_STORE
    volume_mount_check(store, mounts, readonly=True)
    editable_version(source)
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("reopen network is not isolated")
    if any(key.lower().endswith("_proxy") and value for key, value in os.environ.items()):
        raise ValueError("reopen inherited proxy configuration")
    probe_readonly_volume(store)
    managed = mode == "reopen-managed-editable"
    tree = store / "managed/python" if managed else None
    target = MANAGED_PYTHON_VERSION if managed else BASE_PYTHON_VERSION
    python = tree / "bin/python3.12" if tree is not None else interpreter
    runtime = store / "runtime"
    key = publication_key(source, target_version=target)

    def observe() -> tuple[str, str]:
        deps = runtime_snapshot(runtime, interpreter=python, managed_tree=tree)
        build_hash = backend_digest(store / "backend")
        if tree is None:
            local = volume_receipt(source, deps, python, build_hash)
        else:
            local = managed_dependency_receipt(source, deps, managed_tree_snapshot(store), build_hash)
        portable = observe_portable_artifact(source, runtime, python, build_hash, managed_tree=tree)
        return local, portable

    local, portable = reopen_publication(store, key, (args[0], args[1]), observe,
                                         target_version=target, timeout=10)
    print("CI_RUNTIME_PUBLICATION_REOPEN_PASS", key, local, portable, flush=True)


def catalog_checksum_diagnostic(diagnostic: str, fixture_sha256: str) -> str:
    """Fail closed unless uv explicitly reports a checksum mismatch."""
    if len(diagnostic) > 16384 or not re.search(
            r"(?i)(?:sha-?256|hash|checksum).{0,80}(?:mismatch|did not match|does not match|verification failed)",
            diagnostic):
        raise ValueError("native checksum mismatch not established")
    expected = re.findall(r"(?im)\bexpected(?:\s+(?:sha-?256|hash|checksum))?\s*[:=]?\s*([0-9a-f]{64})\b",
                          diagnostic)
    actual = re.findall(r"(?im)\b(?:actual|computed|got|found)(?:\s+(?:sha-?256|hash|checksum))?\s*[:=]?\s*([0-9a-f]{64})\b",
                        diagnostic)
    if (len(expected) != 1 or actual != [fixture_sha256]
            or expected[0] == fixture_sha256 or expected[0] != PYTHON312_CROSSCHECK):
        raise ValueError("native checksum diagnostic is missing, ambiguous or disagrees")
    return expected[0]


def check_negative_install(install: Path) -> None:
    # A failed uv install may leave its bookkeeping directories.
    # Report bounded metadata only; never tolerate any interpreter tree.
    entries = sorted(install.iterdir())
    if len(entries) > 16:
        raise ValueError("negative fixture install inventory exceeds budget")
    print("CI_RUNTIME_NEGATIVE_INSTALL_ENTRIES", json.dumps([
        [p.name, stat.S_IFMT(p.lstat().st_mode), p.lstat().st_size]
        for p in entries
    ]), flush=True)
    for p in entries:
        st = p.lstat()
        if stat.S_ISDIR(st.st_mode) and p.name == ".temp" and not any(p.iterdir()):
            continue
        if (stat.S_ISREG(st.st_mode) and p.name in {".gitignore", ".lock", "CACHEDIR.TAG"}
                and st.st_nlink == 1 and st.st_size <= 4096 and not st.st_mode & 0o111):
            continue
        raise ValueError("negative fixture left unexpected installed data")


def discover_native_checksum(uv: str, url: str, env: dict[str, str]) -> None:
    if url != PYTHON312_CATALOG_URL:
        raise ValueError("native catalog release changed")
    help_text = subprocess.check_output([uv, "python", "install", "--help"],
                                        env=env, text=True, timeout=10)
    if any(flag not in help_text for flag in ("--mirror", "--offline", "--install-dir", "--no-bin")):
        raise ValueError("native uv does not advertise required fixture options")
    with tempfile.TemporaryDirectory(prefix="ci-runtime-negative-", dir="/tmp") as tmp:
        root = Path(tmp)
        mirror = root / "mirror"
        release = mirror / "20261026"
        release.mkdir(parents=True)
        filename = url.rsplit("/", 1)[1].replace("%2B", "+")
        fixture = release / filename
        marker = b"CI checksum negative fixture; not an interpreter.\n"
        with tarfile.open(fixture, "w:gz") as archive:
            member = tarfile.TarInfo("python/CI_NEGATIVE_FIXTURE.txt")
            member.mode = 0o644
            member.size = len(marker)
            archive.addfile(member, io.BytesIO(marker))
        fixture_sha256 = hashlib.sha256(fixture.read_bytes()).hexdigest()
        install = root / "install"
        install.mkdir()
        isolated_env = dict(env, HOME=str(root), TMPDIR=str(root),
                            XDG_DATA_HOME=str(root / "data"),
                            XDG_CACHE_HOME=str(root / "cache"),
                            UV_CACHE_DIR=str(root / "uv-cache"))
        result = subprocess.run(
            [uv, "python", "install", PYTHON312_KEY, "--mirror", mirror.as_uri(),
             "--install-dir", str(install), "--no-bin", "--offline", "--no-config",
             "--no-cache", "--no-progress", "--color", "never"],
            cwd=root, env=isolated_env, capture_output=True, text=True, timeout=40)
        diagnostic = result.stdout + result.stderr
        print("CI_RUNTIME_NEGATIVE_FIXTURE_SHA256", fixture_sha256, flush=True)
        print(diagnostic[:16384], flush=True)
        if result.returncode == 0:
            raise ValueError("native uv unexpectedly accepted negative fixture")
        check_negative_install(install)
        expected = catalog_checksum_diagnostic(diagnostic, fixture_sha256)
        print("CI_RUNTIME_PYTHON312_NATIVE_CHECKSUM_PASS", json.dumps({
            "key": PYTHON312_KEY, "url": url, "uv": UV_VERSION, "base": BASE,
            "catalog_expected_sha256": expected, "fixture_actual_sha256": fixture_sha256,
            "fixture_rejected": True, "interpreter_installed": False,
        }, sort_keys=True), flush=True)


def discover_python312_catalog(*, checksum: bool = False) -> None:
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("catalog discovery requires network none")
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("missing native uv")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp"}
    version = subprocess.check_output([uv, "--version"], env=env, text=True, timeout=10)
    if version.split()[:2] != ["uv", UV_VERSION]:
        raise ValueError("unexpected native uv version")
    raw = subprocess.check_output(
        [uv, "python", "list", "3.12.16", "--only-downloads", "--show-urls",
         "--output-format", "json", "--offline", "--no-config", "--no-cache"],
        env=env, timeout=30)
    if len(raw) > 65536:
        raise ValueError("native Python catalog output exceeds budget")
    url = select_python312_catalog(json.loads(raw))
    print("CI_RUNTIME_PYTHON312_CATALOG_PASS", json.dumps({
        "key": PYTHON312_KEY, "url": url, "uv": UV_VERSION, "base": BASE,
        "archive_sha256_verified": False, "installed": False,
    }, sort_keys=True), flush=True)
    if checksum:
        discover_native_checksum(uv, url, env)


def main() -> None:
    if (os.geteuid() != 0 or not os.statvfs("/").f_flag & os.ST_RDONLY):
        raise ValueError("qualification requires exact glibc 3.11 read-only container")
    validate_target_abi(current_abi(), BASE_PYTHON_VERSION)
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(row.split()[4] == "/tmp" and " - tmpfs " in row for row in mounts):
        raise ValueError("qualification requires disposable tmpfs")
    interpreter = PYTHON.resolve(strict=True)
    if Path(sys.executable).resolve(strict=True) != interpreter:
        raise ValueError("running interpreter differs from admitted base")
    if sys.argv[1:] in (["catalog312"], ["checksum312"]):
        discover_python312_catalog(checksum=sys.argv[1:] == ["checksum312"])
        return
    os.umask(0o022)
    # The container owns the tmpfs lifetime; no root traversal of consumer-
    # owned directories on exit (CAP_DAC_OVERRIDE is deliberately absent).
    root = Path(tempfile.mkdtemp(prefix="ci-runtime-", dir="/tmp"))
    root.chmod(0o755)
    if len(sys.argv) > 1 and sys.argv[1] in ("produce-python312", "consume-python312"):
        managed_interpreter_phase(sys.argv[1], root, mounts, sys.argv[2:])
        return
    source = root / "input"
    source.mkdir()
    extract_source(sys.stdin.buffer, source)
    if len(sys.argv) > 1 and sys.argv[1] in ("reopen-editable", "reopen-managed-editable"):
        reopen_runtime_phase(sys.argv[1], source, interpreter, mounts, sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("produce-managed-editable", "consume-managed-commands"):
        managed_dependency_phase(sys.argv[1], root, source, mounts, sys.argv[2:])
        return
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
