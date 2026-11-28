"""Project patch application service (P19.2b).

Encapsulates the transactional multi-file patch flow for
POST /api/projects/*/apply-patch: parse, validate, dry-run preview,
backup -> atomic write -> rollback on failure. HTTP mapping stays in the
router; this module raises PatchValidationError / HashMismatchError /
RollbackFailedError / ProjectNotFoundError.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any

from app.models import ProjectPatchApplyResponse, ProjectPatchFileResult
from app.patch_apply import (
    PatchApplier,
    PatchValidationError,
    RollbackFailedError,
)
from app.workspace.maintenance import candidate_directory_admission, managed_candidate_root

logger = logging.getLogger(__name__)


class ProjectNotFoundError(Exception):
    """Requested project is not registered in the workspace registry."""


def _resolve_within_root(project_root: Path, rel_path: str) -> Path:
    """Resolve rel_path against project_root and reject any escape.

    f["path"] comes straight from the unified diff's source-file header —
    fully attacker-controlled via the raw patch text, with no traversal
    filtering anywhere in patch_apply.py. A path like "../../../etc/passwd"
    (or even a plain absolute path — `Path(root) / "/etc/passwd"` silently
    discards `root` entirely, a well-known pathlib pitfall) would resolve
    outside project_root, and the caller only needs the "project:patch"
    scope, not the master key, to reach this. Resolve first, then check
    containment on the resolved path — this catches both cases regardless
    of how the escape was constructed.
    """
    full_path = (project_root / rel_path).resolve()
    resolved_root = project_root.resolve()
    if full_path != resolved_root and resolved_root not in full_path.parents:
        raise PatchValidationError(f"Path escapes project root: {rel_path!r}")
    return full_path


def _resolve_unique_targets(
    project_root: Path, files: list[dict[str, Any]],
) -> list[tuple[Path, dict[str, Any]]]:
    """Reject repeated resolved destinations before reading or writing preimages."""
    seen: set[Path] = set()
    targets: list[tuple[Path, dict[str, Any]]] = []
    for file_info in files:
        target = _resolve_within_root(project_root, file_info["path"])
        if target in seen:
            raise PatchValidationError(
                f"Duplicate resolved patch target: {file_info['path']!r}"
            )
        seen.add(target)
        targets.append((target, file_info))
    return targets


async def apply_project_patch(
    project: str,
    *,
    patch: str,
    strip: int = 0,
    expected_hashes: dict[str, str] | None = None,
    dry_run: bool = False,
) -> ProjectPatchApplyResponse:
    """Apply a unified diff patch to project files with hash verification and rollback."""
    applier = PatchApplier()
    rid = uuid.uuid4().hex[:12]

    # Validate patch size
    applier._validate_patch_size(len(patch.encode("utf-8")))

    # Parse patch
    files = applier._parse_patch(patch, strip=strip)

    # Validate limits
    applier._validate_file_count(len(files))
    total_hunks = sum(f["hunk_count"] for f in files)
    applier._validate_hunk_count(total_hunks)

    # Validate forbidden ops
    applier._validate_no_forbidden_ops(files)

    # Resolve project path via workspace registry
    from app.workspace.registry import get_registry

    try:
        registry = get_registry()
        project_root = registry._policy._resolve_project_root(project)
    except Exception as exc:
        raise ProjectNotFoundError(f"Project not found: {project}") from exc

    file_results: list[ProjectPatchFileResult] = []

    # Dry run: apply in memory only
    if dry_run:
        preview_parts = []
        for full_path, f in _resolve_unique_targets(project_root, files):
            if full_path.exists():
                original = full_path.read_text(encoding="utf-8", errors="replace")
            else:
                original = ""
            if f.get("is_delete"):
                preview_parts.append(f"--- {f['path']}\n+++ /dev/null\n{original}")
            else:
                new_content = applier._apply_in_memory(original, f)
                if original != new_content:
                    preview_parts.append(f"--- {f['path']}\n+++ {f['path']}\n{new_content}")
            file_results.append(
                ProjectPatchFileResult(
                    path=f["path"],
                    status="dry_run",
                    hunks_applied=f["hunk_count"],
                )
            )
        return ProjectPatchApplyResponse(
            success=True,
            files_applied=len(files),
            files_failed=0,
            hunks_applied=total_hunks,
            preview="\n".join(preview_parts),
            files=file_results,
        )

    candidate = managed_candidate_root(project_root)
    if candidate is not None:
        with candidate_directory_admission(candidate, exclusive=False):
            return _apply_patch_files(project_root, applier, files, rid, expected_hashes)
    return _apply_patch_files(project_root, applier, files, rid, expected_hashes)


def _entry_version(path: Path) -> tuple[int, int, int, int, int, int] | None:
    """Snapshot a directory entry without following a replacement symlink."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    return (
        entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size,
        entry.st_mtime_ns, entry.st_ctime_ns,
    )


def _artifact_owned(path: Path, identity: tuple[int, int]) -> bool:
    entry = path.lstat()
    return stat.S_ISREG(entry.st_mode) and (entry.st_dev, entry.st_ino) == identity


def _cleanup_owned_artifact(path: Path, identity: tuple[int, int] | None) -> None:
    """Never sweep prior transaction evidence or an entry replaced by another writer."""
    if identity is None:
        return
    try:
        if not _artifact_owned(path, identity):
            logger.warning("Patch artifact identity changed; retained: %s", path)
            return
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Patch artifact cleanup failed; retained: %s", path, exc_info=True)


