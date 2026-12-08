"""Materialize exact commits from registered worktrees without cloning them directly.

A registered project can be readable while its Git metadata is owned by a
separate UID.  Top-level Git commands can be scoped with exact
``safe.directory`` entries, but ``git clone <registered-worktree>`` may spawn a
child Git process that re-opens that source and rejects it as dubious
ownership.  This module avoids that boundary entirely: the trusted process
reads the exact commit through top-level Git commands, exposes only the object
database to a temporary bare repository via alternates, creates a self-contained
bundle, and clones the bundle instead of the production checkout.

No system/global/repository Git configuration is modified and wildcard trust is
never used.
"""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from examples.mcp_server.git_trust import with_scoped_safe_directories

_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
_ALLOWED_OBJECT_FORMATS = frozenset({"sha1"})


class RegisteredSourceCloneError(RuntimeError):
    """Sanitized failure while staging an exact registered-source commit."""

    def __init__(
        self,
        message: str,
        *,
        phase: str,
        retryable: bool = False,
        exit_code: int | None = None,
        failure_class: str = "unclassified",
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.retryable = retryable
        self.exit_code = exit_code
        self.failure_class = failure_class


def _clean_env(base_env: Mapping[str, str] | None, *, home: Path) -> dict[str, str]:
    if base_env is None:
        env: dict[str, str] = {}
        for key in (
            "PATH",
            "LANG",
            "LC_ALL",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTPS_PROXY",
            "https_proxy",
            "NO_PROXY",
            "no_proxy",
        ):
            value = os.environ.get(key)
            if value:
                env[key] = value
    else:
        env = dict(base_env)
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _classify_git_failure(stderr: str) -> tuple[str, bool]:
    """Classify known Git failures without exposing arbitrary stderr or paths.

    Unknown exit codes remain non-retryable; an observed pre-mutation resource
    shortage is safe to reconsider only after checking the environment.
    """
    sample = stderr[:8192].lower()
    if any(marker in sample for marker in (
        "resource temporarily unavailable",
        "too many open files",
        "cannot fork",
    )):
        return "resource_pressure", True
    if "permission denied" in sample or "access is denied" in sample:
        return "permission_denied", False
    if any(marker in sample for marker in (
        "not a git bundle",
        "unrecognized bundle",
        "invalid bundle header",
    )):
        return "invalid_bundle", False
    return "git_failure", False


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    phase: str,
    timeout: int,
) -> str:
    try:
        # Git can spawn pack-objects, index-pack and other workers. subprocess.run
        # kills only the immediate child on timeout; its descendants may retain
        # CPU, object-pack handles and captured stdout/stderr pipes afterward.
        # Give every Git command a private process group so timeout teardown
        # cannot target the Gateway or an unrelated caller.
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            start_new_session=True,
        )
    except OSError as exc:
        raise RegisteredSourceCloneError(
            "registered source materialization could not execute Git",
            phase=phase,
            retryable=True,
            failure_class="git_spawn_error",
        ) from exc

    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit) as exc:
            # Cancellation has the same child ownership as a timeout.
            # The subprocess-created session has PGID == PID. SIGKILL the
            # entire private group, even if Git's leader has already exited.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                # A worker that created a new session could still hold the
                # pipe handles. Do not block waiting for its stdout/stderr.
                try:
                    process.kill()
                except ProcessLookupError:
                    pass  # The leader exited, but another session owns a pipe.
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
                process.wait(timeout=3)
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            raise RegisteredSourceCloneError(
                "registered source materialization timed out",
                phase=phase,
                retryable=True,
                failure_class="git_timeout",
            ) from exc

    if process.returncode != 0:
        failure_class, retryable = _classify_git_failure(stderr)
        raise RegisteredSourceCloneError(
            "registered source materialization Git command failed",
            phase=phase,
            retryable=retryable,
            exit_code=process.returncode,
            failure_class=failure_class,
        )
    return stdout.strip()


