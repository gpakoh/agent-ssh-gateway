"""Qualify the separately pinned editable-build dependency on an immutable image.

Only the trusted image's code and wheel artifacts are reused. The checked
project is built and installed in private disposable scratch, never in the
shared artifact. The isolated candidate entrypoint admits only an exact
baked graph selected by the independently pinned verifier image.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from examples.mcp_server import verifier_wheelhouse_image as image
from examples.mcp_server.verifier_wheelhouse import (
    build_offline_install_plan,
    observe_wheel_index,
)

BUILD_ROOT = Path("/opt/mcp-verifier/editable-build")
QUALIFIER_ROOT = Path("/opt/mcp-wheelhouse-qualifier")
BUILD_PIN = b"setuptools==84.2.1 --hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2\n"
BUILD_CONTRACT = {"requires": ["setuptools>=68.0"], "build-backend": "setuptools.build_meta"}
PROJECT = "agent-ssh-gateway"
TESTS = ("tests/test_build_info.py", "tests/test_circuit_breaker.py")
TYPE_TARGETS = ("app/build_info.py", "app/circuit_breaker.py")
_FILES = {"pyproject.toml", "uv.lock", "README.md", "tests/__init__.py", "tests/conftest.py", *TESTS}
_MAX_SOURCE_BYTES = 64 * 1024**2
_MAX_SOURCE_ENTRIES = 10000
_MAX_PRIVATE_OVERLAY_BYTES = 2 * 1024**2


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


def _require_no_source_overrides(project: Path) -> None:
    for name in ("uv.toml", "setup.py", "setup.cfg"):
        path = project / name
        if path.exists() or path.is_symlink():
            raise ValueError("unsupported editable build override")


def _build_metadata(project: Path) -> str:
    _require_no_source_overrides(project)
    metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    if metadata.get("build-system") != BUILD_CONTRACT:
        raise ValueError("unsupported editable build-system contract")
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
    result = subprocess.check_output(
        [str(python), "-I", "-B", "-c",
         "import importlib.metadata as m,json,re;"
         "print(json.dumps(sorted(re.sub(r'[-_.]+','-',d.metadata['Name']).lower()"
         "+'=='+d.version for d in m.distributions())))"],
        cwd=cwd, env=env, timeout=30,
    )
    rows = json.loads(result)
    if not isinstance(rows, list) or not all(isinstance(row, str) and row for row in rows):
        raise ValueError("invalid distribution observation")
    return rows


def _verify_editable(
    python: Path, project: Path, env: dict[str, str], cwd: Path, *, import_package: bool = True,
) -> None:
    # Isolated mode and unrelated cwd exclude a false positive via sys.path.
    # Production bootstrap inspects the binding without executing app code
    # before the required checks. Only the trusted CI archive imports app.
    probe = (
        "import app; origin=app.__file__;"
        if import_package else
        "from importlib.util import find_spec; origin=find_spec('app').origin;"
    )
    subprocess.run(
        [str(python), "-I", "-c",
         "import importlib.metadata as m,json,sys; from pathlib import Path;"
         "root=Path(sys.argv[1]).resolve();"
         "d=json.loads(m.distribution('agent-ssh-gateway').read_text('direct_url.json'));"
         "assert d=={'url':root.as_uri(),'dir_info':{'editable':True}},d;"
         + probe + "assert Path(origin).resolve()==root/'app/__init__.py',origin",
         str(project)],
        cwd=cwd, env=env, check=True, timeout=30,
    )


def private_overlay_key(runtime_key: str, build_index: str) -> str:
    if any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in (runtime_key, build_index)):
        raise ValueError("invalid private overlay identity")
    return _sha(image._canonical({
        "schema": "gateway-private-editable-overlay-v1",
        "runtime_key": runtime_key,
        "backend_manifest_sha256": _sha(BUILD_PIN),
        "backend_index_sha256": build_index,
    }))


def _venv_site(python: Path, destination: Path, env: dict[str, str], scratch: Path) -> Path:
    """Discover the actual interpreter's private site directory, never guess ABI."""
    if python.resolve(strict=True) != image.PYTHON.resolve(strict=True):
        raise ValueError("private overlay interpreter mismatch")
    result = subprocess.check_output(
        [str(python), "-I", "-B", "-c",
         "import json,sys,sysconfig,site;"
         "print(json.dumps([sys.prefix,site.ENABLE_USER_SITE,"
         "sysconfig.get_path('purelib'),sysconfig.get_path('platlib')]))"],
        cwd=scratch, env=env, timeout=30,
    )
    prefix, user_site, purelib, platlib = json.loads(result)
    site_dir = Path(purelib)
    if (prefix != str(destination) or user_site is not False or purelib != platlib
            or not site_dir.is_relative_to(destination)
            or site_dir.resolve(strict=True) != site_dir or not site_dir.is_dir()):
        raise ValueError("private overlay site directory mismatch")
    return site_dir