def _apply_patch_files(
    project_root: Path,
    applier: PatchApplier,
    files: list[dict[str, Any]],
    rid: str,
    expected_hashes: dict[str, str] | None,
) -> ProjectPatchApplyResponse:
    """Apply and roll back under the caller's maintenance admission."""
    file_results: list[ProjectPatchFileResult] = []
    # Apply: read, verify hashes, apply in memory
    prepared: list[tuple[Path, str, str, int, bool]] = []

    for full_path, f in _resolve_unique_targets(project_root, files):

        # Check file size
        if full_path.exists():
            file_size = full_path.stat().st_size
            if file_size > applier.MAX_FILE_SIZE:
                raise PatchValidationError(
                    f"File '{f['path']}' is {file_size} bytes, exceeds {applier.MAX_FILE_SIZE} limit"
                )
            original = full_path.read_text(encoding="utf-8", errors="replace")
        else:
            original = ""

        # Verify hash for existing files
        if full_path.exists() and expected_hashes and f["path"] in expected_hashes:
            applier._check_hash(f["path"], original, expected_hashes[f["path"]])

        is_delete = bool(f.get("is_delete"))
        if is_delete and not full_path.exists():
            raise PatchValidationError(
                f"Cannot delete '{f['path']}': file not found"
            )

        new_content = applier._apply_in_memory(original, f)
        prepared.append((full_path, original, new_content, f["hunk_count"], is_delete))

    # Transactional write with rollback
    completed: list[tuple[Path, Path, bool, tuple[int, int] | None]] = []

    for full_path, _original, new_content, _hunk_count, is_delete in prepared:
        backup = full_path.parent / f".{full_path.name}.mcp-patch-{rid}.bak"
        tmp = full_path.parent / f".{full_path.name}.mcp-patch-{rid}.tmp"
        existed_before = full_path.exists()
        backup_identity: tuple[int, int] | None = None
        tmp_identity: tuple[int, int] | None = None
        target_before = None
        target_observed = False

        try:
            target_before = _entry_version(full_path)
            target_observed = True
            # Reserve exact artifact names exclusively; never overwrite
            # evidence from another operation, even on a request-id collision.
            if existed_before:
                with backup.open("xb") as dst:
                    entry = os.fstat(dst.fileno())
                    backup_identity = (entry.st_dev, entry.st_ino)
                    with full_path.open("rb") as src:
                        shutil.copyfileobj(src, dst)
                shutil.copystat(full_path, backup)

            if is_delete:
                # /dev/null target means "delete this file" — remove it
                # instead of writing (a 0-byte/1-byte leftover is not a
                # deletion). Backup above + rename-based rollback below
                # restore the file if a later write in the batch fails.
                os.remove(str(full_path))
            else:
                # Write and fsync through the exclusively created descriptor.
                with tmp.open("x", encoding="utf-8") as dst:
                    entry = os.fstat(dst.fileno())
                    tmp_identity = (entry.st_dev, entry.st_ino)
                    dst.write(new_content)
                    dst.flush()
                    os.fsync(dst.fileno())

                # Atomic rename
                os.rename(str(tmp), str(full_path))

            completed.append((full_path, backup, existed_before, backup_identity))

        except Exception as exc:
            logger.error("Patch write failed for %s: %s", full_path, exc)
            # Rollback completed files
            rollback_errors = []
            for rb_path, rb_backup, rb_existed_before, rb_identity in reversed(completed):
                try:
                    if rb_existed_before:
                        if rb_identity is None or not _artifact_owned(rb_backup, rb_identity):
                            raise OSError("rollback backup identity changed")
                        os.rename(str(rb_backup), str(rb_path))
                    else:
                        os.remove(str(rb_path))
                except Exception as rb_exc:
                    rollback_errors.append(f"{rb_path}: {rb_exc}")
                    logger.error("Rollback failed for %s: %s", rb_path, rb_exc)

            # The failed step is not in completed. Reconcile its original
            # entry before discarding its own staging/backup files. An
            # ambiguous write/delete outcome must retain recovery evidence.
            if target_observed:
                try:
                    if _entry_version(full_path) != target_before:
                        rollback_errors.append(f"{full_path}: failed step changed target")
                except OSError as observation_error:
                    rollback_errors.append(f"{full_path}: {observation_error}")

            if rollback_errors:
                raise RollbackFailedError(
                    f"Write failed for {full_path} and rollback also failed: "
                    + "; ".join(rollback_errors)
                ) from exc

            if target_observed:
                _cleanup_owned_artifact(tmp, tmp_identity)
                _cleanup_owned_artifact(backup, backup_identity)

            file_results.append(
                ProjectPatchFileResult(
                    path=str(full_path.relative_to(project_root)),
                    status="failed",
                    error=str(exc),
                )
            )
            return ProjectPatchApplyResponse(
                success=False,
                files_applied=0,
                files_failed=1,
                hunks_applied=0,
                errors=file_results,
                files=file_results,
            )

    # Successful renames consumed their staging entries. Remove only backups
    # actually created by this operation; never unlink an unrelated temp name.
    for _, rb_backup, _, rb_identity in completed:
        _cleanup_owned_artifact(rb_backup, rb_identity)

    file_results = [
        ProjectPatchFileResult(
            path=str(p.relative_to(project_root)),
            status="applied",
            hunks_applied=h,
        )
        for p, _, _, h, _ in prepared
    ]

    return ProjectPatchApplyResponse(
        success=True,
        files_applied=len(prepared),
        files_failed=0,
        hunks_applied=sum(h for _, _, _, h, _ in prepared),
        files=file_results,
    )
