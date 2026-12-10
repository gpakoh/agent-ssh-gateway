"""Qualify the separately pinned editable-build dependency on an immutable image.

Only the trusted image's code and wheel artifacts are reused. The checked
project is built and installed in private disposable scratch, never in the
shared artifact. This module is not yet a production candidate dispatcher.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from examples.mcp_server import verifier_wheelhouse_image as image
from examples.mcp_server.verifier_wheelhouse import (
    build_offline_install_plan,
    observe_wheel_index,
)

BUILD_ROOT = Path("/opt/mcp-verifier/editable-build")
BUILD_PIN = b"setuptools==84.2.1 --hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2\n"
BUILD_CONTRACT = {"requires": ["setuptools>=68.0"], "build-backend": "setuptools.build_meta"}
PROJECT = "agent-ssh-gateway"
TESTS = ("tests/test_build_info.py", "tests/test_circuit_breaker.py")
TYPE_TARGETS = ("app/build_info.py", "app/circuit_breaker.py")
_FILES = {"pyproject.toml", "uv.lock", "README.md", "tests/conftest.py", *TESTS}
_MAX_SOURCE_BYTES = 64 * 1024**2
_MAX_SOURCE_ENTRIES = 10000


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_build_artifact(root: Path) -> str:
    """Verify the exact single backend wheel and immutable file metadata."""
    image._trusted(root, directory=True)
    if {p.name for p in root.iterdir()} != {"requirements.txt", "wheels"}:
        raise ValueError("unexpected editable build artifact entries")
    requirements = root / "requirements.txt"
    wheels = root / "wheels"
    image._trusted(requirements)
    image._trusted(wheels, directory=True)
    if requirements.stat().st_size != len(BUILD_PIN) or requirements.read_bytes() != BUILD_PIN:
        raise ValueError("editable backend manifest mismatch")
    entries = list(wheels.iterdir())
    if len(entries) != 1 or entries[0].name != "setuptools-84.2.1-py3-none-any.whl":
        raise ValueError("unexpected editable backend wheel")
    image._trusted(entries[0])
    return observe_wheel_index(wheels, BUILD_PIN, _sha(BUILD_PIN))


def editable_key(graph_key: str, build_index: str) -> str:
    if any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in (graph_key, build_index)):
        raise ValueError("invalid editable identity")
    return _sha(image._canonical({
        "schema": "gateway-editable-offline-v1",
        "graph_key": graph_key,
        "backend_manifest_sha256": _sha(BUILD_PIN),
        "backend_index_sha256": build_index,
    }))


def _build_metadata(project: Path) -> str:
    metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    if metadata.get("build-system") != BUILD_CONTRACT:
        raise ValueError("unsupported editable build-system contract")
    for name in ("uv.toml", "setup.py", "setup.cfg"):
        path = project / name
        if path.exists() or path.is_symlink():
            raise ValueError("unsupported editable build override")
    data = metadata.get("project")
    if (not isinstance(data, dict) or data.get("name") != PROJECT
            or data.get("dynamic") or not isinstance(data.get("version"), str)):
        raise ValueError("unsupported editable project metadata")
    return data["version"]


def extract_source(stream: BinaryIO, project: Path) -> dict[str, str]:
    """Accept only the bounded tracked-source qualification subset.

    The caller provides a git archive of an exact CI commit. No symlinks,
    hardlinks, device entries, arbitrary names or writes outside fresh scratch.
    The digest map identifies existing source files, not a Git tree receipt.
    """
    project.mkdir(mode=0o700)
    before: dict[str, str] = {}
    seen: set[str] = set()
    remaining = _MAX_SOURCE_BYTES
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            path = PurePosixPath(entry.name)
            name = path.as_posix()
            if (not path.parts or path.is_absolute() or ".." in path.parts
                    or any(part.startswith(".") for part in path.parts)
                    or any(ord(char) < 32 or char == "\\" for char in name)
                    or name in seen or len(seen) >= _MAX_SOURCE_ENTRIES):
                raise ValueError("invalid source archive entry")
            seen.add(name)
            if entry.isdir():
                if path.parts[0] != "app" and name != "tests":
                    raise ValueError("unexpected source archive directory")
                (project / name).mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            if (not entry.isfile() or not (name in _FILES or
                    (path.parts[0] == "app" and len(path.parts) > 1))
                    or not 0 <= entry.size <= remaining):
                raise ValueError("unsupported source archive entry")
            remaining -= entry.size
            target = project / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = archive.extractfile(entry)
            if data is None:
                raise ValueError("source archive file missing")
            digest = hashlib.sha256()
            with data, target.open("xb") as output:
                left = entry.size
                while left:
                    block = data.read(min(left, 1024**2))
                    if not block:
                        raise ValueError("incomplete source archive")
                    output.write(block)
                    digest.update(block)
                    left -= len(block)
            before[name] = digest.hexdigest()
    if not _FILES.issubset(before) or not {"app/__init__.py", *TYPE_TARGETS}.issubset(before):
        raise ValueError("incomplete editable source")
    return before


def _source_unchanged(project: Path, before: dict[str, str]) -> None:
    for name, digest in before.items():
        path = project / name
        if not stat.S_ISREG(path.lstat().st_mode) or image._file_sha(path) != digest:
            raise ValueError("editable install modified tracked source")


def _distribution_set(python: Path, env: dict[str, str], cwd: Path) -> list[str]:
    return subprocess.check_output(
        [str(python), "-I", "-c",
         "import importlib.metadata as m,re;"
         "print('\\n'.join(sorted(re.sub(r'[-_.]+','-',d.metadata['Name']).lower()"
         "+'=='+d.version for d in m.distributions())))"],
        cwd=cwd, env=env, timeout=30,
    ).decode().splitlines()


def _verify_editable(python: Path, project: Path, env: dict[str, str], cwd: Path) -> None:
    # Isolated mode and an unrelated cwd prevent a false positive via the
    # source directory on sys.path. Check both PEP 610 and actual import.
    subprocess.run(
        [str(python), "-I", "-c",
         "import app,importlib.metadata as m,json,sys; from pathlib import Path;"
         "root=Path(sys.argv[1]).resolve();"
         "d=json.loads(m.distribution('agent-ssh-gateway').read_text('direct_url.json'));"
         "assert d=={'url':root.as_uri(),'dir_info':{'editable':True}},d;"
         "assert Path(app.__file__).resolve()==root/'app/__init__.py',app.__file__",
         str(project)],
        cwd=cwd, env=env, check=True, timeout=30,
    )


def install_editable(
    project: Path, destination: Path, scratch: Path, *,
    base: str, root: Path = image.ROOT, build_root: Path = BUILD_ROOT,
) -> tuple[str, dict[str, str]]:
    """Install exactly the admitted graph and one local editable distribution.

    Caller owns the private project and scratch; must dispatch inside the
    same kernel read-only isolated image. There is no network fallback.
    """
    if os.geteuid() == 0:
        raise ValueError("editable install requires nonroot")
    if not all(os.statvfs(path).f_flag & os.ST_RDONLY for path in (root, build_root)):
        raise ValueError("editable install requires read-only artifact mounts")
    if (not project.is_absolute() or not scratch.is_absolute() or not destination.is_absolute()
            or project.parent != scratch or destination.parent != scratch
            or project == destination or destination.exists() or destination.is_symlink()
            or scratch.is_symlink() or project.is_symlink()):
        raise ValueError("invalid private editable install paths")
    for directory in (scratch, project):
        owner = directory.lstat()
        if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(owner.st_mode)
                or owner.st_uid != os.geteuid() or owner.st_mode & 0o077):
            raise ValueError("editable install scratch must be private")
    if (project / ".venv").exists() or (project / ".venv").is_symlink():
        raise ValueError("editable source must not contain a project venv")

    identity, key, content = image.load_image(root, base)
    inputs, lock = image._inputs(project)
    receipt = json.loads((root / "receipt.json").read_bytes())
    if (inputs, lock) != (identity.effective_inputs_sha256, receipt["lock_sha256"]):
        raise ValueError("editable graph mismatch")
    version = _build_metadata(project)
    contract = editable_key(key, read_build_artifact(build_root))
    home = scratch / "home"
    home.mkdir(mode=0o700)
    cache = scratch / "cache"
    env = {
        "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
        "UV_CACHE_DIR": str(cache), "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
        "NO_COLOR": "1", "UV_NO_PROGRESS": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "UV_PROJECT_ENVIRONMENT": str(destination),
    }
    plan = build_offline_install_plan(
        uv=image.UV, python=image.PYTHON, wheelhouse=root / "wheels",
        destination=destination, content=content, identity=identity, expected_key=key,
    )
    subprocess.run(plan.create_argv, cwd=scratch, env=env, check=True, timeout=60)
    subprocess.run(plan.install_argv, cwd=scratch, input=plan.requirements, env=env, check=True, timeout=120)
    python = destination / "bin/python3"
    expected = sorted(line.split(b" --hash=", 1)[0].decode("ascii") for line in content.splitlines())
    if _distribution_set(python, env, scratch) != expected:
        raise ValueError("editable runtime graph mismatch before installation")
    # Keep PEP 517 build isolation. The only possible backend wheel is the
    # independently verified hash-pinned local artifact. --no-deps avoids
    # re-resolving the already installed runtime graph.
    subprocess.run(
        [str(image.UV), "pip", "install", "--offline", "--no-cache", "--no-config",
         "--no-index", "--no-deps", "--link-mode", "copy", "--find-links",
         str(build_root / "wheels"), "--python", str(python), "--editable", str(project)],
        cwd=scratch, env=env, check=True, timeout=120,
    )
    if _distribution_set(python, env, scratch) != sorted([*expected, f"{PROJECT}=={version}"]):
        raise ValueError("editable install altered the locked runtime graph")
    _verify_editable(python, project, env, scratch)
    subprocess.run([str(image.UV), "pip", "check", "--offline", "--no-cache", "--no-config",
                    "--python", str(python)], cwd=scratch, env=env, check=True, timeout=30)
    if cache.exists():
        raise ValueError("editable install created persistent uv cache")
    return contract, env


def qualify_editable(stream: BinaryIO, base: str) -> None:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="image-editable-qualify-") as raw:
        scratch = Path(raw)
        project = scratch / "project"
        before = extract_source(stream, project)
        destination = scratch / "venv"
        key, env = install_editable(project, destination, scratch, base=base)
        install_ms = int((time.monotonic() - started) * 1000)
        # Match the existing uv run tool semantics after a successful sync,
        # without asking uv to resolve or sync the installed environment again.
        run = [str(image.UV), "run", "--frozen", "--extra", "dev", "--no-sync",
               "--offline", "--no-config", "--no-cache", "--directory", str(project), "--"]
        subprocess.run([*run, "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
                       cwd=project, env=env, check=True, timeout=120)
        subprocess.run([*run, "mypy", "--no-incremental", *TYPE_TARGETS],
                       cwd=project, env=env, check=True, timeout=120)
        _source_unchanged(project, before)
        _verify_editable(destination / "bin/python3", project, env, scratch)
        if (scratch / "cache").exists() or (project / ".venv").exists():
            raise ValueError("unexpected editable cache or project venv")
        allocated = sum(p.lstat().st_blocks * 512 for p in (destination, *destination.rglob("*")))
        shutil.rmtree(destination)
        print(f"WHEELHOUSE_EDITABLE_QUALIFIED key={key} files={len(before)} "
              f"install_ms={install_ms} env_allocated_bytes={allocated} "
              "runtime_graph=exact editable_import=verified persistent_cache=absent")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: verifier_editable_image BASE_REFERENCE < trusted-source.tar")
    qualify_editable(sys.stdin.buffer, sys.argv[1])
