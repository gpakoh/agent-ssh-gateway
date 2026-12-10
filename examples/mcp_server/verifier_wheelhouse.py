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
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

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


def flatten_locked_export(
    exported: bytes, lock: bytes, *, expected_lock_sha256: str,
) -> bytes:
    """Project a trusted uv locked requirements export onto this Python runtime.

    The caller must execute uv export --locked in a trusted, quiescent
    producer with the intended extras/groups and all effective inputs
    attested. This is not a resolver and arbitrary export bytes are not
    a proof of dependency closure. The producer's locked packaging
    library interprets PEP 508 markers; no source or index is contacted here.
    Only hashes for wheels recorded by the exact lock may reach the result.
    """
    import tomllib

    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.version import InvalidVersion, Version

    if not isinstance(lock, bytes) or not 0 < len(lock) <= 16 * 1024**2:
        raise ValueError("invalid producer lock size")
    if hashlib.sha256(lock).hexdigest() != _digest(expected_lock_sha256):
        raise ValueError("producer lock digest mismatch")
    if not isinstance(exported, bytes) or not 0 < len(exported) <= 8 * 1024**2:
        raise ValueError("invalid locked export size")
    try:
        document = tomllib.loads(lock.decode("utf-8"))
        lines = exported.decode("ascii").split("\n")
        if lines.pop() != "":
            raise ValueError("unterminated locked export")
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("invalid producer inputs") from exc
    packages = document.get("package")
    if (type(document.get("version")) is not int or document["version"] != 1
            or type(document.get("revision")) is not int or document["revision"] != 3
            or not isinstance(packages, list) or not 0 < len(packages) <= _MAX_PACKAGES):
        raise ValueError("unsupported producer lock")
    candidates: dict[tuple[str, str], list[dict]] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("invalid locked package")
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError("invalid locked package identity")
        try:
            canonical = re.sub(r"[-_.]+", "-", name).lower()
            candidates.setdefault((canonical, str(Version(version))), []).append(package)
        except InvalidVersion as exc:
            raise ValueError("invalid locked package version") from exc

    # uv emits one requirement followed by backslash-continuation hash
    # options. Do not accept arbitrary requirements-file directives.
    records: list[str] = []
    pending: list[str] = []
    for line in lines:
        if not line or line != line.rstrip():
            raise ValueError("invalid locked export record")
        if pending and not line.lstrip().startswith("--hash=sha256:"):
            raise ValueError("invalid locked export continuation")
        if line.endswith("\\"):
            pending.append(line[:-1].strip())
            continue
        records.append(" ".join([*pending, line.strip()]))
        pending.clear()
        if len(records) > _MAX_PACKAGES:
            raise ValueError("locked export entry budget exhausted")
    if pending:
        raise ValueError("unterminated locked export continuation")

    selected: dict[str, str] = {}
    for record in records:
        raw, separator, hashes = record.partition(" --hash=")
        if not separator or not re.fullmatch(
            r"sha256:[0-9a-f]{64}(?: --hash=sha256:[0-9a-f]{64})*", hashes,
        ):
            raise ValueError("unsupported locked export hash options")
        try:
            requirement = Requirement(raw)
            specifiers = list(requirement.specifier)
            if (requirement.url is not None or len(specifiers) != 1
                    or specifiers[0].operator != "==" or "*" in specifiers[0].version):
                raise ValueError("unsupported locked export requirement")
            version = str(Version(specifiers[0].version))
        except (InvalidRequirement, InvalidVersion) as exc:
            raise ValueError("unsupported locked export requirement") from exc
        if requirement.marker is not None:
            marker = str(requirement.marker)
            # uv must have resolved extra/group selection before export.
            # Do not silently drop dependencies with a selection variable.
            if re.search(r"\b(?:extra|extras|dependency_groups)\b", marker):
                raise ValueError("unresolved locked export selection")
            if not requirement.marker.evaluate():
                continue
        name = re.sub(r"[-_.]+", "-", requirement.name).lower()
        matches = candidates.get((name, version), [])
        if len(matches) != 1 or name in selected:
            raise ValueError("ambiguous or missing locked export package")
        package = matches[0]
        source = package.get("source")
        if (not isinstance(source, dict) or set(source) != {"registry"}
                or not isinstance(source["registry"], str)):
            raise ValueError("non-registry locked export package")
        wheels = package.get("wheels")
        if not isinstance(wheels, list) or not wheels or len(wheels) > _MAX_WHEELS:
            raise ValueError("no approved locked wheels")
        wheel_hashes: set[str] = set()
        for wheel in wheels:
            if not isinstance(wheel, dict) or not isinstance(wheel.get("hash"), str):
                raise ValueError("invalid locked wheel")
            value = wheel["hash"]
            if not value.startswith("sha256:"):
                raise ValueError("invalid locked wheel hash")
            wheel_hashes.add(_digest(value.removeprefix("sha256:")))
        approved = wheel_hashes.copy()
        sdist = package.get("sdist")
        if sdist is not None:
            if not isinstance(sdist, dict) or not isinstance(sdist.get("hash"), str):
                raise ValueError("invalid locked sdist")
            value = sdist["hash"]
            if not value.startswith("sha256:"):
                raise ValueError("invalid locked sdist hash")
            approved.add(_digest(value.removeprefix("sha256:")))
        requested = set(re.findall(r"sha256:([0-9a-f]{64})", hashes))
        if not requested <= approved or not requested & wheel_hashes:
            raise ValueError("export hash not approved by lock or no wheel hash")
        # Preserve the lock's exact textual version for the wheel index.
        selected[name] = (
            f"{name}=={package['version']}"
            + "".join(f" --hash=sha256:{sha}" for sha in sorted(requested & wheel_hashes))
        )
    content = ("\n".join(selected[name] for name in sorted(selected)) + "\n").encode("ascii")
    return validate_pinned_manifest(content, hashlib.sha256(content).hexdigest())


