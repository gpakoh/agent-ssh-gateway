"""Build-owned wheelhouse publication and immutable-image qualification.

The published directory is not a cache and is not writable by the verifier.
Only a trusted image builder may call publish(); the caller must pin the
complete base OCI digest and independently attest the resulting image.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from examples.mcp_server.verifier_wheelhouse import (
    LockedWheel,
    ProjectWheelhouse,
    WheelhouseIdentity,
    build_offline_install_plan,
    fetch_locked_pypi_wheel,
    observe_wheel_index,
    stage_project_wheelhouse,
)

ROOT = Path("/opt/mcp-verifier/wheelhouse")
UV = Path("/usr/bin/uv")
PYTHON = Path("/usr/bin/python3")
SCHEMA = "gateway-wheelhouse-image-v1"
INSTALLED_ROOT = Path("/opt/mcp-verifier/installed-runtime")
INSTALLED_SCHEMA = "gateway-installed-dependency-runtime-v1"
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_BASE = re.compile(r"192\.168\.1\.103:3005/gpakoh/ssh-gateway-sshd@sha256:([0-9a-f]{64})\Z")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _base_digest(reference: str) -> str:
    match = _BASE.fullmatch(reference)
    if not match:
        raise ValueError("base must be the fixed SSHD registry namespace and exact digest")
    return match.group(1)


def _runtime_digest() -> str:
    # Not a complete runtime attestation: the independently pinned base and
    # final OCI image identities cover the remaining image content.
    return _sha(_canonical({
        "executable": _file_sha(PYTHON),
        "version": sys.version,
        "machine": platform.machine(),
        "platform": sysconfig.get_platform(),
        "soabi": sysconfig.get_config_var("SOABI"),
    }))


def _identity(staged: ProjectWheelhouse, base: str) -> WheelhouseIdentity:
    return WheelhouseIdentity(
        trust_domain="gateway-sshd-image",
        effective_inputs_sha256=staged.effective_inputs_sha256,
        requirements_sha256=_sha(staged.artifact.requirements),
        wheel_index_sha256=staged.artifact.wheel_index_sha256,
        base_image_sha256=_base_digest(base),
        python_runtime_sha256=_runtime_digest(),
        installer_sha256=_file_sha(UV),
        selection=("extra:dev",),
    )


def _inputs(project: Path) -> tuple[str, str]:
    inputs = {}
    metadata_bytes = b""
    for name, limit in (("pyproject.toml", 1024**2), ("uv.lock", 16 * 1024**2)):
        path = project / name
        item = path.lstat()
        if not stat.S_ISREG(item.st_mode) or not 0 < item.st_size <= limit:
            raise ValueError("invalid image dependency input")
        with path.open("rb") as stream:
            content = stream.read(limit + 1)
        if len(content) != item.st_size:
            raise ValueError("unstable image dependency input")
        inputs[name] = _sha(content)
        if name == "pyproject.toml":
            metadata_bytes = content
    metadata = tomllib.loads(metadata_bytes.decode("utf-8"))
    if (metadata.get("project", {}).get("name") != "agent-ssh-gateway"
            or set(metadata["project"].get("optional-dependencies", {})) != {"dev"}):
        raise ValueError("not the supported Gateway dependency selection")
    return _sha(_canonical({"schema": "uv-single-project-all-extras-v1", "inputs": inputs})), inputs["uv.lock"]


def _bootstrap_packaging(project: Path, scratch: Path) -> Path:
    """Acquire the producer's packaging library from the same exact lock."""
    lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    rows = [row for row in lock["package"] if row["name"] == "packaging"]
    if len(rows) != 1 or rows[0]["source"] != {"registry": "https://pypi.org/simple"}:
        raise ValueError("unsupported producer packaging pin")
    row = rows[0]
    filename = f"packaging-{row['version']}-py3-none-any.whl"
    if not re.fullmatch(r"packaging-[0-9.]+-py3-none-any\.whl", filename):
        raise ValueError("unsupported producer packaging version")
    wheels = [w for w in row["wheels"] if w["url"].endswith("/" + filename)]
    if len(wheels) != 1:
        raise ValueError("missing exact producer packaging wheel")
    wheel = wheels[0]
    digest = wheel["hash"].removeprefix("sha256:")
    size = wheel["size"]
    if not _SHA.fullmatch(digest) or type(size) is not int or not 0 < size <= 2 * 1024**2:
        raise ValueError("invalid producer packaging wheel")
    path = scratch / filename
    with fetch_locked_pypi_wheel(LockedWheel(filename, digest, size, wheel["url"])) as response:
        payload = response.read(size + 1)
    if len(payload) != size or _sha(payload) != digest:
        raise ValueError("producer packaging wheel integrity failure")
    path.write_bytes(payload)
    # A pure-Python wheel is importable as a ZIP; no install, extraction,
    # dependency resolver or extra persistent producer environment.
    return path