def _promote_verified_clone(
    staged: Path,
    destination: Path,
    *,
    original_destination: tuple[int, int] | None,
) -> None:
    """Publish a complete .git atomically without replacing the candidate root.

    The managed candidate caller pins its pre-created directory descriptor.
    Moving/replacing that directory would invalidate its ownership lease.
    A no-checkout Git clone contains only .git, so we can stage and verify
    the entire clone before installing that one directory.
    """
    try:
        contents = list(staged.iterdir())
        git_dir = staged / ".git"
        git_stat = git_dir.lstat()
    except OSError as exc:
        raise RegisteredSourceCloneError(
            "registered source staged clone cannot be inspected",
            phase="verify_staged_layout",
        ) from exc
    if (
        len(contents) != 1
        or contents[0].name != ".git"
        or not stat.S_ISDIR(git_stat.st_mode)
    ):
        raise RegisteredSourceCloneError(
            "registered source staged clone layout is unexpected",
            phase="verify_staged_layout",
        )

    created = False
    created_identity: tuple[int, int] | None = None
    try:
        if original_destination is None:
            # mkdir is exclusive: never replace a competing destination.
            destination.mkdir()
            created = True
            target_stat = destination.lstat()
            created_identity = target_stat.st_dev, target_stat.st_ino
        else:
            target_stat = destination.lstat()
        if (
            not stat.S_ISDIR(target_stat.st_mode)
            or (
                original_destination is not None
                and (target_stat.st_dev, target_stat.st_ino) != original_destination
            )
            or any(destination.iterdir())
        ):
            raise RegisteredSourceCloneError(
                "registered source destination changed during staging",
                phase="validate_destination",
            )
        # Moving only .git preserves an existing pinned candidate root inode.
        # No incomplete Git state is visible if clone or verification fails.
        git_dir.rename(destination / ".git")
    except (OSError, RegisteredSourceCloneError) as exc:
        if created and created_identity is not None:
            try:
                current = destination.lstat()
                if (
                    stat.S_ISDIR(current.st_mode)
                    and (current.st_dev, current.st_ino) == created_identity
                    and not any(destination.iterdir())
                ):
                    destination.rmdir()
            except OSError:
                pass
        if isinstance(exc, RegisteredSourceCloneError):
            raise
        raise RegisteredSourceCloneError(
            "registered source staged clone could not be published",
            phase="promote_destination",
            retryable=True,
        ) from exc