@dataclass(frozen=True)
class LockedWheel:
    filename: str
    sha256: str
    size: int
    url: str


@dataclass(frozen=True)
class LockedWheelSelection:
    requirements: bytes
    wheels: tuple[LockedWheel, ...]


def select_locked_wheels(
    exported: bytes, lock: bytes, *, expected_lock_sha256: str,
) -> LockedWheelSelection:
    """Select one compatible PyPI wheel per exported pin on the producer runtime.

    No network I/O or source build is performed. This initial producer
    supports the project's existing PyPI lock contract only. The caller
    must use the same attested platform/Python runtime for consumption.
    """
    import tomllib
    from urllib.parse import unquote, urlsplit

    from packaging.tags import sys_tags
    from packaging.utils import InvalidWheelFilename, parse_wheel_filename
    from packaging.version import Version

    manifest = flatten_locked_export(exported, lock, expected_lock_sha256=expected_lock_sha256)
    packages = tomllib.loads(lock.decode("utf-8"))["package"]
    ranks = {tag: index for index, tag in enumerate(sys_tags())}
    by_pin = {(re.sub(r"[-_.]+", "-", entry["name"]).lower(), str(Version(entry["version"]))): entry
              for entry in packages}
    result: list[LockedWheel] = []
    selected_lines: list[str] = []
    total = 0
    for line in manifest.decode("ascii").splitlines():
        match = _PIN.fullmatch(line)
        assert match is not None
        name, version = match.groups()
        hashes = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
        package = by_pin[name, str(Version(version))]
        if package["source"] != {"registry": "https://pypi.org/simple"}:
            raise ValueError("unapproved wheel registry")
        compatible: list[tuple[int, str, LockedWheel]] = []
        filenames: set[str] = set()
        for wheel in package["wheels"]:
            sha = wheel["hash"].removeprefix("sha256:")
            if sha not in hashes:
                continue
            url, size = wheel.get("url"), wheel.get("size")
            if not isinstance(url, str) or type(size) is not int or not 0 < size <= _MAX_WHEEL_BYTES:
                raise ValueError("invalid locked wheel acquisition record")
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc != "files.pythonhosted.org"
                    or parsed.query or parsed.fragment or not parsed.path.startswith("/packages/")):
                raise ValueError("unapproved wheel origin")
            filename = unquote(parsed.path.rsplit("/", 1)[-1])
            file_match = _WHEEL_NAME.fullmatch(filename)
            if file_match is None:
                raise ValueError("invalid locked wheel filename")
            if filename in filenames:
                raise ValueError("ambiguous locked wheel filename")
            filenames.add(filename)
            try:
                parsed_name, parsed_version, _, tags = parse_wheel_filename(filename)
            except InvalidWheelFilename as exc:
                raise ValueError("invalid locked wheel filename") from exc
            if (parsed_name != name or parsed_version != Version(version)
                    or file_match.group(2) != version):
                raise ValueError("locked wheel filename does not match pin")
            matches = [ranks[tag] for tag in tags if tag in ranks]
            if matches:
                compatible.append((min(matches), filename, LockedWheel(filename, sha, size, url)))
        if not compatible:
            raise ValueError(f"no compatible locked wheel for {name}")
        # Prefer the best supported tag. Within the same tag rank select
        # deterministically by exact filename, never by a mutable index.
        chosen = min(compatible, key=lambda value: value[:2])[2]
        total += chosen.size
        if total > _MAX_WHEEL_BYTES:
            raise ValueError("wheel acquisition byte budget exhausted")
        result.append(chosen)
        selected_lines.append(f"{name}=={version} --hash=sha256:{chosen.sha256}")
    content = ("\n".join(selected_lines) + "\n").encode("ascii")
    validate_pinned_manifest(content, hashlib.sha256(content).hexdigest())
    return LockedWheelSelection(content, tuple(result))