def _verify_overlay_graph(
    python: Path, private_site: Path, shared_site: Path, content: bytes,
    version: str, env: dict[str, str], scratch: Path,
) -> None:
    result = subprocess.check_output(
        [str(python), "-I", "-B", "-c",
         "import importlib.metadata as m,json,re;"
         "print(json.dumps(sorted(["
         "re.sub(r'[-_.]+','-',d.metadata['Name']).lower()+'=='+d.version,"
         "str(d.locate_file('').resolve())] for d in m.distributions())))"],
        cwd=scratch, env=env, timeout=30,
    )
    expected = [[line.split(b" --hash=", 1)[0].decode("ascii"), str(shared_site)]
                for line in content.splitlines()]
    expected.append([f"{PROJECT}=={version}", str(private_site)])
    if json.loads(result) != sorted(expected):
        raise ValueError("private overlay graph or distribution origin mismatch")


def _overlay_allocated(destination: Path) -> int:
    allocated = 0
    for index, path in enumerate(chain((destination,), destination.rglob("*"))):
        if index >= 2048:
            raise ValueError("private overlay entry budget exhausted")
        item = path.lstat()
        if not (stat.S_ISDIR(item.st_mode) or stat.S_ISREG(item.st_mode) or stat.S_ISLNK(item.st_mode)):
            raise ValueError("unexpected private overlay entry")
        allocated += item.st_blocks * 512
        if allocated > _MAX_PRIVATE_OVERLAY_BYTES:
            raise ValueError("private overlay allocation budget exhausted")
    return allocated


def _write_overlay_launchers(
    destination: Path, runtime: Path, env: dict[str, str], scratch: Path,
) -> None:
    # Preserve the reviewed console entry points and script-directory import
    # semantics of uv's generated launchers, rather than using python -m.
    entries = {"pytest": "_pytest.config:_console_main", "mypy": "mypy.__main__:console_entry"}
    observed = subprocess.check_output(
        [str(runtime / "bin/python3"), "-I", "-B", "-c",
         "import importlib.metadata as m,json;"
         "print(json.dumps({name:[e.value for e in m.distribution(name).entry_points "
         "if e.group=='console_scripts' and e.name==name] for name in ('pytest','mypy')}))"],
        cwd=scratch, env=env, timeout=30,
    )
    if json.loads(observed) != {name: [entry] for name, entry in entries.items()}:
        raise ValueError("private overlay console entry point mismatch")
    python = destination / "bin/python3"
    for name, entry in entries.items():
        module, function = entry.split(":")
        # A shell/Python polyglot also works when a private path exceeds the
        # kernel's shebang length limit; argv[0] remains the actual launcher.
        text = (
            "#!/bin/sh\n"
            f"'''exec' {shlex.quote(str(python))} \"$0\" \"$@\"\n"
            "' '''\n"
            "# -*- coding: utf-8 -*-\n"
            "import sys\n"
            f"from {module} import {function}\n"
            'if __name__ == "__main__":\n'
            '    if sys.argv[0].endswith("-script.pyw"):\n'
            '        sys.argv[0] = sys.argv[0][:-11]\n'
            '    elif sys.argv[0].endswith(".exe"):\n'
            '        sys.argv[0] = sys.argv[0][:-4]\n'
            f"    sys.exit({function}())\n"
        )
        with (destination / "bin" / name).open("x", encoding="utf-8") as handle:
            handle.write(text)
        (destination / "bin" / name).chmod(0o700)