def _publish(staged: ProjectWheelhouse, destination: Path, identity: WheelhouseIdentity) -> str:
    """Publish within one private build directory, by rename without copying wheels."""
    if destination.exists() or destination.is_symlink():
        raise ValueError("wheelhouse destination already exists")
    key = identity.key()
    if (identity.effective_inputs_sha256 != staged.effective_inputs_sha256
            or identity.requirements_sha256 != _sha(staged.artifact.requirements)
            or identity.wheel_index_sha256 != staged.artifact.wheel_index_sha256
            or not _SHA.fullmatch(staged.lock_sha256)
            or observe_wheel_index(staged.artifact.root, staged.artifact.requirements,
                                   identity.requirements_sha256) != identity.wheel_index_sha256):
        raise ValueError("staged artifact identity mismatch")
    parent = destination.parent
    if not parent.is_dir() or parent.is_symlink():
        raise ValueError("wheelhouse parent unavailable")
    with tempfile.TemporaryDirectory(prefix=".wheelhouse-publish-", dir=parent) as raw:
        # The pending directory and final destination share a parent.
        # Seal it before rename without changing the moved directory's ".."
        # entry (cross-parent rename of a sealed directory fails for nonroot).
        pending = Path(raw)
        # Both scratch and destination are on the builder's same filesystem.
        staged.artifact.root.rename(pending / "wheels")
        requirements = pending / "requirements.txt"
        requirements.write_bytes(staged.artifact.requirements)
        receipt = pending / "receipt.json"
        receipt.write_bytes(_canonical({
            "schema": SCHEMA, "identity": asdict(identity), "key": key,
            "lock_sha256": staged.lock_sha256,
        }) + b"\n")
        for path in (pending / "wheels").iterdir():
            path.chmod(0o444)
        (pending / "wheels").chmod(0o555)
        requirements.chmod(0o444)
        receipt.chmod(0o444)
        pending.chmod(0o555)
        pending.rename(destination)
    return key


def publish(project: Path, base: str, destination: Path = ROOT) -> None:
    if os.geteuid() != 0:
        raise ValueError("image publication requires the trusted root builder")
    _base_digest(base)
    before = _inputs(project)
    if destination.exists() or destination.is_symlink():
        raise ValueError("wheelhouse destination already exists")
    parent = destination.parent
    try:
        parent.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        # Docker build umask must not make the artifact inaccessible to the
        # non-root consumer. Only change the directory this build created.
        parent.chmod(0o755)
    for directory in (parent, *parent.parents):
        item = directory.lstat()
        if (not stat.S_ISDIR(item.st_mode) or item.st_uid != 0
                or item.st_mode & 0o022 or item.st_mode & 0o005 != 0o005):
            raise ValueError("untrusted image publication parent")
    with tempfile.TemporaryDirectory(prefix=".wheelhouse-build-", dir=parent) as raw:
        scratch = Path(raw)
        packaging = _bootstrap_packaging(project, scratch)
        if any(name == "packaging" or name.startswith("packaging.") for name in sys.modules):
            raise ValueError("producer packaging must not be preloaded")
        sys.path.insert(0, str(packaging))

        @contextmanager
        def fetch(wheel: LockedWheel) -> Iterator[BinaryIO]:
            # The exact already-verified bootstrap wheel is also part of
            # this graph. Reuse its bytes instead of downloading it twice.
            if wheel.filename == packaging.name:
                with packaging.open("rb") as stream:
                    yield stream
            else:
                with fetch_locked_pypi_wheel(wheel) as stream:
                    yield stream

        try:
            with stage_project_wheelhouse(
                project=project, uv=UV, scratch=scratch, fetch=fetch, workers=8,
            ) as staged:
                if before != (staged.effective_inputs_sha256, staged.lock_sha256) or before != _inputs(project):
                    raise ValueError("producer graph changed")
                identity = _identity(staged, base)
                key = _publish(staged, destination, identity)
                print(f"WHEELHOUSE_PUBLISHED key={key} index={identity.wheel_index_sha256}")
        finally:
            sys.path.remove(str(packaging))


