"""Trusted publication of immutable Git sources for managed agent workers.

The worker/executor only receives ``MCP_AGENT_SOURCE_ROOT`` read-only. This
module runs in the MCP control plane, resolves a registered project root, and
materializes one content-addressed Git bundle for an exact commit id. Normal
managed publication deliberately ignores a dirty working tree: only committed
Git objects are fetched into a temporary bare repository. A separate dirty
review primitive below snapshots only already-tracked worktree state into an
immutable synthetic commit without mutating the registered checkout.

When the local object database does not contain the requested commit (e.g.
``git cat-file -e`` returns *fatal: bad object*), a safe fallback fetches
the exact SHA from the trusted Gitea remote.  The remote is only consulted
after the project's ``origin`` URL passes the Gitea allowlist and the
repository is confirmed via the Gitea API.  Authentication uses one-shot
``http.extraHeader`` (never embedded in the URL, never persisted to
``.git/config``).
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from app.workspace.registry import get_registry
from examples.mcp_server.agent_paths import managed_source_bundle_path
from examples.mcp_server.agent_source_lifecycle import (
    SourceLifecycleError,
    source_directory_admission,
    source_publication_admission,
)
from examples.mcp_server.agent_tasks import validate_base_ref
from examples.mcp_server.source_publication_policy import (
    LocalSourceState,
    PublicationRoute,
    choose_publication_route,
)

_GIT_TIMEOUT_SECONDS = 120
_BAD_OBJECT_RE = re.compile(
    r"fatal:\s*(?:bad object|not a valid object name)\s+(\S+)", re.IGNORECASE
)

_RemoteTargetCache = dict[tuple[str, str, str, str], tuple[str, str]]
_CLEANUP_REMOTE_TARGETS: ContextVar[_RemoteTargetCache | None] = ContextVar(
    "cleanup_remote_targets", default=None
)


@contextmanager
def cleanup_remote_resolution_scope() -> Iterator[None]:
    """Reuse API target metadata within one guarded cleanup operation.

    Resolver calls still inspect and validate the current Git remote URLs.
    Only authenticated username/clone-URL metadata is shared, bound to the
    registered root, repository identity and credential digest. Ref probes
    remain live. The scope propagates through asyncio.to_thread and is reset
    on every exit, so other requests cannot borrow its resolved targets.
    """
    context_token = _CLEANUP_REMOTE_TARGETS.set({})
    try:
        yield
    finally:
        _CLEANUP_REMOTE_TARGETS.reset(context_token)


class ManagedSourceBundleError(RuntimeError):
    """Raised when trusted source publication cannot prove the requested SHA."""


@contextmanager
def managed_source_admission(project: str, *, create: bool = False) -> Iterator[None]:
    """Protect one publication or use of managed source from maintenance."""
    try:
        with source_directory_admission(project, create=create):
            yield
    except SourceLifecycleError as exc:
        raise ManagedSourceBundleError(str(exc)) from exc


@contextmanager
def _managed_publication_admission(project: str) -> Iterator[None]:
    try:
        with source_publication_admission(project):
            yield
    except SourceLifecycleError as exc:
        raise ManagedSourceBundleError(str(exc)) from exc


class ManagedSourcePublicationStageError(ManagedSourceBundleError):
    """Expose only a bounded, credential-free phase and reason to callers."""

    def __init__(self, *, phase: str, reason: str, elapsed_ms: int) -> None:
        self.phase = phase
        self.reason = reason
        self.elapsed_ms = max(0, min(int(elapsed_ms), 600_000))
        super().__init__(f"trusted remote source publication failed during {phase} ({reason})")


def _publication_failure_reason(exc: Exception) -> str:
    """Return a fixed diagnostic enum; never forward Git stderr or URLs."""
    detail = str(exc).lower()
    if isinstance(exc, subprocess.TimeoutExpired) or "timed out" in detail:
        return "timeout"
    if (isinstance(exc, OSError) and exc.errno == errno.ENOSPC) or "no space left" in detail:
        return "storage_full"
    if "not our ref" in detail or "unadvertised object" in detail:
        return "commit_unavailable"
    if "authentication failed" in detail or "http 401" in detail or "http 403" in detail:
        return "authentication_failed"
    if isinstance(exc, PermissionError) or "permission denied" in detail:
        return "permission_denied"
    # Process launch wrappers deliberately replace OS error text. Recover only
    # typed, explicit causes, never arbitrary nested exception messages.
    if isinstance(exc, ManagedSourceBundleError):
        cause = exc.__cause__
        if isinstance(cause, OSError) and cause.errno == errno.ENOSPC:
            return "storage_full"
        if isinstance(cause, PermissionError):
            return "permission_denied"
        if (
            detail == "trusted remote resolution failed"
            and type(cause) is RuntimeError
            and str(cause) == "GIT_AUTH_FAILED"
        ):
            return "authentication_failed"
    return "failed"


@contextmanager
def _publication_phase(phase: str) -> Iterator[None]:
    """Annotate failures without ever including the underlying sensitive exception."""
    started = time.monotonic()
    try:
        yield
    except ManagedSourceDigestError:
        # Existing worker launch guards explicitly require this ValueError ABI.
        raise
    except (ManagedSourceBundleError, OSError, subprocess.TimeoutExpired) as exc:
        raise ManagedSourcePublicationStageError(
            phase=phase,
            reason=_publication_failure_reason(exc),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        ) from exc


class ManagedSourceDigestError(ManagedSourceBundleError, ValueError):
    """Digest binding failed: metadata invalid or artifact bytes diverged.

    Inherits ``ValueError`` so launch wrappers that already fail closed on
    ``ValueError`` reject bad digest metadata before any worker starts.
    """


_MANAGED_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_MANAGED_COPY_CHUNK_BYTES = 1024 * 1024


def validate_bundle_digest(value: object) -> str:
    """Strictly validate a SHA-256 digest crossing the trust boundary."""
    if not isinstance(value, str) or not _MANAGED_DIGEST_RE.fullmatch(value):
        raise ManagedSourceDigestError(
            "managed source digest must be a 64-character lowercase hex string"
        )
    return value


@dataclass(frozen=True)
class ManagedSourcePublication:
    """Published artifact bound to the exact bytes proven by control plane."""

    path: str
    sha256: str


@dataclass(frozen=True)
class ManagedDirtyReviewPublication:
    """Immutable managed bundle for one exact dirty-worktree review snapshot."""

    path: str
    sha256: str
    base_ref: str
    snapshot_ref: str
    tree_sha: str


def _open_artifact_fd(bundle_path: Path) -> int:
    """Open *bundle_path* read-only without following symlinks.

    Rejects symlinks via ``lstat`` before and ``fstat`` after opening, so a
    swap between the two checks to a symlink or a non-regular file fails
    closed instead of reading foreign bytes.
    """
    try:
        st = os.lstat(bundle_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ManagedSourceDigestError(
                "managed source bundle is not a regular file"
            )
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(bundle_path, flags)
    except OSError as exc:
        raise ManagedSourceDigestError(
            f"managed source bundle unavailable: {exc}"
        ) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ManagedSourceDigestError(
                "managed source bundle is not a regular file"
            )
    except OSError as exc:
        raise ManagedSourceDigestError(
            f"managed source bundle unavailable: {exc}"
        ) from exc
    return fd


def capture_bundle_digest(bundle_path: str | Path) -> str:
    """SHA-256 over exactly the bytes at ``bundle_path`` (symlink-safe)."""
    fd = _open_artifact_fd(Path(bundle_path))
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "rb", closefd=True) as handle:
            while chunk := handle.read(_MANAGED_COPY_CHUNK_BYTES):
                digest.update(chunk)
    except OSError as exc:
        raise ManagedSourceDigestError(
            f"managed source bundle unreadable during digest capture: {exc}"
        ) from exc
    return digest.hexdigest()


def capture_private_snapshot(
    bundle_path: str | Path,
    dest_dir: str | Path | None = None,
) -> tuple[Path, str]:
    """One private read pass of the published artifact.

    Opens the bundle without following symlinks and streams it once into a
    private ``0700`` directory while hashing exactly the bytes written.
    Returns ``(snapshot_path, sha256)`` -- callers must run every semantic
    proof against ``snapshot_path`` so that proof and digest bind the same
    bytes, closing the verify->use TOCTOU window on the control plane side.
    """
    fd = _open_artifact_fd(Path(bundle_path))
    if dest_dir is not None:
        os.makedirs(dest_dir, exist_ok=True)
    private_dir = Path(tempfile.mkdtemp(prefix="managed-source-", dir=dest_dir))
    dst = private_dir / "source.bundle"
    digest = hashlib.sha256()
    try:
        with (
            os.fdopen(fd, "rb", closefd=True) as fin,
            open(dst, "wb") as fout,
        ):
            while chunk := fin.read(_MANAGED_COPY_CHUNK_BYTES):
                digest.update(chunk)
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
    except OSError as exc:
        dst.unlink(missing_ok=True)
        private_dir.rmdir()
        raise ManagedSourceDigestError(
            f"managed source private snapshot failed: {exc}"
        ) from exc
    os.chmod(dst, 0o400)
    return dst, digest.hexdigest()


def secure_copy_and_verify(
    bundle_path: str | Path,
    expected_digest: str,
    dest_dir: str | Path | None = None,
) -> Path:
    """Private verified copy of the managed artifact (worker-side primitive).

    Takes one private snapshot of the mutable published path and fails
    closed unless its bytes hash to ``expected_digest``. Downstream
    consumers must treat the returned path as the only trusted artifact and
    never re-open ``bundle_path``.
    """
    expected = validate_bundle_digest(expected_digest)
    snapshot, actual = capture_private_snapshot(bundle_path, dest_dir)
    if actual != expected:
        snapshot.unlink(missing_ok=True)
        snapshot.parent.rmdir()
        raise ManagedSourceDigestError(
            f"managed source digest mismatch: expected {expected}, got {actual}"
        )
    return snapshot


# Only successful full proofs are reusable, and only inside this process.
# The path scopes the observation to its existing publication/trust domain;
# the digest, not a path, timestamp, or Git head alone, proves a warm hit.
_BUNDLE_PROOF_CACHE_MAX = 128
_PROVEN_BUNDLE_DIGESTS: OrderedDict[tuple[str, str], str] = OrderedDict()
_BUNDLE_PROOF_LOCK = Lock()


def _remember_bundle_proof(key: tuple[str, str], digest: str) -> None:
    with _BUNDLE_PROOF_LOCK:
        _PROVEN_BUNDLE_DIGESTS[key] = digest
        _PROVEN_BUNDLE_DIGESTS.move_to_end(key)
        while len(_PROVEN_BUNDLE_DIGESTS) > _BUNDLE_PROOF_CACHE_MAX:
            _PROVEN_BUNDLE_DIGESTS.popitem(last=False)


def bind_publication_bytes(bundle_path: Path, expected: str) -> ManagedSourcePublication:
    """Prove semantics and capture the digest over the SAME snapshot bytes.

    On a miss the control plane makes one private snapshot and runs the
    complete evidence chain (single advertised head, bundle verify, scratch
    clone at the expected commit) and computes SHA-256 over those same bytes.
    A warm hit re-reads the artifact and requires the exact digest of a
    successful proof from this process. A changed artifact needs a new full
    proof; there is no persistent cache or metadata-only shortcut. Workers
    still demand the proven digest from their own private copy.
    """
    key = (os.path.abspath(bundle_path), expected)
    with _BUNDLE_PROOF_LOCK:
        previous = _PROVEN_BUNDLE_DIGESTS.get(key)
    if previous is not None and capture_bundle_digest(bundle_path) == previous:
        _remember_bundle_proof(key, previous)
        return ManagedSourcePublication(path=str(bundle_path), sha256=previous)

    snapshot, sha256 = capture_private_snapshot(bundle_path)
    try:
        if _bundle_head(snapshot) != expected:
            raise ManagedSourceBundleError(
                "published managed source bundle verification failed"
            )
        _assert_bundle_usable(snapshot, expected, full_proof=True)
    finally:
        snapshot.unlink(missing_ok=True)
        snapshot.parent.rmdir()
    _remember_bundle_proof(key, sha256)
    return ManagedSourcePublication(path=str(bundle_path), sha256=sha256)


def _git_subcommand(args: list[str]) -> str:
    """Return the first non-option arg so error messages name the subcommand."""
    for arg in args:
        if not arg.startswith("-") and arg != "git":
            return arg
    return args[0] if args else "git"


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    safe_directory: Path | None = None,
    env_overrides: dict[str, str] | None = None,
) -> str:
    command = ["git"]
    if safe_directory is not None:
        command.extend(["-c", f"safe.directory={safe_directory}"])
    command.extend(args)
    subcmd = _git_subcommand(args)
    try:
        child_env = None
        if env_overrides is not None:
            child_env = os.environ.copy()
            child_env.update(env_overrides)
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd is not None else None,
            text=True,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            env=child_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ManagedSourceBundleError(
            f"managed source publication timed out during git {subcmd}"
        ) from exc
    except OSError as exc:
        raise ManagedSourceBundleError(
            "git is unavailable for managed source publication"
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        msg = f"managed source publication failed during git {subcmd}"
        if detail:
            msg = f"{msg}: {detail}"
        raise ManagedSourceBundleError(msg)
    return result.stdout


def _dirty_review_source_state(project_root: Path, expected: str) -> tuple[str, str]:
    """Return exact HEAD + porcelain state, rejecting any untracked content."""
    head = _run_git(
        ["rev-parse", "HEAD"],
        cwd=project_root,
        safe_directory=project_root,
    ).strip().lower()
    if head != expected:
        raise ManagedSourceBundleError(
            "dirty review snapshot base_ref does not match registered source HEAD"
        )
    status = _run_git(
        ["--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=project_root,
        safe_directory=project_root,
    )
    if any(line.startswith("?? ") for line in status.splitlines()):
        raise ManagedSourceBundleError(
            "dirty review snapshot rejects untracked files; add intended files to the Git index first"
        )
    return head, status


def _copy_git_index(source_index: Path, destination: Path) -> None:
    """Copy the registered index without following a symlink or mutating it."""
    fd = -1
    try:
        st = os.lstat(source_index)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ManagedSourceBundleError(
                "registered source Git index is not a regular file"
            )
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(source_index, flags)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ManagedSourceBundleError(
                "registered source Git index is not a regular file"
            )
        source = os.fdopen(fd, "rb", closefd=True)
        fd = -1
        with source, open(destination, "wb") as target:
            shutil.copyfileobj(source, target)
    except ManagedSourceBundleError:
        raise
    except OSError as exc:
        raise ManagedSourceBundleError(
            "registered source Git index is unavailable"
        ) from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _capture_dirty_review_tree(
    *,
    project_root: Path,
    bare: Path,
    source_objects: Path,
    source_index: Path,
    index_path: Path,
) -> str:
    """Capture current tracked worktree content into executor-private Git objects."""
    _copy_git_index(source_index, index_path)
    env = {
        "GIT_INDEX_FILE": str(index_path),
        "GIT_OBJECT_DIRECTORY": str(bare / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(source_objects),
        "GIT_OPTIONAL_LOCKS": "0",
    }
    _run_git(
        ["add", "-u", "--", "."],
        cwd=project_root,
        safe_directory=project_root,
        env_overrides=env,
    )
    tree = _run_git(
        ["write-tree"],
        cwd=project_root,
        safe_directory=project_root,
        env_overrides=env,
    ).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise ManagedSourceBundleError("dirty review snapshot produced an invalid tree id")
    return tree


def _bundle_head(path: Path) -> str | None:
    output = _run_git(["bundle", "list-heads", str(path)])
    heads = [
        line.split(maxsplit=1)[0].lower()
        for line in output.splitlines()
        if line.strip()
    ]
    return heads[0] if len(heads) == 1 else None


def _assert_bundle_usable(
    path: Path,
    expected: str,
    *,
    full_proof: bool,
) -> None:
    """Fail closed unless *path* is a usable bundle for *expected*.

    ``git bundle list-heads`` alone cannot detect bundles that clone fails
    on (prerequisite-restricted artifacts, truncated histories).  Every
    accepted artifact therefore passes ``git bundle verify`` inside a fresh
    scratch repository; ``full_proof`` additionally performs a real scratch
    clone and pins its HEAD to *expected* — the acceptance evidence for
    publication.
    """
    with tempfile.TemporaryDirectory(prefix="mcp-agent-bundle-verify-") as scratch:
        bare = Path(scratch) / "verify.git"
        _run_git(["init", "--quiet", "--bare", str(bare)])
        _run_git(["-C", str(bare), "bundle", "verify", str(path)])
        if not full_proof:
            return
        clone_dir = Path(scratch) / "clone"
        _run_git(["clone", "--quiet", "--no-hardlinks", str(path), str(clone_dir)])
        _run_git(["-C", str(clone_dir), "checkout", "--quiet", "--detach", expected])
        resolved = _run_git(["-C", str(clone_dir), "rev-parse", "HEAD"]).strip().lower()
    if resolved != expected:
        raise ManagedSourceBundleError(
            f"managed bundle clone resolved to {resolved}, expected {expected}"
        )


def _source_is_shallow(project_root: Path) -> bool:
    """Return whether the registered source has incomplete shallow history.

    Git execution failures still fail closed. A shallow result is routing
    input: publication may use only the trusted remote materializer, never
    the incomplete local object database.
    """
    is_shallow = (
        _run_git(
            ["rev-parse", "--is-shallow-repository"],
            cwd=project_root,
            safe_directory=project_root,
        )
        .strip()
        .lower()
    )
    return is_shallow == "true"


def _is_missing_object_error(exc: ManagedSourceBundleError) -> bool:
    """Return True if *exc* was caused by a missing Git object (``fatal: bad object``).

    Only this specific failure mode triggers the trusted remote fallback.
    All other errors (I/O, permission, timeout) fail closed.
    """
    msg = str(exc)
    return bool(_BAD_OBJECT_RE.search(msg))


def _resolve_trusted_remote(project_root: Path) -> tuple[str, str, str]:
    """Return ``(username, clone_url, token)`` for the trusted Gitea identity.

    Remote *names* are not trust anchors.  Enumerate the registered checkout's
    configured remotes, keep only URLs accepted by the Gitea host allowlist,
    and require every accepted remote to resolve to the same ``owner/repo``.
    This supports deployments where the trusted remote is named ``gitea`` or
    ``mcp-gitea`` instead of ``origin`` while still failing closed on ambiguous
    repository identity. The actual target comes from the authenticated
    Gitea API, never checkout credentials. Cleanup may reuse that API metadata
    within its operation scope after validating the current remote identities.

    Raises ``ManagedSourceBundleError`` on any failure (fail closed).
    """
    from examples.mcp_server.control_plane_git import (
        _parse_gitea_remote,
        _repo_https_target,
    )

    token = os.environ.get("GITEA_TOKEN", "").strip()
    if not token:
        raise ManagedSourceBundleError(
            "trusted remote fallback requires GITEA_TOKEN"
        )

    try:
        listed = _run_git(
            ["remote"],
            cwd=project_root,
            safe_directory=project_root,
        )
        names = sorted({line.strip() for line in listed.splitlines() if line.strip()})
        if not names:
            raise ManagedSourceBundleError(
                "registered project has no trusted Gitea remote"
            )

        identities: set[tuple[str, str]] = set()
        for name in names:
            try:
                remote_url = _run_git(
                    ["remote", "get-url", "--push", name],
                    cwd=project_root,
                    safe_directory=project_root,
                ).strip()
            except ManagedSourceBundleError:
                continue
            if not remote_url:
                continue
            try:
                _host, owner, repo = _parse_gitea_remote(remote_url)
            except RuntimeError as exc:
                if str(exc) == "GIT_REMOTE_NOT_ALLOWED":
                    continue
                raise
            identities.add((owner, repo))

        if not identities:
            raise ManagedSourceBundleError(
                "registered project has no trusted Gitea remote"
            )
        if len(identities) != 1:
            raise ManagedSourceBundleError(
                "registered project has conflicting trusted remote identities"
            )

        owner, repo = next(iter(identities))
        cache = _CLEANUP_REMOTE_TARGETS.get()
        cache_key: tuple[str, str, str, str] | None = None
        target: tuple[str, str] | None = None
        if cache is not None:
            cache_key = (
                str(project_root.resolve()),
                owner,
                repo,
                hashlib.sha256(token.encode()).hexdigest(),
            )
            target = cache.get(cache_key)
        if target is None:
            target = _repo_https_target(owner, repo, token=token)
            if cache is not None and cache_key is not None:
                cache[cache_key] = target
        username, clone_url = target
    except ManagedSourceBundleError:
        raise
    except Exception as exc:
        raise ManagedSourceBundleError(
            "trusted remote resolution failed"
        ) from exc
    return username, clone_url, token


def _fetch_remote_object(
    username: str,
    clone_url: str,
    token: str,
    expected: str,
    bare_dir: Path,
) -> None:
    """Fetch *expected* SHA from *clone_url* into a bare repository.

    Uses ``_minimal_git_env`` for one-shot Basic auth (token in
    ``http.extraHeader``, never in URL, never persisted).  Redirects
    are disabled.
    """
    from examples.mcp_server.managed_git import _minimal_git_env

    env = _minimal_git_env(username, token)
    try:
        result = subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                clone_url,
                expected,
            ],
            cwd=str(bare_dir),
            text=True,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ManagedSourceBundleError(
            "trusted remote fetch timed out"
        ) from exc
    except OSError as exc:
        raise ManagedSourceBundleError(
            "trusted remote fetch failed"
        ) from exc
    if result.returncode != 0:
        # Git stderr can embed credential-bearing URLs: preserve only a fixed
        # classifier, never the original text in an exception or its cause.
        detail = (result.stderr or "").lower()
        if "not our ref" in detail or "unadvertised object" in detail:
            raise ManagedSourceBundleError("trusted remote fetch failed: not our ref")
        if "authentication failed" in detail or "http 401" in detail or "http 403" in detail:
            raise ManagedSourceBundleError("trusted remote fetch failed: authentication failed")
        if "no space left" in detail:
            raise ManagedSourceBundleError("trusted remote fetch failed: no space left")
        if "permission denied" in detail:
            raise ManagedSourceBundleError("trusted remote fetch failed: permission denied")
        raise ManagedSourceBundleError("trusted remote fetch failed")


def materialize_trusted_remote_bundle(
    source_root: str | Path,
    expected: str,
    bundle_path: str | Path,
) -> ManagedSourcePublication:
    """Fetch and verify an exact trusted SHA, reporting redacted failure phases.

    All fetched objects live in temporary bare storage; registered source Git
    objects, worktree, refs, and index remain untouched.
    """
    with _publication_phase("input_validation"):
        expected = str(expected or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", expected):
            raise ManagedSourceBundleError("trusted remote expected commit is invalid")
    with _publication_phase("source_root"):
        try:
            project_root = Path(source_root).resolve(strict=True)
        except OSError as exc:
            raise ManagedSourceBundleError("registered source root is unavailable") from exc
    bundle_path = Path(bundle_path)
    with _publication_phase("remote_resolution"):
        username, clone_url, token = _resolve_trusted_remote(project_root)

    with _publication_phase("scratch_init"):
        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{expected}.", suffix=".bundle.tmp", dir=bundle_path.parent
        )
        os.close(temp_fd)
        temp_bundle = Path(temp_name)
        temp_bundle.unlink()

    try:
        with tempfile.TemporaryDirectory(prefix="mcp-agent-remote-") as bare_dir_path:
            bare_dir = Path(bare_dir_path)
            bare = bare_dir / "source.git"
            with _publication_phase("scratch_init"):
                initialized = subprocess.run(
                    ["git", "init", "--bare", str(bare)],
                    cwd=str(bare_dir), text=True, capture_output=True,
                    timeout=30, check=False,
                )
                if initialized.returncode != 0:
                    raise ManagedSourceBundleError("trusted source scratch init failed")

            with _publication_phase("remote_fetch"):
                _fetch_remote_object(username, clone_url, token, expected, bare)

            with _publication_phase("commit_verification"):
                fetched = subprocess.run(
                    ["git", f"--git-dir={bare}", "rev-parse", f"{expected}^{{commit}}"],
                    cwd=str(bare_dir), text=True, capture_output=True,
                    timeout=30, check=False,
                )
                if fetched.returncode != 0:
                    raise ManagedSourceBundleError("trusted remote did not contain the requested commit")
                if fetched.stdout.strip().lower() != expected:
                    raise ManagedSourceBundleError("trusted remote resolved to an unexpected commit")

            with _publication_phase("ref_update"):
                updated = subprocess.run(
                    ["git", f"--git-dir={bare}", "update-ref", "refs/heads/source", expected],
                    cwd=str(bare_dir), text=True, capture_output=True,
                    timeout=10, check=False,
                )
                if updated.returncode != 0:
                    raise ManagedSourceBundleError("trusted remote staging ref update failed")

            with _publication_phase("bundle_creation"):
                created = subprocess.run(
                    ["git", f"--git-dir={bare}", "bundle", "create",
                     str(temp_bundle), "refs/heads/source"],
                    cwd=str(bare_dir), text=True, capture_output=True,
                    timeout=_GIT_TIMEOUT_SECONDS, check=False,
                )
                if created.returncode != 0:
                    raise ManagedSourceBundleError("trusted remote bundle creation failed")

        with _publication_phase("bundle_verification"):
            if _bundle_head(temp_bundle) != expected:
                raise ManagedSourceBundleError("remote bundle verification failed")
            _assert_bundle_usable(temp_bundle, expected, full_proof=True)

        with _publication_phase("artifact_install"):
            os.replace(temp_bundle, bundle_path)
        with _publication_phase("digest_binding"):
            return bind_publication_bytes(bundle_path, expected)
    finally:
        temp_bundle.unlink(missing_ok=True)


def _materialize_from_remote(
    project: str,
    expected: str,
    bundle_path: Path,
) -> ManagedSourcePublication:
    """Publish an exact trusted-remote commit into managed source storage."""
    project_root = Path(get_registry().project_info(project)["root"])
    return materialize_trusted_remote_bundle(project_root, expected, bundle_path)


def ensure_dirty_worktree_review_bundle(
    project: str, base_ref: str | None
) -> ManagedDirtyReviewPublication | None:
    """Publish a deterministic immutable bundle for current tracked worktree state.

    This is deliberately separate from :func:`ensure_managed_source_bundle`:
    normal implementation tasks stay pinned to committed source.  Dirty review
    publication is local-only, requires a full checkout whose HEAD is exactly
    ``base_ref``, rejects non-ignored untracked files, and never writes the
    registered checkout's index, refs, or object database.
    """
    validate_base_ref(base_ref)
    if not base_ref:
        if not os.environ.get("MCP_AGENT_SOURCE_ROOT", "").strip():
            return None
        raise ValueError("dirty review snapshots require an exact base_ref")
    if managed_source_bundle_path(project, base_ref) is None:
        return None

    project_root = Path(get_registry().project_info(project)["root"])
    if _source_is_shallow(project_root):
        raise ManagedSourceBundleError(
            "dirty review snapshot requires a full local checkout"
        )
    with _managed_publication_admission(project):
        return _publish_dirty_worktree_review_bundle(project, base_ref, project_root)


def _publish_dirty_worktree_review_bundle(
    project: str, base_ref: str, project_root: Path,
) -> ManagedDirtyReviewPublication:
    expected = base_ref.lower()
    source_objects = Path(
        _run_git(
            ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
            cwd=project_root,
            safe_directory=project_root,
        ).strip()
    )
    source_index = Path(
        _run_git(
            ["rev-parse", "--path-format=absolute", "--git-path", "index"],
            cwd=project_root,
            safe_directory=project_root,
        ).strip()
    )
    if not source_objects.is_dir():
        raise ManagedSourceBundleError(
            "registered source object database is unavailable"
        )
    object_format = _run_git(
        ["rev-parse", "--show-object-format"],
        cwd=project_root,
        safe_directory=project_root,
    ).strip().lower()
    if object_format not in {"sha1", "sha256"}:
        raise ManagedSourceBundleError(
            "registered source uses an unsupported Git object format"
        )

    state_before = _dirty_review_source_state(project_root, expected)
    with tempfile.TemporaryDirectory(prefix="mcp-agent-dirty-review-") as scratch_raw:
        scratch = Path(scratch_raw)
        bare = scratch / "source.git"
        _run_git(
            ["init", "--bare", f"--object-format={object_format}", str(bare)]
        )
        alternates = bare / "objects" / "info" / "alternates"
        alternates.parent.mkdir(parents=True, exist_ok=True)
        alternates.write_text(f"{source_objects}\n", encoding="utf-8")

        tree_one = _capture_dirty_review_tree(
            project_root=project_root,
            bare=bare,
            source_objects=source_objects,
            source_index=source_index,
            index_path=scratch / "index-one",
        )
        state_middle = _dirty_review_source_state(project_root, expected)
        tree_two = _capture_dirty_review_tree(
            project_root=project_root,
            bare=bare,
            source_objects=source_objects,
            source_index=source_index,
            index_path=scratch / "index-two",
        )
        state_after = _dirty_review_source_state(project_root, expected)
        if (
            state_before != state_middle
            or state_middle != state_after
            or tree_one != tree_two
        ):
            raise ManagedSourceBundleError(
                "registered source changed during dirty review snapshot capture"
            )

        commit_env = {
            "GIT_OBJECT_DIRECTORY": str(bare / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(source_objects),
            "GIT_AUTHOR_NAME": "MCP Dirty Review",
            "GIT_AUTHOR_EMAIL": "dirty-review@gateway.invalid",
            "GIT_COMMITTER_NAME": "MCP Dirty Review",
            "GIT_COMMITTER_EMAIL": "dirty-review@gateway.invalid",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        snapshot_ref = _run_git(
            [
                "commit-tree",
                tree_two,
                "-p",
                expected,
                "-m",
                "MCP dirty worktree review snapshot",
            ],
            cwd=project_root,
            safe_directory=project_root,
            env_overrides=commit_env,
        ).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_ref):
            raise ManagedSourceBundleError(
                "dirty review snapshot produced an invalid commit id"
            )
        _run_git(
            [f"--git-dir={bare}", "update-ref", "refs/heads/source", snapshot_ref]
        )
        resolved = _run_git(
            [f"--git-dir={bare}", "rev-parse", "refs/heads/source^{commit}"]
        ).strip().lower()
        if resolved != snapshot_ref:
            raise ManagedSourceBundleError(
                "dirty review snapshot ref resolved to an unexpected commit"
            )

        bundle_raw = managed_source_bundle_path(project, snapshot_ref)
        if bundle_raw is None:
            raise ManagedSourceBundleError(
                "managed source storage disappeared during dirty review publication"
            )
        bundle_path = Path(bundle_raw)
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        if bundle_path.is_file():
            try:
                bound = bind_publication_bytes(bundle_path, snapshot_ref)
                return ManagedDirtyReviewPublication(
                    path=bound.path,
                    sha256=bound.sha256,
                    base_ref=expected,
                    snapshot_ref=snapshot_ref,
                    tree_sha=tree_two,
                )
            except ManagedSourceBundleError:
                pass

        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{snapshot_ref}.",
            suffix=".bundle.tmp",
            dir=bundle_path.parent,
        )
        os.close(temp_fd)
        temp_bundle = Path(temp_name)
        temp_bundle.unlink()
        try:
            _run_git(
                [
                    f"--git-dir={bare}",
                    "bundle",
                    "create",
                    str(temp_bundle),
                    "refs/heads/source",
                ]
            )
            if _bundle_head(temp_bundle) != snapshot_ref:
                raise ManagedSourceBundleError(
                    "dirty review bundle verification failed"
                )
            _assert_bundle_usable(temp_bundle, snapshot_ref, full_proof=True)
            os.replace(temp_bundle, bundle_path)
        finally:
            temp_bundle.unlink(missing_ok=True)

        bound = bind_publication_bytes(bundle_path, snapshot_ref)
        return ManagedDirtyReviewPublication(
            path=bound.path,
            sha256=bound.sha256,
            base_ref=expected,
            snapshot_ref=snapshot_ref,
            tree_sha=tree_two,
        )


def ensure_managed_source_bundle(
    project: str, base_ref: str | None
) -> ManagedSourcePublication | None:
    """Publish/reuse a self-contained bundle for ``project`` at ``base_ref``.

    Returns ``None`` when managed source storage is not configured (legacy
    local/dev mode).  Once ``MCP_AGENT_SOURCE_ROOT`` is configured, an exact
    full commit id is mandatory and publication fails closed.

    Every accepted artifact is bound cryptographically to a full semantic
    proof over a private snapshot. An exact process-local SHA-256 hit can
    reuse that proof without another snapshot or scratch clone
    (:func:`bind_publication_bytes`). Workers still demand the proven
    digest from their own private copy.

    When the local object database does not contain the requested commit
    (``git cat-file -e`` → *fatal: bad object*), a safe fallback fetches the
    exact SHA from the trusted Gitea remote.  All other local failures (I/O,
    permission, timeout) fail closed without fallback.
    """

    validate_base_ref(base_ref)
    if not base_ref:
        if not os.environ.get("MCP_AGENT_SOURCE_ROOT", "").strip():
            return None
        raise ValueError("managed OpenCode tasks require an exact base_ref")

    bundle_raw = managed_source_bundle_path(project, base_ref)
    if bundle_raw is None:
        return None

    with _managed_publication_admission(project):
        return _publish_managed_source_bundle(project, base_ref, Path(bundle_raw))


def _publish_managed_source_bundle(
    project: str, base_ref: str, bundle_path: Path,
) -> ManagedSourcePublication:
    expected = base_ref.lower()

    if bundle_path.is_file():
        try:
            return bind_publication_bytes(bundle_path, expected)
        except ManagedSourceBundleError:
            # A pre-existing artifact that fails verification is not
            # consumable: fall through and attempt a clean rebuild instead
            # of handing it to workers.
            pass

    project_root = Path(get_registry().project_info(project)["root"])
    local_state = (
        LocalSourceState.SHALLOW
        if _source_is_shallow(project_root)
        else LocalSourceState.FULL
    )
    if choose_publication_route(local_state) is PublicationRoute.TRUSTED_REMOTE:
        return _materialize_from_remote(project, expected, bundle_path)

    try:
        _run_git(
            ["cat-file", "-e", f"{base_ref}^{{commit}}"],
            cwd=project_root,
            safe_directory=project_root,
        )
    except ManagedSourceBundleError as exc:
        if _is_missing_object_error(exc) or (
            re.fullmatch(r"[0-9a-fA-F]{40}", base_ref)
            and "timed out during git cat-file" in str(exc)
        ):
            local_state = LocalSourceState.MISSING_COMMIT
        else:
            raise

    if choose_publication_route(local_state) is PublicationRoute.TRUSTED_REMOTE:
        return _materialize_from_remote(project, expected, bundle_path)

    source_objects_raw = _run_git(
        ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
        cwd=project_root,
        safe_directory=project_root,
    ).strip()
    source_objects = Path(source_objects_raw)
    if not source_objects.is_dir():
        raise ManagedSourceBundleError(
            "registered source object database is unavailable"
        )

    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{expected}.", suffix=".bundle.tmp", dir=bundle_path.parent
    )
    os.close(temp_fd)
    temp_bundle = Path(temp_name)
    temp_bundle.unlink()

    try:
        with tempfile.TemporaryDirectory(prefix="mcp-agent-source-") as bare_dir:
            bare = Path(bare_dir) / "source.git"
            _run_git(["init", "--bare", str(bare)])
            alternates = bare / "objects" / "info" / "alternates"
            alternates.parent.mkdir(parents=True, exist_ok=True)
            alternates.write_text(f"{source_objects}\n", encoding="utf-8")
            _run_git(
                [f"--git-dir={bare}", "update-ref", "refs/heads/source", base_ref]
            )
            fetched = _run_git(
                [f"--git-dir={bare}", "rev-parse", "refs/heads/source^{commit}"]
            ).strip().lower()
            if fetched != expected:
                raise ManagedSourceBundleError(
                    "managed source fetch resolved to an unexpected commit"
                )
            _run_git(
                [
                    f"--git-dir={bare}",
                    "bundle",
                    "create",
                    str(temp_bundle),
                    "refs/heads/source",
                ]
            )

        if _bundle_head(temp_bundle) != expected:
            raise ManagedSourceBundleError("managed source bundle verification failed")

        _assert_bundle_usable(temp_bundle, expected, full_proof=True)

        os.replace(temp_bundle, bundle_path)
        return bind_publication_bytes(bundle_path, expected)
    finally:
        temp_bundle.unlink(missing_ok=True)