@dataclass(frozen=True)
class StagedWheelhouse:
    root: Path
    requirements: bytes
    wheel_index_sha256: str


@contextmanager
def stage_locked_wheelhouse(
    exported: bytes,
    lock: bytes,
    *,
    expected_lock_sha256: str,
    scratch: Path,
    fetch: Callable[[LockedWheel], AbstractContextManager[BinaryIO]],
    workers: int = 1,
) -> Iterator[StagedWheelhouse]:
    """Acquire exact selected wheels into one private, disposable build input.

    Fetch is an internal trusted producer transport, not a caller URL or
    an exposed download endpoint. The caller owns an exclusive scratch root
    and must impose a transport deadline. Nothing is published by this
    function; consume the staging directory only within the context.
    Every byte is checked against the trusted lock size and SHA-256 before
    an immutable image publisher can receive the completed directory.
    Normal exit and exceptions remove this test/build-owned staging tree;
    process death requires separate executor scratch lifecycle admission.
    """
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError("invalid wheel acquisition concurrency")
    selection = select_locked_wheels(exported, lock, expected_lock_sha256=expected_lock_sha256)
    with open_directory(scratch) as fd:
        value = os.fstat(fd)
        if value.st_uid != os.geteuid() or value.st_mode & 0o077:
            raise ValueError("producer scratch is not private")
        with tempfile.TemporaryDirectory(prefix="wheelhouse-", dir=scratch) as temporary:
            root = Path(temporary)
            def acquire(wheel: LockedWheel) -> None:
                digest = hashlib.sha256()
                left = wheel.size
                with fetch(wheel) as source, (root / wheel.filename).open("xb") as output:
                    while left:
                        data = source.read(min(left, 1024 * 1024))
                        if not data or len(data) > left:
                            raise ValueError("locked wheel size mismatch")
                        digest.update(data)
                        output.write(data)
                        left -= len(data)
                    if source.read(1):
                        raise ValueError("locked wheel size mismatch")
                if digest.hexdigest() != wheel.sha256:
                    raise ValueError("locked wheel digest mismatch")

            if workers == 1:
                for wheel in selection.wheels:
                    acquire(wheel)
            else:
                from concurrent.futures import ThreadPoolExecutor

                # The build caller owns a total deadline. On failure cancel
                # queued acquisitions and join running writers BEFORE the
                # private scratch context removes its directory.
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(acquire, wheel) for wheel in selection.wheels]
                    try:
                        from concurrent.futures import as_completed

                        for future in as_completed(futures):
                            future.result()
                    except BaseException:
                        for future in futures:
                            future.cancel()
                        raise
            index = observe_wheel_index(
                root, selection.requirements, hashlib.sha256(selection.requirements).hexdigest(),
            )
            yield StagedWheelhouse(root, selection.requirements, index)


@dataclass(frozen=True)
class ProjectWheelhouse:
    artifact: StagedWheelhouse
    effective_inputs_sha256: str
    lock_sha256: str