def _trusted(path: Path, *, directory: bool = False) -> None:
    for parent in path.parents:
        item = parent.lstat()
        if not stat.S_ISDIR(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o022:
            raise ValueError("untrusted image artifact ancestry")
    item = path.lstat()
    correct_type = stat.S_ISDIR(item.st_mode) if directory else stat.S_ISREG(item.st_mode)
    if not correct_type or item.st_uid != 0 or item.st_mode & 0o222:
        raise ValueError("untrusted image artifact metadata")
    if not directory and item.st_nlink != 1:
        raise ValueError("untrusted image artifact links")


def load_image(root: Path, base: str) -> tuple[WheelhouseIdentity, str, bytes]:
    _trusted(root, directory=True)
    if {p.name for p in root.iterdir()} != {"receipt.json", "requirements.txt", "wheels"}:
        raise ValueError("unexpected image artifact entries")
    _trusted(root / "wheels", directory=True)
    for name in ("receipt.json", "requirements.txt"):
        _trusted(root / name)
    receipt_file = root / "receipt.json"
    requirements_file = root / "requirements.txt"
    if not 0 < receipt_file.stat().st_size <= 16 * 1024 or not 0 < requirements_file.stat().st_size <= 1024**2:
        raise ValueError("invalid image receipt/manifest size")
    record = json.loads(receipt_file.read_bytes())
    if set(record) != {"schema", "identity", "key", "lock_sha256"} or record["schema"] != SCHEMA:
        raise ValueError("invalid image receipt schema")
    fields = record["identity"]
    fields["selection"] = tuple(fields["selection"])
    identity = WheelhouseIdentity(**fields)
    if (identity.key() != record["key"] or identity.trust_domain != "gateway-sshd-image"
            or identity.selection != ("extra:dev",) or identity.base_image_sha256 != _base_digest(base)
            or identity.python_runtime_sha256 != _runtime_digest() or identity.installer_sha256 != _file_sha(UV)
            or not _SHA.fullmatch(record["lock_sha256"])):
        raise ValueError("image wheelhouse identity mismatch")
    for index, path in enumerate((root / "wheels").iterdir()):
        if index >= 8192:
            raise ValueError("wheelhouse image entry budget exhausted")
        _trusted(path)
    content = requirements_file.read_bytes()
    if observe_wheel_index(root / "wheels", content, identity.requirements_sha256) != identity.wheel_index_sha256:
        raise ValueError("image wheelhouse index mismatch")
    return identity, record["key"], content


def installed_runtime_key(graph_key: str) -> str:
    if not _SHA.fullmatch(graph_key):
        raise ValueError("invalid graph key")
    return _sha(_canonical({"schema": INSTALLED_SCHEMA, "graph_key": graph_key,
                            "mode": "dependency-only"}))


def installed_runtime_receipt(graph_key: str) -> dict[str, str]:
    return {"schema": INSTALLED_SCHEMA, "graph_key": graph_key,
            "key": installed_runtime_key(graph_key), "mode": "dependency-only"}


def validate_installed_runtime_receipt(record: object, graph_key: str) -> str:
    expected = installed_runtime_receipt(graph_key)
    if record != expected:
        raise ValueError("installed runtime receipt mismatch")
    return expected["key"]


def _check_installed_graph(destination: Path, content: bytes, scratch: Path) -> None:
    python = destination / "bin/python3"
    if python.resolve(strict=True) != PYTHON.resolve(strict=True):
        raise ValueError("installed runtime interpreter mismatch")
    env = {"PATH": os.defpath, "HOME": str(scratch), "NO_COLOR": "1"}
    result = subprocess.check_output(
        [str(python), "-I", "-B", "-c",
         "import importlib.metadata as m,json,re,site,sys;"
         "print(json.dumps([sys.prefix,site.ENABLE_USER_SITE,"
         "sorted(re.sub(r'[-_.]+','-',d.metadata['Name']).lower()"
         "+'=='+d.version for d in m.distributions())]))"],
        cwd=scratch, env=env, timeout=30,
    )
    expected = sorted(line.split(b" --hash=", 1)[0].decode("ascii") for line in content.splitlines())
    if json.loads(result) != [str(destination), False, expected]:
        raise ValueError("installed runtime distribution mismatch")


def publish_installed_runtime(base: str) -> None:
    """One installation at its final path, inside a disposable image build.

    Docker publishes the layer only on success. Never run this producer on a
    live verifier or move the venv (its entry-point shebangs bind its path).
    """
    if os.geteuid() != 0:
        raise ValueError("installed runtime producer requires root")
    identity, graph_key, content = load_image(ROOT, base)
    runtime = INSTALLED_ROOT
    if runtime.exists() or runtime.is_symlink():
        raise ValueError("installed runtime already exists")
    runtime.mkdir(mode=0o755)
    destination = runtime / "venv"
    with tempfile.TemporaryDirectory(prefix="image-installed-runtime-") as raw:
        scratch = Path(raw)
        env = {
            "PATH": os.defpath, "HOME": str(scratch), "XDG_CACHE_HOME": str(scratch),
            "UV_CACHE_DIR": str(scratch / "cache"), "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never", "PYTHONDONTWRITEBYTECODE": "1",
        }
        plan = build_offline_install_plan(
            uv=UV, python=PYTHON, wheelhouse=ROOT / "wheels", destination=destination,
            content=content, identity=identity, expected_key=graph_key,
        )
        subprocess.run(plan.create_argv, cwd=scratch, env=env, check=True, timeout=60)
        subprocess.run(plan.install_argv, cwd=scratch, input=plan.requirements,
                       env=env, check=True, timeout=120)
        _check_installed_graph(destination, content, scratch)
        subprocess.run([str(UV), "pip", "check", "--offline", "--no-cache",
                        "--no-config", "--python", str(destination / "bin/python3")],
                       cwd=scratch, env=env, check=True, timeout=30)
        if (scratch / "cache").exists():
            raise ValueError("installed runtime producer created cache")
    # Generated files are root-owned; never follow venv symlinks while
    # sealing. The final OCI root is additionally mounted kernel read-only.
    for path in [*destination.rglob("*"), destination]:
        entry = path.lstat()
        if entry.st_uid != 0:
            raise ValueError("unexpected installed runtime owner")
        if stat.S_ISLNK(entry.st_mode):
            continue
        if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode)):
            raise ValueError("unexpected installed runtime entry")
        path.chmod(stat.S_IMODE(entry.st_mode) & ~0o222)
    receipt = installed_runtime_receipt(graph_key)
    (runtime / "receipt.json").write_bytes(_canonical(receipt))
    (runtime / "receipt.json").chmod(0o444)
    runtime.chmod(0o555)
    allocated = sum(p.lstat().st_blocks * 512 for p in (destination, *destination.rglob("*")))
    print(f"INSTALLED_RUNTIME_PUBLISHED key={receipt['key']} graph_key={graph_key} "
          f"allocated_bytes={allocated} installations=1")