def install_private_overlay(
    project: Path, scratch: Path, *, base: str, root: Path = image.ROOT,
    build_root: Path = BUILD_ROOT,
) -> tuple[str, dict[str, str], Path, Path, bytes]:
    """Qualify a minimal editable venv over the admitted immutable graph.

    Install only the local editable project's metadata in disposable scratch,
    before exposing shared site-packages. Preserve the actual Python package
    metadata and source binding, without sharing writable installation state.
    Candidate dispatch must first admit the baked inputs and image receipt.
    """
    if os.geteuid() == 0:
        raise ValueError("private overlay requires nonroot")
    if not os.statvfs(build_root).f_flag & os.ST_RDONLY:
        raise ValueError("private overlay requires read-only backend")
    destination = project / ".venv"
    if (not project.is_absolute() or not scratch.is_absolute() or project.parent != scratch
            or destination.exists() or destination.is_symlink()):
        raise ValueError("invalid private overlay paths")
    for directory in (scratch, project):
        owner = directory.lstat()
        forbidden = 0o077 if directory == scratch else 0o022
        if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(owner.st_mode)
                or owner.st_uid != os.geteuid() or owner.st_mode & forbidden):
            raise ValueError("private overlay scratch must be private")
    version = _build_metadata(project)
    runtime_key, runtime, content = image.observe_installed_runtime(base, project=project, root=root)
    key = private_overlay_key(runtime_key, read_build_artifact(build_root))
    home = scratch / "overlay-home"
    home.mkdir(mode=0o700)
    cache = scratch / "overlay-cache"
    env = {
        "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
        "TMPDIR": str(scratch), "UV_CACHE_DIR": str(cache),
        "UV_OFFLINE": "1", "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never", "NO_COLOR": "1",
        "UV_NO_PROGRESS": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "UV_PROJECT_ENVIRONMENT": str(destination),
    }
    shared_site = _venv_site(runtime / "bin/python3", runtime, env, scratch)
    subprocess.run(
        [str(image.UV), "venv", "--offline", "--no-cache", "--no-config",
         "--python", str(image.PYTHON), str(destination)],
        cwd=scratch, env=env, check=True, timeout=60,
    )
    python = destination / "bin/python3"
    private_site = _venv_site(python, destination, env, scratch)
    if _distribution_set(python, env, scratch):
        raise ValueError("private overlay was not empty")
    subprocess.run(
        [str(image.UV), "pip", "install", "--offline", "--no-cache", "--no-config",
         "--no-index", "--no-deps", "--link-mode", "copy", "--find-links",
         str(build_root / "wheels"), "--python", str(python), "--editable", str(project)],
        cwd=scratch, env=env, check=True, timeout=120,
    )
    if _distribution_set(python, env, scratch) != [f"{PROJECT}=={version}"]:
        raise ValueError("private overlay installed more than editable metadata")
    # Process the immutable runtime's trusted .pth files as normal site
    # startup would. The literal path is obtained from the admitted image,
    # never from candidate metadata or an inherited PYTHONPATH.
    with (private_site / "gateway-shared-runtime.pth").open("x", encoding="utf-8") as handle:
        handle.write(f"import site; site.addsitedir({str(shared_site)!r})\n")
    _write_overlay_launchers(destination, runtime, env, scratch)
    _verify_overlay_graph(python, private_site, shared_site, content, version, env, scratch)
    _verify_editable(python, project, env, scratch, import_package=False)
    _overlay_allocated(destination)
    if cache.exists():
        raise ValueError("private overlay created persistent uv cache")
    env.update(UV_NO_SYNC="1")
    return key, env, runtime, shared_site, content


def install_project_environment(
    project: Path, destination: Path, scratch: Path, *,
    base: str, install_project: bool, root: Path = image.ROOT, build_root: Path = BUILD_ROOT,
) -> tuple[str, dict[str, str]]:
    """Install the exact admitted graph, optionally with the local editable project.

    Both modes require the immutable runtime artifact. Only editable mode
    admits or uses the separate build backend. The caller owns private
    scratch; neither mode authorizes a network fallback.
    """
    if os.geteuid() == 0:
        raise ValueError("project environment install requires nonroot")
    artifacts = (root, build_root) if install_project else (root,)
    if not all(os.statvfs(path).f_flag & os.ST_RDONLY for path in artifacts):
        raise ValueError("project environment install requires read-only artifact mounts")
    if (not project.is_absolute() or not scratch.is_absolute() or not destination.is_absolute()
            or project.parent != scratch
            or (destination.parent != scratch and not (install_project and destination == project / ".venv"))
            or project == destination or destination.exists() or destination.is_symlink()
            or scratch.is_symlink() or project.is_symlink()):
        raise ValueError("invalid private editable install paths")
    for directory in (scratch, project):
        owner = directory.lstat()
        forbidden = 0o077 if directory == scratch else 0o022
        if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(owner.st_mode)
                or owner.st_uid != os.geteuid() or owner.st_mode & forbidden):
            raise ValueError("editable install scratch must be private")
    if (project / ".venv").exists() or (project / ".venv").is_symlink():
        raise ValueError("editable source must not contain a project venv")

    # The locked graph alone does not bind source-local uv configuration.
    # Refuse overrides in both modes, even when no build backend is needed.
    _require_no_source_overrides(project)
    identity, key, content = image.load_image(root, base)
    inputs, lock = image._inputs(project)
    receipt = json.loads((root / "receipt.json").read_bytes())
    if (inputs, lock) != (identity.effective_inputs_sha256, receipt["lock_sha256"]):
        raise ValueError("editable graph mismatch")
    version = _build_metadata(project) if install_project else None
    contract = editable_key(key, read_build_artifact(build_root)) if install_project else key
    home = scratch / f"{destination.name}-home"
    home.mkdir(mode=0o700)
    cache = scratch / f"{destination.name}-cache"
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
    if install_project:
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
        _verify_editable(python, project, env, scratch, import_package=False)
    subprocess.run([str(image.UV), "pip", "check", "--offline", "--no-cache", "--no-config",
                    "--python", str(python)], cwd=scratch, env=env, check=True, timeout=30)
    if cache.exists():
        raise ValueError("editable install created persistent uv cache")
    return contract, env


