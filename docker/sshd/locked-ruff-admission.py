"""Admit the image's pinned Ruff for a narrow locked single-project graph.

This program runs from a root-owned SSH image, before dispatch of the lint
check. Exit 0: exact matching image tool; 3: graph not admitted, keep normal
uv sync; 90: broken trusted artifact/probe, never claim a lint result.
It does not install packages, execute project code, or edit the source.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

RUFF = Path("/usr/bin/ruff")
UV = Path("/usr/bin/uv")
RECEIPT = Path("/usr/local/share/mcp-verifier/ruff")
_PIN = re.compile(
    r"ruff==([0-9]+\.[0-9]+\.[0-9]+)((?: --hash=sha256:[0-9a-f]{64})+)\Z"
)
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_REGISTRY = {"registry": "https://pypi.org/simple"}


class ArtifactError(ValueError):
    """The trusted image artifact failed its own integrity check."""


def _identity(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_nlink,
            st.st_mtime_ns, st.st_ctime_ns)


def _trusted(path: Path) -> None:
    """Reject writable, aliased or non-root-owned image paths."""
    for parent in path.parents:
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise ArtifactError("image_ancestor_type")
        if st.st_uid != 0:
            raise ArtifactError("image_ancestor_owner")
        if st.st_mode & 0o022:
            raise ArtifactError("image_ancestor_mode")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ArtifactError("image_file_type")
    if st.st_uid != 0:
        raise ArtifactError("image_file_owner")
    if st.st_mode & 0o022:
        raise ArtifactError("image_file_mode")
    if st.st_nlink != 1:
        raise ArtifactError("image_file_links")


def _read_at(directory: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise ValueError("invalid input")
        data = stream.read(limit + 1)
        if (len(data) != before.st_size or _identity(before) != _identity(os.fstat(stream.fileno()))
                or _identity(before) != _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))):
            raise ValueError("changed input")
        return data


def _image_pin() -> tuple[str, set[str]]:
    requirements = RECEIPT / "requirements.txt"
    digest_file = RECEIPT / "binary.sha256"
    try:
        for role, path in (("requirements", requirements), ("digest", digest_file),
                           ("ruff", RUFF), ("uv", UV)):
            try:
                _trusted(path)
            except ArtifactError as exc:
                # The role and predicate are fixed internal identifiers.
                raise ArtifactError(f"{role}:{exc}") from exc
            except OSError as exc:
                raise ArtifactError(f"{role}:image_stat_unavailable") from exc
        # All paths above are from the immutable trusted image namespace,
        # not writable verifier/candidate directories.
        with requirements.open("rb") as stream:
            raw = stream.read(4097)
        with digest_file.open("rb") as stream:
            digest = stream.read(66).decode("ascii").strip()
        if len(raw) > 4096 or not _HASH.fullmatch(digest):
            raise ArtifactError("invalid image receipt")
        lines = [line for line in raw.decode("ascii").splitlines() if not line.startswith("#")]
        match = _PIN.fullmatch(lines[0]) if len(lines) == 1 else None
        if match is None:
            raise ArtifactError("invalid image pin")
        hashes = set(re.findall(r"sha256:([0-9a-f]{64})", match.group(2)))
        if not 1 <= len(hashes) <= 8:
            raise ArtifactError("invalid image hashes")
        with RUFF.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ArtifactError("image binary hash mismatch")
        return match.group(1), hashes
    except (OSError, UnicodeError, IndexError) as exc:
        raise ArtifactError("image receipt unavailable") from exc


def _check_configuration(project: Path) -> None:
    # The normal uv path can honor config/selection overrides that the
    # minimal offline export deliberately cannot. Do not silently ignore
    # them when substituting a tool for the project's own environment.
    harmless = {
        "UV_PROJECT_ENVIRONMENT", "UV_CACHE_DIR", "UV_LINK_MODE",
        "UV_NO_PROGRESS", "UV_PYTHON_DOWNLOADS", "UV_HTTP_TIMEOUT",
        "UV_NATIVE_TLS", "UV_SYSTEM_CERTS", "UV_CONCURRENT_DOWNLOADS",
        "UV_CONCURRENT_BUILDS", "UV_CONCURRENT_INSTALLS", "UV_NO_CACHE",
    }
    if any(key.startswith("UV_") and key not in harmless for key in os.environ):
        raise ValueError("unsupported uv environment")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    paths = [config_home / "uv" / "uv.toml", Path("/etc/uv/uv.toml")]
    for parent in project.parents:
        paths.extend((parent / "pyproject.toml", parent / "uv.toml"))
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError("unsupported inherited uv configuration")


def _snapshot(project: Path) -> tuple[bytes, bytes]:
    if not project.is_absolute() or project.resolve(strict=True) != project:
        raise ValueError("unsupported source path")
    _check_configuration(project)
    directory = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            os.stat("uv.toml", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("unsupported project configuration")
        return (_read_at(directory, "pyproject.toml", 1024**2),
                _read_at(directory, "uv.lock", 16 * 1024**2))
    finally:
        os.close(directory)


def _locked_pin(metadata: bytes, lock: bytes, version: str, hashes: set[str]) -> bool:
    data = tomllib.loads(metadata.decode("utf-8"))
    project = data.get("project")
    if (not isinstance(project, dict) or not isinstance(project.get("name"), str)
            or not isinstance(project.get("version"), str) or project.get("dynamic")
            or "dependency-groups" in data or "uv" in data.get("tool", {})):
        return False
    document = tomllib.loads(lock.decode("utf-8"))
    packages = document.get("package")
    if (type(document.get("version")) is not int or document["version"] != 1
            or type(document.get("revision")) is not int or document["revision"] != 3
            or not isinstance(packages, list) or not 1 <= len(packages) <= 4096):
        return False
    root_count = 0
    matches = []
    for package in packages:
        if not isinstance(package, dict):
            return False
        source = package.get("source")
        if source in ({"editable": "."}, {"virtual": "."}):
            if (package.get("name") != re.sub(r"[-_.]+", "-", project["name"]).lower()
                    or package.get("version") != project["version"]):
                return False
            root_count += 1
        elif source != _REGISTRY:
            # No local/VCS/direct URL packages or alternative indexes.
            return False
        if package.get("name") == "ruff":
            matches.append(package)
    if root_count != 1 or len(matches) != 1:
        return False
    package = matches[0]
    if (package.get("source") != _REGISTRY or package.get("version") != version
            or any(package.get(key) for key in ("dependencies", "optional-dependencies", "dev-dependencies"))
            or not isinstance(package.get("wheels"), list)):
        return False
    wheel_hashes = {
        str(wheel.get("hash", "")).removeprefix("sha256:")
        for wheel in package["wheels"]
        if isinstance(wheel, dict)
        and isinstance(wheel.get("url"), str)
        and wheel["url"].startswith("https://files.pythonhosted.org/packages/")
        and wheel.get("hash", "").startswith("sha256:")
    }
    return hashes <= wheel_hashes


def _export_matches(content: bytes, version: str, hashes: set[str]) -> bool:
    if not 0 < len(content) <= 8 * 1024**2:
        return False
    pending: list[str] = []
    found: list[str] = []
    for line in content.decode("ascii").splitlines():
        if pending and not line.lstrip().startswith("--hash=sha256:"):
            return False
        if line.endswith("\\"):
            pending.append(line[:-1].strip())
            continue
        record = " ".join([*pending, line.strip()])
        pending.clear()
        if re.match(r"(?i)ruff(?=[^a-z0-9_.-]|$)", record):
            found.append(record)
    if pending or len(found) != 1:
        return False
    match = _PIN.fullmatch(found[0])
    return bool(match and match.group(1) == version
                and hashes <= set(re.findall(r"sha256:([0-9a-f]{64})", match.group(2))))


def _verify_version(version: str) -> None:
    try:
        # Keep the version probe independent of project configuration and
        # of the caller's mutable interpreter or executable search path.
        with tempfile.TemporaryDirectory(prefix="mcp-ruff-version-") as name:
            env = {"PATH": os.defpath, "HOME": name, "XDG_CACHE_HOME": name,
                   "NO_COLOR": "1"}
            probe = subprocess.run(
                [str(RUFF), "--version"], env=env, cwd=name,
                capture_output=True, timeout=10, check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise ArtifactError("image_version_timeout") from exc
    except OSError as exc:
        raise ArtifactError("image_version_unavailable") from exc
    if probe.returncode:
        raise ArtifactError("image_version_exit")
    if probe.stdout != f"ruff {version}\n".encode("ascii"):
        raise ArtifactError("image_version_mismatch")


def admit(project: Path, *, dev_only: bool = False) -> bool:
    version, hashes = _image_pin()
    try:
        metadata, lock = _snapshot(project)
        if not _locked_pin(metadata, lock, version, hashes):
            return False
        # uv verifies that the current metadata really matches the lock, not
        # just that an arbitrary Ruff package was present in the lock text.
        # Only the two bounded files enter private disposable scratch.
        with tempfile.TemporaryDirectory(prefix="mcp-ruff-admission-") as name:
            root = Path(name)
            (root / "pyproject.toml").write_bytes(metadata)
            (root / "uv.lock").write_bytes(lock)
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {
                "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
                "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
                "UV_NO_PROGRESS": "1", "NO_COLOR": "1",
            }
            result = subprocess.run(
                [str(UV), "export", "--locked", "--offline", "--no-cache",
                 "--no-config", "--no-emit-project", "--no-header", "--no-annotate",
                 *(["--extra", "dev"] if dev_only else ["--all-extras"]),
                 "--format", "requirements-txt"],
                cwd=root, env=env, capture_output=True, timeout=30, check=False,
            )
            if (result.returncode or not _export_matches(result.stdout, version, hashes)
                    or (root / "pyproject.toml").read_bytes() != metadata
                    or (root / "uv.lock").read_bytes() != lock):
                return False
        _verify_version(version)
        return _snapshot(project) == (metadata, lock)
    except ArtifactError:
        raise
    except subprocess.TimeoutExpired as exc:
        raise ArtifactError("admission deadline exceeded") from exc
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, AttributeError):
        return False


def main() -> int:
    try:
        if len(sys.argv) == 2 and sys.argv[1] == "--verify-image":
            version, _ = _image_pin()
            _verify_version(version)
            print("LOCKED_RUFF_IMAGE_RECEIPT: verified")
            return 0
        if len(sys.argv) == 3 and sys.argv[1] == "--dev-only":
            return 0 if admit(Path(sys.argv[2]), dev_only=True) else 3
        return 0 if len(sys.argv) == 2 and admit(Path(sys.argv[1])) else 3
    except ArtifactError as exc:
        # All ArtifactError values are created from fixed internal reasons.
        # Never return subprocess output, project metadata or arbitrary paths.
        print(f"VERIFIER_BOOTSTRAP_FAILED: locked Ruff image admission failed ({exc})",
              file=sys.stderr)
        return 90


if __name__ == "__main__":
    raise SystemExit(main())