def observe_installed_runtime(
    base: str, *, project: Path | None = None, root: Path = ROOT, runtime: Path = INSTALLED_ROOT,
) -> tuple[str, Path, bytes]:
    """Admit an already installed immutable graph; never install on a miss."""
    if os.geteuid() == 0:
        raise ValueError("installed runtime consumer requires nonroot")
    if not all(os.statvfs(path).f_flag & os.ST_RDONLY for path in (root, runtime, PYTHON)):
        raise ValueError("installed runtime consumer requires read-only image mounts")
    _trusted(runtime, directory=True)
    if {p.name for p in runtime.iterdir()} != {"receipt.json", "venv"}:
        raise ValueError("unexpected installed runtime entries")
    _trusted(runtime / "receipt.json")
    _trusted(runtime / "venv", directory=True)
    _trusted(runtime / "venv" / "bin", directory=True)
    _trusted(runtime / "venv" / "pyvenv.cfg")
    if not 0 < (runtime / "receipt.json").stat().st_size <= 4096:
        raise ValueError("installed runtime receipt size")
    identity, graph_key, content = load_image(root, base)
    receipt = json.loads((root / "receipt.json").read_bytes())
    if project is None or _inputs(project) != (identity.effective_inputs_sha256, receipt["lock_sha256"]):
        raise ValueError("installed runtime source graph mismatch")
    key = validate_installed_runtime_receipt(
        json.loads((runtime / "receipt.json").read_bytes()), graph_key,
    )
    with tempfile.TemporaryDirectory(prefix="installed-runtime-observe-") as raw:
        _check_installed_graph(runtime / "venv", content, Path(raw))
    return key, runtime / "venv", content


