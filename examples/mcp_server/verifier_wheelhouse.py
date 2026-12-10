"""Internal hash-pinned offline wheelhouse contract for verifier qualification.

The key is a binding of trusted producer observations, not proof that those
observations are complete. A caller must separately prove effective dependency
inputs, trust domain, immutable artifact/image provenance, and actual runtime
identity. This module does not publish artifacts, mount storage, or enable a
new production installation path. It deliberately supports only a fully
resolved flat, wheel-only requirement set; URLs, local paths, includes,
editable installs and unresolved markers belong to a different contract.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from examples.mcp_server.agent_source_lifecycle import open_directory

_POLICY = "offline-wheelhouse-copy-v1"
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_PIN = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)"
    r" --hash=sha256:[0-9a-f]{64}(?: --hash=sha256:[0-9a-f]{64})*\Z"
)
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_PACKAGES = 4096
_MAX_WHEELS = 8192
_MAX_WHEEL_BYTES = 2 * 1024**3
_WHEEL_NAME = re.compile(
    r"([A-Za-z0-9_]+)-([A-Za-z0-9.!+_]+)"
    r"(?:-[0-9][A-Za-z0-9_]*)?-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+\.whl\Z"
)


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("invalid wheelhouse digest")
    return value


def _token(value: str) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError("invalid wheelhouse identity token")
    return value


@dataclass(frozen=True)
class WheelhouseIdentity:
    """Trusted producer contract, independent of a checkout's absolute path.

    All digest values are SHA-256 hex. The base image digest must describe
    the runtime BEFORE adding the artifact; including the final artifact
    image digest in the artifact itself would create a circular identity.
    Final image attestation is an additional consumer admission gate.
    """

    trust_domain: str
    effective_inputs_sha256: str
    requirements_sha256: str
    wheel_index_sha256: str
    base_image_sha256: str
    python_runtime_sha256: str
    installer_sha256: str
    selection: tuple[str, ...]

    def key(self) -> str:
        # Selection is a set of fully qualified extra/group tokens supplied
        # by the trusted producer; reject ambiguity rather than dropping it.
        if not isinstance(self.selection, tuple) or len(self.selection) > 256:
            raise ValueError("invalid wheelhouse selection")
        selected = tuple(_token(value) for value in self.selection)
        if any(not re.fullmatch(r"(?:extra|group):[a-z0-9]+(?:-[a-z0-9]+)*", value) for value in selected):
            raise ValueError("invalid wheelhouse selection")
        if len(set(selected)) != len(selected):
            raise ValueError("duplicate wheelhouse selection")
        record = {
            "policy": _POLICY,
            "trust_domain": _token(self.trust_domain),
            "effective_inputs_sha256": _digest(self.effective_inputs_sha256),
            "requirements_sha256": _digest(self.requirements_sha256),
            "wheel_index_sha256": _digest(self.wheel_index_sha256),
            "base_image_sha256": _digest(self.base_image_sha256),
            "python_runtime_sha256": _digest(self.python_runtime_sha256),
            "installer_sha256": _digest(self.installer_sha256),
            "selection": sorted(selected),
        }
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


def validate_pinned_manifest(content: bytes, expected_sha256: str) -> bytes:
    """Validate exact trusted bytes; never interpret an arbitrary requirements file."""
    if not isinstance(content, bytes) or not 0 < len(content) <= _MAX_MANIFEST_BYTES:
        raise ValueError("invalid wheelhouse manifest size")
    if hashlib.sha256(content).hexdigest() != _digest(expected_sha256):
        raise ValueError("wheelhouse manifest digest mismatch")
    try:
        lines = content.decode("ascii").split("\n")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid wheelhouse manifest encoding") from exc
    if lines.pop() != "" or not 0 < len(lines) <= _MAX_PACKAGES:
        raise ValueError("invalid wheelhouse manifest records")
    seen: set[str] = set()
    for line in lines:
        match = _PIN.fullmatch(line)
        if match is None:
            raise ValueError("unsupported wheelhouse requirement")
        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        if name in seen:
            raise ValueError("duplicate wheelhouse package")
        seen.add(name)
    return content


def _stat_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
        value.st_size, value.st_mtime_ns, value.st_ctime_ns,
    )


def observe_wheel_index(root: Path, content: bytes, requirements_sha256: str) -> str:
    """Bind a staged flat wheel set to trusted exact pins before publication.

    This is bounded, non-mutating observation, not a resolver, a ZIP validator,
    an immutable snapshot, or proof of platform compatibility. The producer
    must quiesce staging writers; consumers still need an immutable boundary.
    No unpinned wheel, unknown entry, alias or missing package is admitted.
    """
    validate_pinned_manifest(content, requirements_sha256)
    pins: dict[tuple[str, str], set[str]] = {}
    for line in content.decode("ascii").splitlines():
        match = _PIN.fullmatch(line)
        assert match is not None
        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        pins[name, match.group(2)] = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))

    records: list[tuple[str, int, str]] = []
    observed: set[tuple[str, str]] = set()
    remaining = _MAX_WHEEL_BYTES
    try:
        with open_directory(root) as directory_fd:
            initial = os.fstat(directory_fd)
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    if len(records) >= _MAX_WHEELS:
                        raise ValueError("wheel index entry budget exhausted")
                    match = _WHEEL_NAME.fullmatch(entry.name)
                    if match is None:
                        raise ValueError("unexpected wheelhouse entry")
                    key = (re.sub(r"[-_.]+", "-", match.group(1)).lower(), match.group(2))
                    allowed = pins.get(key)
                    if allowed is None:
                        raise ValueError("wheel filename does not match exact pin")
                    named_before = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
                    if not stat.S_ISREG(named_before.st_mode):
                        raise ValueError("unsafe wheelhouse entry")
                    fd = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                        dir_fd=directory_fd,
                    )
                    try:
                        before = os.fstat(fd)
                        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                                or before.st_dev != initial.st_dev or before.st_size <= 0
                                or _stat_identity(before) != _stat_identity(named_before)):
                            raise ValueError("unsafe wheelhouse entry")
                        if before.st_size > remaining:
                            raise ValueError("wheel index byte budget exhausted")
                        remaining -= before.st_size
                        digest = hashlib.sha256()
                        left = before.st_size
                        while left:
                            data = os.read(fd, min(left, 1024 * 1024))
                            if not data:
                                raise ValueError("unstable wheelhouse entry")
                            digest.update(data)
                            left -= len(data)
                        after = os.fstat(fd)
                        named = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
                        if _stat_identity(before) != _stat_identity(after) or (
                            _stat_identity(before) != _stat_identity(named)
                        ):
                            raise ValueError("unstable wheelhouse entry")
                        sha = digest.hexdigest()
                        if sha not in allowed:
                            raise ValueError("wheel hash does not match exact pin")
                        records.append((entry.name, before.st_size, sha))
                        observed.add(key)
                    finally:
                        os.close(fd)
            if observed != pins.keys():
                raise ValueError("missing pinned wheel")
            with open_directory(root) as current_fd:
                if (_stat_identity(initial) != _stat_identity(os.fstat(directory_fd))
                        or _stat_identity(initial) != _stat_identity(os.fstat(current_fd))):
                    raise ValueError("unstable wheelhouse directory")
    except OSError as exc:
        raise ValueError("wheelhouse observation unavailable") from exc
    encoded = json.dumps(
        {"schema": "wheel-index-v1", "wheels": sorted(records)},
        sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _absolute(path: Path) -> str:
    if not path.is_absolute() or path == Path("/") or ".." in path.parts or "\x00" in str(path):
        raise ValueError("invalid wheelhouse plan path")
    return str(path)


@dataclass(frozen=True)
class WheelhouseInstallPlan:
    create_argv: tuple[str, ...]
    install_argv: tuple[str, ...]
    requirements: bytes


def build_offline_install_plan(
    *,
    uv: Path,
    python: Path,
    wheelhouse: Path,
    destination: Path,
    content: bytes,
    identity: WheelhouseIdentity,
    expected_key: str,
) -> WheelhouseInstallPlan:
    """Render a fresh-env plan; caller owns a trusted scratch destination.

    Pass the exact validated manifest as stdin to uv instead of reopening a
    mutable requirements path. Execute with a sanitized environment, Python
    downloads disabled, private HOME/TMPDIR and a proven read-only wheelhouse.
    Do not execute this plan in a candidate-controlled environment.
    """
    binary = _absolute(uv)
    interpreter = _absolute(python)
    wheels = _absolute(wheelhouse)
    target = _absolute(destination)
    if wheelhouse == destination or wheelhouse in destination.parents or destination in wheelhouse.parents:
        raise ValueError("wheelhouse and environment overlap")
    if identity.key() != _digest(expected_key):
        raise ValueError("wheelhouse identity mismatch")
    manifest = validate_pinned_manifest(content, identity.requirements_sha256)
    if observe_wheel_index(wheelhouse, manifest, identity.requirements_sha256) != identity.wheel_index_sha256:
        raise ValueError("wheelhouse index digest mismatch")
    flags = ("--no-cache", "--no-config", "--offline")
    return WheelhouseInstallPlan(
        create_argv=(binary, "venv", *flags, "--python", interpreter, target),
        install_argv=(
            binary, "pip", "install", *flags, "--no-index",
            "--only-binary", ":all:", "--require-hashes", "--link-mode", "copy",
            "--find-links", wheels, "--python", str(destination / "bin/python3"),
            "-r", "-",
        ),
        requirements=manifest,
    )
