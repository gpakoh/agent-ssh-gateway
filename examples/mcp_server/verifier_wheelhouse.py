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
import re
from dataclasses import dataclass
from pathlib import Path

_POLICY = "offline-wheelhouse-copy-v1"
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_PIN = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)==[A-Za-z0-9][A-Za-z0-9.!+_-]*"
    r" --hash=sha256:[0-9a-f]{64}(?: --hash=sha256:[0-9a-f]{64})*\Z"
)
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_PACKAGES = 4096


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