def qualify(project: Path, base: str, root: Path = ROOT) -> None:
    """Actual offline installs and checks in a disposable non-root image run."""
    if os.geteuid() == 0:
        raise ValueError("qualification must use the unprivileged verifier user")
    if not os.statvfs(root).f_flag & os.ST_RDONLY:
        raise ValueError("qualification requires a read-only image filesystem")
    identity, key, content = load_image(root, base)
    wheels = list((root / "wheels").iterdir())
    print(f"WHEELHOUSE_ARTIFACT wheels={len(wheels)} bytes={sum(p.stat().st_size for p in wheels)} "
          f"allocated_bytes={sum(p.stat().st_blocks * 512 for p in wheels)} readonly=true")
    inputs, lock = _inputs(project)
    receipt = json.loads((root / "receipt.json").read_bytes())
    if (inputs, lock) != (identity.effective_inputs_sha256, receipt["lock_sha256"]):
        raise ValueError("qualification graph mismatch")
    with tempfile.TemporaryDirectory(prefix="image-wheelhouse-qualify-") as raw:
        scratch = Path(raw)
        home = scratch / "home"
        home.mkdir()
        cache = scratch / "cache"
        env = {
            "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
            "UV_CACHE_DIR": str(cache), "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
            "NO_COLOR": "1", "UV_NO_PROGRESS": "1", "PYTHONDONTWRITEBYTECODE": "1",
        }
        expected = sorted(line.split(b" --hash=", 1)[0].decode("ascii") for line in content.splitlines())
        for index in range(2):
            started = time.monotonic()
            destination = scratch / f"env-{index}"
            plan = build_offline_install_plan(
                uv=UV, python=PYTHON, wheelhouse=root / "wheels", destination=destination,
                content=content, identity=identity, expected_key=key,
            )
            subprocess.run(plan.create_argv, env=env, check=True, timeout=60)
            subprocess.run(plan.install_argv, input=plan.requirements, env=env, check=True, timeout=120)
            python = str(destination / "bin/python3")
            observed = subprocess.check_output(
                [python, "-I", "-c", "import importlib.metadata as m,re;"
                 "print('\\n'.join(sorted(re.sub(r'[-_.]+','-',d.metadata['Name']).lower()"
                 "+'=='+d.version for d in m.distributions())))"],
                env=env, timeout=30,
            ).decode().splitlines()
            if observed != expected:
                raise ValueError("installed dependency set mismatch")
            subprocess.run([str(UV), "pip", "check", "--offline", "--no-cache", "--no-config",
                            "--python", python], env=env, check=True, timeout=30)
            fixture = scratch / f"check-{index}"
            fixture.mkdir()
            (fixture / "test_probe.py").write_text(
                "import fastapi\nimport sqlalchemy\n"
                "def test_dependencies():\n    assert fastapi.FastAPI() is not None\n"
                "    assert sqlalchemy.__version__\n", encoding="utf-8",
            )
            typed = fixture / "typed.py"
            typed.write_text(
                "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n"
                "class Base(DeclarativeBase):\n    pass\n"
                "class Model(Base):\n    __tablename__ = 'model'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
                "value: int = 42\n", encoding="utf-8",
            )
            config = str(project / "pyproject.toml")
            pytest_argv = [python, "-m", "pytest", "-c", config, "-q", "-p", "no:cacheprovider", "test_probe.py"]
            mypy_argv = [python, "-m", "mypy", "--config-file", config, "--no-incremental", "typed.py"]
            subprocess.run(pytest_argv, cwd=fixture, env=env, check=True, timeout=60)
            subprocess.run(mypy_argv, cwd=fixture, env=env, check=True, timeout=60)
            if index == 1:
                (fixture / "test_probe.py").write_text("def test_negative():\n    assert False\n", encoding="utf-8")
                typed.write_text("value: int = 'not an integer'\n", encoding="utf-8")
                for command in (pytest_argv, mypy_argv):
                    result = subprocess.run(command, cwd=fixture, env=env, timeout=60, check=False)
                    if result.returncode != 1:
                        raise ValueError("offline negative control did not fail as expected")
                print("WHEELHOUSE_OFFLINE_NEGATIVE_CONTROLS: PASS")
            if cache.exists():
                raise ValueError("persistent cache unexpectedly created")
            allocated = sum(p.lstat().st_blocks * 512 for p in (destination, *destination.rglob("*")))
            print(f"WHEELHOUSE_OFFLINE_INSTALL index={index} packages={len(expected)} "
                  f"allocated_bytes={allocated} ms={int((time.monotonic()-started)*1000)}")
            # This is owned scratch, never an existing project environment.
            shutil.rmtree(destination)
    print(f"WHEELHOUSE_IMAGE_QUALIFIED key={key} editable_project=not_installed")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "publish-installed":
        publish_installed_runtime(sys.argv[2])
        raise SystemExit(0)
    if len(sys.argv) != 4 or sys.argv[1] not in {"publish", "qualify"}:
        raise SystemExit("usage: verifier_wheelhouse_image publish|qualify PROJECT BASE_REFERENCE")
    if sys.argv[1] == "publish":
        publish(Path(sys.argv[2]), sys.argv[3])
    else:
        qualify(Path(sys.argv[2]), sys.argv[3])