class GraphNotAdmitted(ValueError):
    """The candidate graph is not supported; no environment was installed."""


_BOOTSTRAP_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError,
    subprocess.SubprocessError, RecursionError,
)
_BOOTSTRAP_STAGES = {"image_inputs", "artifact_receipt", "offline_install", "private_overlay", "unknown"}
# Only exact, reviewed constant messages can refine CI diagnostics. Never
# render arbitrary exceptions, paths, command arguments or installer output.
_BOOTSTRAP_REASONS = {
    "candidate bootstrap requires nonroot": "nonroot_required",
    "candidate bootstrap requires read-only image inputs": "image_not_readonly",
    "untrusted image input path": "input_path",
    "untrusted image input metadata": "input_metadata",
    "invalid image dependency input": "input_file",
    "unstable image dependency input": "input_drift",
    "not the supported Gateway dependency selection": "input_selection",
    "untrusted image artifact ancestry": "artifact_ancestry",
    "untrusted image artifact metadata": "artifact_metadata",
    "untrusted image artifact links": "artifact_links",
    "invalid candidate artifact receipt": "receipt_size",
    "invalid baked base reference": "base_reference",
    "baked base reference disagrees with receipt": "base_digest",
    "invalid image receipt schema": "receipt_schema",
    "image wheelhouse identity mismatch": "artifact_identity",
    "image wheelhouse index mismatch": "artifact_index",
    "invalid private editable install paths": "private_paths",
    "editable install scratch must be private": "private_modes",
    "editable source must not contain a project venv": "existing_venv",
    "project environment install requires read-only artifact mounts": "artifact_not_readonly",
    "editable graph mismatch": "graph_mismatch",
    "unsupported editable build-system contract": "build_contract",
    "unsupported editable project metadata": "project_metadata",
    "editable backend manifest mismatch": "backend_manifest",
    "unexpected editable backend wheel": "backend_wheel",
    "wheelhouse index digest mismatch": "install_index",
}


class CandidateBootstrapFailure(ValueError):
    """Carry a closed diagnostic vocabulary without exposing cause text."""

    def __init__(self, stage: str) -> None:
        self.stage = stage if stage in _BOOTSTRAP_STAGES else "unknown"
        super().__init__(self.stage)


@contextmanager
def _bootstrap_stage(stage: str) -> Iterator[None]:
    try:
        yield
    except _BOOTSTRAP_ERRORS as exc:
        raise CandidateBootstrapFailure(stage) from exc