def _publish_verified_bundle(
    bundle: Path, destination: Path, *, original_destination: tuple[int, int] | None,
) -> None:
    """Publish only into a pre-created, still-identical empty directory."""
    if original_destination is None:
        raise RegisteredSourceCloneError(
            "registered bundle destination must be pre-created",
            phase="validate_destination",
        )
    try:
        fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino) != original_destination or os.listdir(fd):
                raise RegisteredSourceCloneError(
                    "registered bundle destination changed during staging",
                    phase="validate_destination",
                )
            # Same-filesystem, no-replace publication; the scratch link is
            # removed on exit, leaving one independent bundle artifact.
            os.link(bundle, "source.bundle", dst_dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except OSError as exc:
        raise RegisteredSourceCloneError(
            "registered bundle could not be published",
            phase="promote_destination",
            retryable=True,
        ) from exc


def _materialize_registered_commit(
    *,
    source_root: str | Path,
    expected_sha: str,
    destination: str | Path,
    base_env: Mapping[str, str] | None = None,
    timeout: int = 120,
    bundle_only: bool = False,
) -> None:
    """Materialize ``expected_sha`` without directly cloning ``source_root``.

    The source checkout is touched only by top-level Git commands whose trust is
    exact and process-local.  A temporary bare repository reads its object
    database through ``objects/info/alternates`` and emits a self-contained
    bundle.  The destination is cloned from that bundle with ``--no-checkout``;
    callers remain responsible for selecting/creating their desired branch or
    detached checkout afterwards.
    """
    expected = str(expected_sha or "").strip().lower()
    if not _SHA1_RE.fullmatch(expected):
        raise RegisteredSourceCloneError(
            "registered source expected commit is invalid",
            phase="validate_expected_sha",
            retryable=False,
        )

    try:
        source = Path(source_root).resolve(strict=True)
    except OSError as exc:
        raise RegisteredSourceCloneError(
            "registered source root is unavailable",
            phase="resolve_source",
            retryable=False,
        ) from exc
    if not source.is_dir() or not (source / ".git").exists():
        raise RegisteredSourceCloneError(
            "registered source must be a Git worktree",
            phase="resolve_source",
            retryable=False,
        )

    destination_path = Path(destination).absolute()
    if destination_path.is_symlink():
        raise RegisteredSourceCloneError(
            "registered source destination must not be a symlink",
            phase="validate_destination",
            retryable=False,
        )
    initial_destination_identity: tuple[int, int] | None = None
    if destination_path.exists():
        destination_stat = destination_path.lstat()
        if not stat.S_ISDIR(destination_stat.st_mode):
            raise RegisteredSourceCloneError(
                "registered source destination is not a directory",
                phase="validate_destination",
                retryable=False,
            )
        try:
            if any(destination_path.iterdir()):
                raise RegisteredSourceCloneError(
                    "registered source destination must be empty",
                    phase="validate_destination",
                    retryable=False,
                )
        except OSError as exc:
            raise RegisteredSourceCloneError(
                "registered source destination cannot be inspected",
                phase="validate_destination",
                retryable=True,
            ) from exc
        initial_destination_identity = destination_stat.st_dev, destination_stat.st_ino

    scratch_parent = destination_path.parent
    scratch_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".registered-source-", dir=str(scratch_parent)
    ) as scratch_raw:
        scratch = Path(scratch_raw)
        base = _clean_env(base_env, home=scratch)
        try:
            source_env = with_scoped_safe_directories(
                (source, source / ".git"),
                base_env=base,
            )
        except ValueError as exc:
            raise RegisteredSourceCloneError(
                "registered source Git trust configuration is invalid",
                phase="source_trust",
                retryable=False,
            ) from exc

        source_git_prefix = [
            "git",
            "-c",
            f"safe.directory={source}",
            "-c",
            f"safe.directory={source / '.git'}",
        ]
        object_format = _run(
            [*source_git_prefix, "rev-parse", "--show-object-format"],
            cwd=source,
            env=source_env,
            phase="source_object_format",
            timeout=min(timeout, 30),
        ).lower()
        if object_format not in _ALLOWED_OBJECT_FORMATS:
            raise RegisteredSourceCloneError(
                "registered source object format is unsupported",
                phase="source_object_format",
                retryable=False,
            )

        resolved = _run(
            [*source_git_prefix, "rev-parse", "--verify", f"{expected}^{{commit}}"],
            cwd=source,
            env=source_env,
            phase="resolve_expected_commit",
            timeout=min(timeout, 30),
        ).lower()
        if resolved != expected:
            raise RegisteredSourceCloneError(
                "registered source resolved an unexpected commit",
                phase="resolve_expected_commit",
                retryable=False,
            )

        source_objects_raw = _run(
            [
                *source_git_prefix,
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "objects",
            ],
            cwd=source,
            env=source_env,
            phase="resolve_source_objects",
            timeout=min(timeout, 30),
        )
        source_objects = Path(source_objects_raw)
        if not source_objects.is_dir():
            raise RegisteredSourceCloneError(
                "registered source object database is unavailable",
                phase="resolve_source_objects",
                retryable=False,
            )

        bare = scratch / "source.git"
        bundle = scratch / "source.bundle"
        _run(
            ["git", "init", "--quiet", "--bare", f"--object-format={object_format}", str(bare)],
            cwd=scratch,
            env=base,
            phase="init_staging_repo",
            timeout=min(timeout, 30),
        )
        alternates = bare / "objects" / "info" / "alternates"
        try:
            alternates.parent.mkdir(parents=True, exist_ok=True)
            alternates.write_text(f"{source_objects}\n", encoding="utf-8")
        except OSError as exc:
            raise RegisteredSourceCloneError(
                "registered source object bridge could not be prepared",
                phase="link_source_objects",
                retryable=True,
            ) from exc

        _run(
            ["git", f"--git-dir={bare}", "update-ref", "refs/heads/source", expected],
            cwd=scratch,
            env=base,
            phase="bind_expected_commit",
            timeout=min(timeout, 30),
        )
        staged = _run(
            ["git", f"--git-dir={bare}", "rev-parse", "refs/heads/source^{commit}"],
            cwd=scratch,
            env=base,
            phase="verify_staged_commit",
            timeout=min(timeout, 30),
        ).lower()
        if staged != expected:
            raise RegisteredSourceCloneError(
                "registered source staging resolved an unexpected commit",
                phase="verify_staged_commit",
                retryable=False,
            )
        _run(
            [
                "git",
                f"--git-dir={bare}",
                "bundle",
                "create",
                str(bundle),
                "refs/heads/source",
            ],
            cwd=scratch,
            env=base,
            phase="create_bundle",
            timeout=timeout,
        )
        _run(
            ["git", "-C", str(bare), "bundle", "verify", str(bundle)],
            cwd=scratch,
            env=base,
            phase="verify_bundle",
            timeout=timeout,
        )
        if bundle_only:
            # Verify prerequisite independence without the source alternates.
            # The consumer verifies the pack payload when cloning and checks
            # the exact commit before running any requested checks.
            alternates.unlink()
            _run(
                ["git", "-C", str(bare), "bundle", "verify", str(bundle)],
                cwd=scratch,
                env=base,
                phase="verify_self_contained_bundle",
                timeout=timeout,
            )
            heads = _run(
                ["git", "bundle", "list-heads", str(bundle)],
                cwd=scratch,
                env=base,
                phase="verify_bundle_head",
                timeout=min(timeout, 30),
            )
            if heads != f"{expected} refs/heads/source":
                raise RegisteredSourceCloneError(
                    "registered source bundle head does not match expected commit",
                    phase="verify_bundle_head",
                )
            _publish_verified_bundle(
                bundle, destination_path, original_destination=initial_destination_identity,
            )
            return
        # Clone into exclusively owned scratch; Git can leave partial .git
        # files when clone fails or times out. Never expose those in the
        # caller's already-pinned candidate root.
        staged_clone = scratch / "clone"
        _run(
            [
                "git",
                "clone",
                "--quiet",
                "--no-hardlinks",
                "--no-checkout",
                str(bundle),
                str(staged_clone),
            ],
            cwd=scratch,
            env=base,
            phase="clone_bundle",
            timeout=timeout,
        )
        staged_resolved = _run(
            ["git", "-C", str(staged_clone), "rev-parse", "--verify", f"{expected}^{{commit}}"],
            cwd=staged_clone,
            env=base,
            phase="verify_destination_commit",
            timeout=min(timeout, 30),
        ).lower()
        if staged_resolved != expected:
            raise RegisteredSourceCloneError(
                "registered source staged clone resolved an unexpected commit",
                phase="verify_destination_commit",
                retryable=False,
            )
        _promote_verified_clone(
            staged_clone,
            destination_path,
            original_destination=initial_destination_identity,
        )


def clone_registered_commit_via_bundle(
    *,
    source_root: str | Path,
    expected_sha: str,
    destination: str | Path,
    base_env: Mapping[str, str] | None = None,
    timeout: int = 120,
) -> None:
    """Publish an exact independent no-checkout clone."""
    _materialize_registered_commit(
        source_root=source_root, expected_sha=expected_sha, destination=destination,
        base_env=base_env, timeout=timeout,
    )


def materialize_registered_commit_bundle(
    *,
    source_root: str | Path,
    expected_sha: str,
    destination: str | Path,
    base_env: Mapping[str, str] | None = None,
    timeout: int = 120,
) -> None:
    """Publish a self-contained bundle into an existing empty destination.

    The consumer must clone the bundle and verify the exact commit before
    trusting its contents. No intermediate Git object database is created.
    """
    _materialize_registered_commit(
        source_root=source_root, expected_sha=expected_sha, destination=destination,
        base_env=base_env, timeout=timeout, bundle_only=True,
    )


__all__ = [
    "RegisteredSourceCloneError", "clone_registered_commit_via_bundle",
    "materialize_registered_commit_bundle",
]