@contextmanager
def stage_project_wheelhouse(
    *, project: Path, uv: Path, scratch: Path,
    fetch: Callable[[LockedWheel], AbstractContextManager[BinaryIO]],
    workers: int = 1,
) -> Iterator[ProjectWheelhouse]:
    """Run the actual locked exporter on a private, minimal single-project graph.

    The input checkout must be a trusted producer source, not a candidate.
    This deliberately excludes uv configuration, workspaces, source overrides,
    dynamic metadata and dependency groups. The only supported selection is
    all extras plus uv's standard default group selection. No network or
    caller-provided environment is used by the export itself.
    """
    import subprocess
    import tomllib

    _absolute(uv)
    with open_directory(project) as source_fd:
        inputs: dict[str, bytes] = {}
        for name, limit in (("pyproject.toml", 1024 * 1024), ("uv.lock", 16 * 1024**2)):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=source_fd)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
                    raise ValueError("invalid project dependency input")
                with os.fdopen(os.dup(fd), "rb") as stream:
                    content = stream.read(limit + 1)
                if (len(content) != before.st_size
                        or _stat_identity(before) != _stat_identity(os.fstat(fd))
                        or _stat_identity(before) != _stat_identity(os.stat(
                            name, dir_fd=source_fd, follow_symlinks=False,
                        ))):
                    raise ValueError("unstable project dependency input")
                inputs[name] = content
            finally:
                os.close(fd)
        try:
            os.stat("uv.toml", dir_fd=source_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("project uv configuration is unsupported")
    metadata = tomllib.loads(inputs["pyproject.toml"].decode("utf-8"))
    project_data = metadata.get("project")
    if (not isinstance(project_data, dict) or project_data.get("dynamic")
            or "dependency-groups" in metadata
            or "uv" in metadata.get("tool", {})):
        raise ValueError("unsupported effective dependency graph")
    digests = {name: hashlib.sha256(content).hexdigest() for name, content in inputs.items()}
    encoded = json.dumps(
        {"schema": "uv-single-project-all-extras-v1", "inputs": digests},
        sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    effective = hashlib.sha256(encoded).hexdigest()
    with open_directory(scratch) as fd:
        value = os.fstat(fd)
        if value.st_uid != os.geteuid() or value.st_mode & 0o077:
            raise ValueError("producer scratch is not private")
        with tempfile.TemporaryDirectory(prefix="locked-export-", dir=scratch) as temporary:
            root = Path(temporary)
            for name, content in inputs.items():
                (root / name).write_bytes(content)
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {
                "PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
                "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
                "UV_NO_PROGRESS": "1", "NO_COLOR": "1",
            }
            result = subprocess.run(
                (_absolute(uv), "export", "--locked", "--offline", "--no-cache",
                 "--no-config", "--no-emit-project", "--no-header", "--no-annotate",
                 "--all-extras", "--format", "requirements-txt"),
                cwd=root, env=env, capture_output=True, timeout=60, check=False,
            )
            if result.returncode or not 0 < len(result.stdout) <= 8 * 1024**2:
                raise ValueError("trusted locked export failed")
            for name, content in inputs.items():
                if (root / name).read_bytes() != content:
                    raise ValueError("locked exporter changed dependency inputs")
            with stage_locked_wheelhouse(
                result.stdout, inputs["uv.lock"], expected_lock_sha256=digests["uv.lock"],
                scratch=scratch, fetch=fetch, workers=workers,
            ) as staged:
                yield ProjectWheelhouse(staged, effective, digests["uv.lock"])


@contextmanager
def fetch_locked_pypi_wheel(wheel: LockedWheel) -> Iterator[BinaryIO]:
    """Trusted build transport: HTTPS only, exact lock URL, no redirects.

    Use normal certificate verification. The staging caller verifies the
    byte length and digest. A supervising build must enforce its own total
    deadline; the per-socket timeout is not a whole-publication deadline.
    """
    import ssl
    import urllib.error
    import urllib.request
    from urllib.parse import urlsplit

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    parsed = urlsplit(wheel.url)
    if (parsed.scheme != "https" or parsed.netloc != "files.pythonhosted.org"
            or parsed.query or parsed.fragment or not parsed.path.startswith("/packages/")):
        raise ValueError("unapproved wheel origin")
    opener = urllib.request.build_opener(
        NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    try:
        with opener.open(
            urllib.request.Request(wheel.url, headers={"Accept-Encoding": "identity"}),
            timeout=15,
        ) as response:
            if response.status != 200 or response.geturl() != wheel.url:
                raise ValueError("locked wheel transport identity mismatch")
            length = response.headers.get("Content-Length")
            if length != str(wheel.size) or response.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("locked wheel transport length or encoding mismatch")
            yield response
    except (OSError, urllib.error.URLError) as exc:
        raise ValueError("locked wheel HTTPS transport unavailable") from exc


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