def _baked_image_inputs(qualifier: Path) -> tuple[str, str]:
    if not os.statvfs(qualifier).f_flag & os.ST_RDONLY:
        raise ValueError("candidate bootstrap requires read-only image inputs")
    if qualifier.resolve(strict=True) != qualifier:
        raise ValueError("untrusted image input path")
    for path in (qualifier, *qualifier.parents, qualifier / "pyproject.toml", qualifier / "uv.lock"):
        info = path.lstat()
        expected_type = stat.S_ISREG if path.parent == qualifier else stat.S_ISDIR
        if not expected_type(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted image input metadata")
    return image._inputs(qualifier)


def _read_baked_base_reference(qualifier: Path) -> str:
    """Read the actual build input from the independently pinned image."""
    path = qualifier / "base-reference"
    image._trusted(path)
    if not os.statvfs(path).f_flag & os.ST_RDONLY or not 0 < path.stat().st_size <= 512:
        raise ValueError("invalid baked base reference")
    content = path.read_bytes()
    if not content.endswith(b"\n") or content.count(b"\n") != 1:
        raise ValueError("invalid baked base reference")
    reference = content[:-1].decode("ascii")
    image._base_digest(reference)
    return reference


def bootstrap_candidate_environment(
    project: Path, *, qualifier: Path = QUALIFIER_ROOT,
    root: Path = image.ROOT, build_root: Path = BUILD_ROOT, private_overlay: bool = False,
) -> tuple[str, dict[str, str]]:
    """Admit one exact graph in the trusted disposable candidate verifier.

    The caller independently selects the immutable image; baked inputs and
    receipt are not authority for selecting an image. No mutable shared venv,
    network retry or source-copy creation happens here.
    """
    with _bootstrap_stage("image_inputs"):
        if os.geteuid() == 0:
            raise ValueError("candidate bootstrap requires nonroot")
        baked = _baked_image_inputs(qualifier)
    # Never ignore caller-selected uv configuration. No mutation before
    # classifying a graph or configuration mismatch.
    if any(name.startswith("UV_") for name in os.environ):
        raise GraphNotAdmitted("unsupported uv environment")
    try:
        _require_no_source_overrides(project)
        for directory in (project, *project.parents):
            names: tuple[str, ...] = (".python-version", ".python-versions", "uv.toml")
            if directory != project:
                names += ("pyproject.toml",)
            for name in names:
                path = directory / name
                if path.exists() or path.is_symlink():
                    raise GraphNotAdmitted("unsupported interpreter or uv selection")
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        for path in (config_home / "uv" / "uv.toml", Path("/etc/uv/uv.toml")):
            if path.exists() or path.is_symlink():
                raise GraphNotAdmitted("unsupported inherited uv configuration")
        if image._inputs(project) != baked:
            raise GraphNotAdmitted("candidate dependency graph mismatch")
    except (OSError, ValueError, UnicodeError, TypeError, AttributeError, RecursionError) as exc:
        raise GraphNotAdmitted("candidate dependency graph not admitted") from exc
    # The source matches the baked graph. From here on every failure is
    # terminal; only a pre-install graph non-match permits normal uv sync.
    with _bootstrap_stage("artifact_receipt"):
        receipt = root / "receipt.json"
        image._trusted(receipt)
        if not 0 < receipt.stat().st_size <= 16 * 1024:
            raise ValueError("invalid candidate artifact receipt")
        record = json.loads(receipt.read_bytes())
        base = _read_baked_base_reference(qualifier)
        if image._base_digest(base) != record["identity"]["base_image_sha256"]:
            raise ValueError("baked base reference disagrees with receipt")
    if private_overlay:
        with _bootstrap_stage("private_overlay"):
            key, env, _runtime, _site, _content = install_private_overlay(
                project, project.parent, base=base, root=root, build_root=build_root,
            )
    else:
        with _bootstrap_stage("offline_install"):
            key, env = install_project_environment(
                project, project / ".venv", project.parent, base=base, install_project=True,
                root=root, build_root=build_root,
            )
    env.update(UV_NO_SYNC="1", UV_OFFLINE="1", UV_NO_CACHE="1", UV_NO_CONFIG="1")
    return key, env


def verify_overlay_base(expected: str) -> None:
    """Bind the image-owned base to the independently selected deployment pin."""
    if os.geteuid() == 0:
        raise ValueError("private overlay requires nonroot")
    if _read_baked_base_reference(QUALIFIER_ROOT) != expected:
        raise ValueError("private overlay base pin mismatch")
    if not os.statvfs(image.INSTALLED_ROOT).f_flag & os.ST_RDONLY:
        raise ValueError("private overlay requires read-only installed runtime")
    image._trusted(image.INSTALLED_ROOT, directory=True)
    image._trusted(image.INSTALLED_ROOT / "receipt.json")


def candidate_bootstrap_main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--verify-overlay-base":
        try:
            verify_overlay_base(argv[1])
        except _BOOTSTRAP_ERRORS:
            print("PRIVATE_OVERLAY_BASE_PIN_FAILED", file=sys.stderr)
            return 90
        return 0
    overlay = len(argv) == 2 and argv[0] == "--private-overlay"
    if not overlay and len(argv) != 1:
        return 90
    try:
        if overlay:
            key, _env = bootstrap_candidate_environment(Path(argv[1]), private_overlay=True)
        else:
            key, _env = bootstrap_candidate_environment(Path(argv[0]))
    except GraphNotAdmitted:
        return 3
    except CandidateBootstrapFailure as exc:
        cause = exc.__cause__
        reason = _BOOTSTRAP_REASONS.get(str(cause), "unknown") if type(cause) is ValueError else "unknown"
        print(f"WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage={exc.stage} reason={reason}", file=sys.stderr)
        return 90
    except _BOOTSTRAP_ERRORS:
        print("WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage=unknown reason=unknown", file=sys.stderr)
        return 90
    marker = "PRIVATE_OVERLAY_CANDIDATE_BOOTSTRAP" if overlay else "WHEELHOUSE_CANDIDATE_BOOTSTRAP"
    print(f"{marker} key={key}")
    return 0


@contextmanager
def _read_only_checkout(project: Path) -> Iterator[None]:
    """Exercise a nonwritable checkout using only the private archived source.

    This is a permission-mode qualification, not an adversarial mount
    boundary. The outer image and wheel artifacts remain kernel read-only.
    Restore modes so the same source can exercise editable mode without a copy.
    """
    paths = [project, *project.rglob("*")]
    original = []
    for path in paths:
        metadata = path.lstat()
        if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
            raise ValueError("unexpected source entry during read-only qualification")
        original.append((path, stat.S_IMODE(metadata.st_mode)))
    try:
        for path, mode in reversed(original):
            path.chmod(mode & ~0o222)
        if os.access(project, os.W_OK):
            raise ValueError("source is writable during dependency-only qualification")
        yield
        if set(project.rglob("*")) != set(paths[1:]) or any(
            path.lstat().st_mode & 0o222 for path in paths
        ):
            raise ValueError("dependency-only mode changed source entries or permissions")
    finally:
        for path, mode in original:
            path.chmod(mode, follow_symlinks=False)


def _qualify_mode(
    project: Path, scratch: Path, before: dict[str, str], base: str, *, install_project: bool,
) -> None:
    started = time.monotonic()
    if install_project:
        destination = project / ".venv"
        # Run the same isolated fixed image entry point as the candidate
        # dispatcher. A direct function call would not qualify -I/-S imports.
        launch_env = {"PATH": os.defpath, "HOME": str(scratch), "NO_COLOR": "1"}
        observed = subprocess.check_output(
            [str(image.PYTHON), "-I", "-S", "-B", "-c",
             "import sys; sys.path.insert(0, '/opt/mcp-wheelhouse-qualifier'); "
             "from examples.mcp_server.verifier_editable_image import candidate_bootstrap_main; "
             "raise SystemExit(candidate_bootstrap_main(sys.argv[1:]))",
             str(project)],
            cwd=scratch, env=launch_env, timeout=240, text=True,
        )
        match = re.fullmatch(r"WHEELHOUSE_CANDIDATE_BOOTSTRAP key=([a-f0-9]{64})\n", observed)
        if match is None:
            # uv emits its normal installer diagnostics to stderr. Do not
            # accept an arbitrary stdout token as the bootstrap identity.
            raise ValueError("invalid candidate bootstrap evidence")
        key = match.group(1)
        home = scratch / ".venv-home"
        env = {
            "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
            "UV_CACHE_DIR": str(scratch / ".venv-cache"), "UV_OFFLINE": "1",
            "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1", "UV_NO_SYNC": "1",
            "UV_PYTHON_DOWNLOADS": "never", "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        print("WHEELHOUSE_CANDIDATE_DISPATCH: isolated_bootstrap=verified")
    else:
        destination = scratch / "dependency-env"
        key, env = install_project_environment(
            project, destination, scratch, base=base, install_project=False,
        )
    install_ms = int((time.monotonic() - started) * 1000)
    installed_before = _distribution_set(destination / "bin/python3", env, scratch)
    # Match the primary verifier's all-extras/no-sync invocation. The
    # archive includes tests/__init__.py for real source import semantics.
    if install_project:
        # Exercise the actual candidate check spelling with the dispatcher's
        # offline/no-sync environment, not rewritten check arguments.
        run = [str(image.UV), "run", "--extra", "dev"]
    else:
        run = [str(image.UV), "run", "--frozen", "--all-extras", "--no-sync",
               "--offline", "--no-config", "--no-cache", "--directory", str(project), "--"]
    subprocess.run([*run, "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
                   cwd=project, env=env, check=True, timeout=120)
    mypy_cache = scratch / f"{destination.name}-mypy-cache"
    subprocess.run([*run, "mypy", "--no-incremental", "--cache-dir", str(mypy_cache), *TYPE_TARGETS],
                   cwd=project, env=env, check=True, timeout=120)
    _source_unchanged(project, before)
    if _distribution_set(destination / "bin/python3", env, scratch) != installed_before:
        raise ValueError("check invocation changed the installed dependency graph")
    if install_project:
        _verify_editable(destination / "bin/python3", project, env, scratch)
    else:
        if os.access(project, os.W_OK) or any(
            row.startswith(PROJECT + "==")
            for row in _distribution_set(destination / "bin/python3", env, scratch)
        ):
            raise ValueError("dependency-only mode installed project or changed source permissions")
        after = {
            path.relative_to(project).as_posix()
            for path in project.rglob("*") if not path.is_dir()
        }
        if after != set(before):
            raise ValueError("dependency-only mode created source files")
    if Path(env["UV_CACHE_DIR"]).exists() or (not install_project and (project / ".venv").exists()):
        raise ValueError("unexpected persistent cache or project venv")
    allocated = sum(p.lstat().st_blocks * 512 for p in (destination, *destination.rglob("*")))
    shutil.rmtree(destination)
    if (project / ".venv").exists():
        raise ValueError("temporary project environment remains")
    shutil.rmtree(env["HOME"])
    if mypy_cache.exists():
        shutil.rmtree(mypy_cache)
    marker = "WHEELHOUSE_EDITABLE_QUALIFIED" if install_project else "WHEELHOUSE_DEPENDENCY_ONLY_QUALIFIED"
    mode = "editable_import=verified" if install_project else "project_not_installed=true source_nonwritable=true"
    print(f"{marker} key={key} files={len(before)} "
          f"install_ms={install_ms} env_allocated_bytes={allocated} "
          f"runtime_graph=exact {mode} persistent_cache=absent")


def qualify_installed(stream: BinaryIO, base: str) -> None:
    """Exercise an existing dependency runtime with a private source checkout.

    No uv run, installer, editable project metadata or copied dependency tree.
    Qualification only: the outer runner pins the complete image and enforces
    a read-only root, no network and disposable bounded scratch.
    """
    with tempfile.TemporaryDirectory(prefix="image-installed-qualify-") as raw:
        scratch = Path(raw)
        project = scratch / "project"
        before = extract_source(stream, project)
        _require_no_source_overrides(project)
        key, runtime, content = image.observe_installed_runtime(base, project=project)
        home = scratch / "home"
        home.mkdir(mode=0o700)
        env = {
            "PATH": str(runtime / "bin") + os.pathsep + os.defpath,
            "HOME": str(home), "XDG_CACHE_HOME": str(home),
            "TMPDIR": str(scratch), "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1",
        }
        python = str(runtime / "bin/python3")
        with _read_only_checkout(project):
            started = time.monotonic()
            subprocess.run([python, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
                           cwd=project, env=env, check=True, timeout=120)
            subprocess.run([python, "-B", "-m", "mypy", "--no-incremental",
                            "--cache-dir", str(scratch / "mypy-cache"), *TYPE_TARGETS],
                           cwd=project, env=env, check=True, timeout=120)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _source_unchanged(project, before)
            image._check_installed_graph(runtime, content, scratch)
            if (project / ".venv").exists() or (project / ".venv").is_symlink():
                raise ValueError("unexpected project environment")
            if {p.relative_to(project).as_posix() for p in project.rglob("*")
                    if not p.is_dir()} != set(before):
                raise ValueError("installed runtime consumer changed source entries")
        print(f"INSTALLED_RUNTIME_CONSUMED key={key} checks_ms={elapsed_ms} "
              "installations=0 copied_dependency_envs=0 source_nonwritable=true runtime_graph=exact")


def qualify_private_overlay(stream: BinaryIO, base: str) -> None:
    """Two private source consumers can use one installed image graph."""
    with tempfile.TemporaryDirectory(prefix="image-overlay-qualify-") as raw:
        scratch = Path(raw)
        project = scratch / "project"
        before = extract_source(stream, project)
        started = time.monotonic()
        key, env, runtime, shared_site, content = install_private_overlay(project, scratch, base=base)
        bootstrap_ms = int((time.monotonic() - started) * 1000)
        destination = project / ".venv"
        python = destination / "bin/python3"
        private_site = _venv_site(python, destination, env, scratch)
        version = _build_metadata(project)
        # Match the existing candidate command spelling. UV_NO_SYNC prevents
        # the check invocation from reconciling the private overlay.
        run = [str(image.UV), "run", "--extra", "dev"]
        subprocess.run([*run, "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
                       cwd=project, env=env, check=True, timeout=120)
        subprocess.run([*run, "mypy", "--no-incremental",
                        "--cache-dir", str(scratch / "mypy-cache"), *TYPE_TARGETS],
                       cwd=project, env=env, check=True, timeout=120)
        _source_unchanged(project, before)
        _verify_overlay_graph(python, private_site, shared_site, content, version, env, scratch)
        _verify_editable(python, project, env, scratch)
        image._check_installed_graph(runtime, content, scratch)
        allocated = _overlay_allocated(destination)
        if Path(env["UV_CACHE_DIR"]).exists():
            raise ValueError("private overlay created persistent uv cache")
        print(f"PRIVATE_OVERLAY_CONSUMED key={key} bootstrap_ms={bootstrap_ms} "
              f"private_allocated_bytes={allocated} dependency_installations=0 "
              "copied_dependency_envs=0 editable_import=verified runtime_graph=exact")


def qualify_candidate_overlay(stream: BinaryIO, base: str, verifier_image: str) -> None:
    """Exercise the actual candidate script and its receipt parser in the pinned image."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", verifier_image):
        raise ValueError("qualification requires exact verifier image ID")
    if _read_baked_base_reference(QUALIFIER_ROOT) != base:
        raise ValueError("qualification base mismatch")
    # The production dispatcher imports its shared result sanitizer using
    # the MCP module directory. This is the same trusted image-owned code.
    sys.path.insert(0, str(QUALIFIER_ROOT / "examples/mcp_server"))
    from examples.mcp_server import candidate_verifier as verifier

    with tempfile.TemporaryDirectory(prefix="image-dispatch-qualify-") as raw:
        scratch = Path(raw)
        project = scratch / "source"
        before = extract_source(stream, project)
        home = scratch / "home"
        home.mkdir(mode=0o700)
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_CACHE_HOME": str(home),
            "TMPDIR": str(scratch), "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        # The fixture commit binds the exact archived subset, not the full
        # upstream Git tree. The verifier performs its normal disposable clone.
        subprocess.run(["git", "init", "-q", str(project)], env=env, check=True, timeout=30)
        subprocess.run(["git", "-C", str(project), "add", "."], env=env, check=True, timeout=30)
        subprocess.run(["git", "-C", str(project), "-c", "user.name=Verifier",
                        "-c", "user.email=verifier@example.invalid", "commit", "-qm", "source"],
                       env=env, check=True, timeout=30)
        sha = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"],
                                      env=env, text=True, timeout=30).strip()
        checks = ["uv run --extra dev pytest -q -p no:cacheprovider " + " ".join(TESTS),
                  "mypy --no-incremental " + " ".join(TYPE_TARGETS)]
        run_id = "a" * 32
        script = verifier.build_candidate_verifier_script(
            staging_root=project, expected_sha=sha, required_checks=checks,
            run_id=run_id, verifier_image=verifier_image, overlay_base_image=base,
        ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(project))}", 1)
        result = subprocess.run(["/bin/sh"], input=script, env=env, cwd=scratch,
                                text=True, capture_output=True, timeout=300, check=False)
        if result.returncode != 0:
            stages = re.findall(r"^MCP_VERIFY_ENV_STAGE=([a-z_]+)$", result.stdout, re.MULTILINE)
            print(f"PRIVATE_OVERLAY_DISPATCH_FAILED exit={result.returncode} stages={stages}")
            raise ValueError("candidate overlay dispatcher failed")
        if result.stdout.splitlines().count("MCP_VERIFY_DEPENDENCY_BOOTSTRAP=private_overlay") != 1:
            raise ValueError("candidate overlay dispatcher did not admit shared runtime")
        receipts = verifier._parse_check_receipts(
            result.stdout, run_id=run_id, verifier_image=verifier_image, required_checks=checks,
        )
        if (any(row["exit_code"] != 0 for row in receipts)
                or "28 passed" not in receipts[0]["stdout_tail"]
                or "Success: no issues" not in receipts[1]["stdout_tail"]
                or receipts[0]["primary_tool"]["path"] != str(image.UV)
                or not receipts[1]["primary_tool"]["path"].endswith("/repo/.venv/bin/mypy")):
            raise ValueError("candidate overlay check evidence mismatch")
        _source_unchanged(project, before)
        if (project / ".venv").exists():
            raise ValueError("candidate overlay dispatcher changed staged source")
        print("PRIVATE_OVERLAY_DISPATCH_PASS receipts=2 pytest_passed=28 mypy=passed "
              "bootstrap=private_overlay staged_source=unchanged")


def qualify_editable(stream: BinaryIO, base: str) -> None:
    with tempfile.TemporaryDirectory(prefix="image-editable-qualify-") as raw:
        scratch = Path(raw)
        project = scratch / "project"
        before = extract_source(stream, project)
        # One archive, one immutable artifact, sequential isolated envs.
        # Release the dependency-only environment before editable install.
        with _read_only_checkout(project):
            _qualify_mode(project, scratch, before, base, install_project=False)
        _qualify_mode(project, scratch, before, base, install_project=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "installed-runtime":
        qualify_installed(sys.stdin.buffer, sys.argv[2])
        raise SystemExit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "private-overlay":
        qualify_private_overlay(sys.stdin.buffer, sys.argv[2])
        raise SystemExit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "candidate-overlay":
        qualify_candidate_overlay(sys.stdin.buffer, sys.argv[2], sys.argv[3])
        raise SystemExit(0)
    if len(sys.argv) != 2:
        raise SystemExit("usage: verifier_editable_image [installed-runtime|private-overlay] BASE_REFERENCE < trusted-source.tar")
    qualify_editable(sys.stdin.buffer, sys.argv[1])
