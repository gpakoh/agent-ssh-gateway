"""Write/edit tools for workspace projects.

Provides project_file_write (create/overwrite), project_file_edit (search/replace),
and project_apply_patch (unified diff). All writes are validated through
WorkspacePolicy.validate_write, use symlink-safe preflight, and atomically
write via os.replace().
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import inspect
import logging
import os
import re
import stat
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from app.workspace.files import _is_binary_path
from app.workspace.maintenance import candidate_directory_admission, managed_candidate_root
from app.workspace.policy import SymlinkEscapeError, WorkspacePolicyError
from app.workspace.registry import WorkspaceRegistry, get_registry

logger = logging.getLogger(__name__)

# Default cap for write operations
_WRITE_MAX_BYTES = 1_000_000
_CREATE_PARENTS_MAX_DEPTH = 16
_CREATE_PARENTS_MAX_COMPONENT_BYTES = 255


# ── Exceptions ──────────────────────────────────────────────────


class WriteError(WorkspacePolicyError):
    """Raised when a write operation fails due to content or policy."""


class ParentMissingError(WriteError):
    """Raised when a write target's parent is absent and creation is disabled."""


# ── Shared helpers ───────────────────────────────────────────────


def _exact_read(
    file_path: Path, max_bytes: int = _WRITE_MAX_BYTES, *, label: str = ""
) -> tuple[str, int]:
    """Read an entire text file, rejecting files that exceed *max_bytes*.

    Unlike ``project_file_read`` (which truncates), this helper rejects
    files larger than *max_bytes*.  Used by edit/patch tools that need
    full content for safe mutation.

    Args:
        file_path: absolute path to the file.
        max_bytes: maximum allowed file size (default 1 MB).
        label: optional relative path for error messages (avoids leaking
            host absolute paths).

    Returns:
        Tuple of (content: str, size: int).

    Raises:
        WorkspacePolicyError: file not found, is a directory, binary,
            exceeds max_bytes, or not valid UTF-8.
    """
    display = label or file_path.name
    if not file_path.exists():
        raise WorkspacePolicyError(f"File not found: {display}")
    if file_path.is_dir():
        raise WorkspacePolicyError(f"Path is a directory, not a file: {display}")

    if _is_binary_path(file_path):
        raise WorkspacePolicyError("Binary content is not returned")

    file_size = file_path.stat().st_size
    if file_size > max_bytes:
        raise WorkspacePolicyError(
            f"File size {file_size} exceeds maximum of {max_bytes} bytes"
        )

    raw = file_path.read_bytes()
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkspacePolicyError(
            f"Cannot decode file as UTF-8: {display}"
        ) from exc

    return content, file_size


def _symlink_safe_preflight(target_path: Path, project_root: Path) -> None:
    """Check that no component in *target_path* is a symlink.

    Walks every path component from *project_root* to the final target.
    If any existing component is a symlink the write is rejected.

    This is stricter than ``validate_write``'s resolve-time check: it
    catches intermediate symlinks that resolve within the project root.

    Raises:
        SymlinkEscapeError: any path component is a symlink.
        WorkspacePolicyError: target is outside project_root.
    """
    try:
        relative = target_path.relative_to(project_root)
    except ValueError as exc:
        raise WorkspacePolicyError(
            "Path is not under project root"
        ) from exc

    partial = project_root
    for part in relative.parts:
        partial = partial / part
        if partial.is_symlink():
            raise SymlinkEscapeError(
                f"Symlink component rejected: .../{'/'.join(relative.parts)} is a symlink"
            )


def _validate_parent_creation_parts(parts: tuple[str, ...]) -> None:
    """Validate parent path shape without touching the filesystem."""
    if len(parts) > _CREATE_PARENTS_MAX_DEPTH:
        raise WriteError(
            f"Parent path depth exceeds maximum of {_CREATE_PARENTS_MAX_DEPTH} components"
        )
    for part in parts:
        if len(part.encode("utf-8")) > _CREATE_PARENTS_MAX_COMPONENT_BYTES:
            raise WriteError(
                "Parent path component exceeds maximum of "
                f"{_CREATE_PARENTS_MAX_COMPONENT_BYTES} UTF-8 bytes"
            )


def _create_parent_directories(target_path: Path, project_root: Path) -> list[str]:
    """Create a bounded missing parent chain below *project_root*.

    The complete relative parent path is validated before the first mkdir so
    invalid depth/name input cannot leave a partial directory tree behind.
    Existing components must be real directories, never symlinks.
    """
    try:
        relative_parent = target_path.parent.relative_to(project_root)
    except ValueError as exc:
        raise WorkspacePolicyError("Parent path is not under project root") from exc

    parts = relative_parent.parts
    _validate_parent_creation_parts(parts)

    created: list[str] = []
    current = project_root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise SymlinkEscapeError(
                f"Symlink component rejected: .../{relative_parent.as_posix()} is a symlink"
            )
        if current.exists():
            if not current.is_dir():
                raise WriteError("Parent path component is not a directory")
            continue
        try:
            current.mkdir(mode=0o755)
        except FileExistsError:
            if current.is_symlink() or not current.is_dir():
                raise WriteError("Parent path changed during creation") from None
        except OSError as exc:
            safe_msg = getattr(exc, "strerror", None) or type(exc).__name__
            raise WriteError(f"Parent directory creation failed: {safe_msg}") from exc
        if current.is_symlink() or not current.is_dir():
            raise WriteError("Parent directory creation could not be verified")
        created.append(current.relative_to(project_root).as_posix())

    _symlink_safe_preflight(target_path, project_root)
    return created


def _atomic_write(target_path: Path, content_bytes: bytes) -> None:
    """Write *content_bytes* to *target_path* atomically.

    Uses a unique temp file with exclusive creation (``O_EXCL``) to prevent
    symlink-follow attacks on the temp path, then ``os.replace()`` on the
    same filesystem.  If the write fails the temp file is cleaned up and the
    original target is never touched.

    Raises:
        WriteError: parent directory missing, write failed.
    """
    if not target_path.parent.exists():
        raise ParentMissingError("Parent directory does not exist")

    # Unique, unpredictable name in the same directory
    unique_suffix = f".{uuid.uuid4().hex}.tmp"
    tmp_path = target_path.parent / (target_path.name + unique_suffix)

    # Preserve the original file's permission bits; a fresh file keeps 0644.
    try:
        mode = stat.S_IMODE(target_path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644

    created_tmp = False
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created_tmp = True
        with os.fdopen(fd, "wb") as f:
            f.write(content_bytes)

        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target_path)
    except WriteError:
        raise
    except Exception as exc:
        if created_tmp and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        # OSError strerror is path-safe; str(exc) may include paths — strip them
        safe_msg = getattr(exc, "strerror", None) or re.sub(
            r"[:']?/[^\s:'\"]+", "", str(exc)
        ).strip(" :'")
        if not safe_msg:
            safe_msg = type(exc).__name__
        raise WriteError(f"Write failed: {safe_msg}") from exc


def _make_diff(old_content: str, new_content: str, file_label: str = "") -> str:
    """Compute a unified diff string between two text contents.

    Uses ``a/`` and ``b/`` prefixes (git-style) on the file labels.

    Returns empty string when there is no difference.
    """
    old_label = f"a/{file_label}" if file_label else ""
    new_label = f"b/{file_label}" if file_label else ""
    old_lines = old_content.splitlines(keepends=True)
    new_lines = new_content.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(old_lines, new_lines, old_label, new_label, n=3)
    )
    return "".join(diff_lines)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _candidate_writer(func: Callable[_P, _R]) -> Callable[_P, _R]:
    signature = inspect.signature(func)

    @functools.wraps(func)
    def admitted(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        bound = signature.bind(*args, **kwargs)
        registry = bound.arguments.get("registry") or get_registry()
        # Use the registered physical root, not the caller-controlled ID.
        root = registry._policy._resolve_project_root(bound.arguments["project_id"])
        candidate = managed_candidate_root(root)
        if candidate is None:
            return func(*args, **kwargs)
        # Retain the exact registry whose root was admitted, even if the
        # registry cache is reloaded while this request is executing.
        bound.arguments["registry"] = registry
        with candidate_directory_admission(candidate, exclusive=False):
            return func(*bound.args, **bound.kwargs)

    return admitted


# ── Public tools ─────────────────────────────────────────────────


@_candidate_writer
def project_file_write(
    project_id: str,
    relative_path: str,
    content: str,
    max_bytes: int = _WRITE_MAX_BYTES,
    registry: WorkspaceRegistry | None = None,
    safe: bool = False,
    create_parents: bool = False,
) -> dict[str, Any]:
    """Write (create or overwrite) a UTF-8 text file inside a project.

    Args:
        project_id: registered project identifier.
        relative_path: project-relative file path.
        content: UTF-8 text content to write.
        max_bytes: maximum allowed content size (default 1 MB).
        registry: optional WorkspaceRegistry instance.
        safe: if True, include change receipt in response.
        create_parents: if True, create a bounded missing parent chain under
            the registered project root. Defaults to False.

    Returns:
        Dict with project_id, path, size, encoding.
        If safe=True, includes nested receipt dict.

    Raises:
        WriteError: content exceeds max_bytes, binary content, or write failed.
        HiddenPathError: write to hidden/secret path denied.
        SymlinkEscapeError: any path component is a symlink.
        ScopeDeniedError: project:write scope required.
        TraversalError: path traversal detected.
        WorkspacePolicyError: path is a directory or parent dir missing.
    """
    if create_parents:
        _validate_parent_creation_parts(Path(relative_path).parent.parts)

    r = registry or get_registry()
    full = r._policy.validate_write(project_id, relative_path)
    project_root = r._policy._resolve_project_root(project_id)

    if full.exists() and full.is_dir():
        raise WorkspacePolicyError(
            f"Path is a directory, not a file: {relative_path}"
        )

    _symlink_safe_preflight(full, project_root)

    utf8_bytes = content.encode("utf-8")

    if len(utf8_bytes) > max_bytes:
        raise WriteError(
            f"Content exceeds maximum size of {max_bytes} bytes"
        )

    if b"\x00" in utf8_bytes:
        raise WriteError("Binary content is not allowed")

    created_parent_directories: list[str] = []
    if not full.parent.exists():
        if not create_parents:
            raise ParentMissingError("Parent directory does not exist")
        created_parent_directories = _create_parent_directories(full, project_root)

    before_content = None
    if safe:
        from app.workspace.receipts import read_file_bytes
        raw, _ = read_file_bytes(full)
        if raw is not None:
            before_content = raw.decode("utf-8", errors="replace")

    _atomic_write(full, utf8_bytes)

    result: dict[str, Any] = {
        "project_id": project_id,
        "path": relative_path,
        "size": len(utf8_bytes),
        "encoding": "utf-8",
        "parent_creation": {
            "requested": create_parents,
            "created": created_parent_directories,
            "verified": all(
                (project_root / relative_parent).is_dir()
                and not (project_root / relative_parent).is_symlink()
                for relative_parent in created_parent_directories
            ),
        },
        "post_write": _post_write_confirmation(
            project_id=project_id,
            relative_path=relative_path,
            target_path=full,
            expected_content=content,
        ),
    }

    if safe:
        from app.workspace.receipts import make_receipt
        receipt = make_receipt(
            project_id=project_id,
            relative_path=relative_path,
            operation="write",
            file_path=full,
            before_content=before_content,
            after_content=content,
        )
        result["receipt"] = receipt.to_dict()

    return result


@_candidate_writer
def project_file_edit(
    project_id: str,
    relative_path: str,
    old_string: str,
    new_string: str,
    max_bytes: int = _WRITE_MAX_BYTES,
    registry: WorkspaceRegistry | None = None,
    safe: bool = False,
) -> dict[str, Any]:
    """Edit a file by replacing the first occurrence of old_string with new_string.

    Args:
        project_id: registered project identifier.
        relative_path: project-relative file path.
        old_string: literal string to find and replace (must not be empty).
        new_string: replacement string.
        max_bytes: maximum file size in bytes (default 1 MB).
        registry: optional WorkspaceRegistry instance.
        safe: if True, include change receipt in response.

    Returns:
        Dict with project_id, path, size, encoding, old_string, new_string,
        diff, replaced. If safe=True, includes nested receipt dict.

    Raises:
        WriteError: old_string empty, not found, content exceeds max.
        HiddenPathError: write to hidden/secret path denied.
        SymlinkEscapeError: any path component is a symlink.
        ScopeDeniedError: project:write scope required.
        TraversalError: path traversal detected.
    """
    if not old_string:
        raise WriteError("old_string must not be empty")

    r = registry or get_registry()
    full = r._policy.validate_write(project_id, relative_path)
    project_root = r._policy._resolve_project_root(project_id)

    _symlink_safe_preflight(full, project_root)

    old_content, file_size = _exact_read(full, max_bytes, label=relative_path)

    if old_string not in old_content:
        raise WriteError("old_string not found in file content")

    if old_string == new_string:
        from app.workspace.receipts import compute_hash

        result: dict[str, Any] = {
            "project_id": project_id,
            "path": relative_path,
            "size": file_size,
            "encoding": "utf-8",
            "old_string": old_string,
            "new_string": new_string,
            "diff": "",
            "replaced": False,
            "post_write": _post_write_confirmation(
                project_id=project_id,
                relative_path=relative_path,
                target_path=full,
                expected_content=old_content,
            ),
        }
        if safe:
            result["receipt"] = {
                "before_hash": compute_hash(old_content),
                "after_hash": compute_hash(old_content),
                "size_before": file_size,
                "size_after": file_size,
                "changed": False,
                "verified": True,
                "diff_summary": "edit: no change",
            }
        return result

    new_content = old_content.replace(old_string, new_string, 1)
    new_bytes = new_content.encode("utf-8")

    if len(new_bytes) > max_bytes:
        raise WriteError(
            f"Content after edit exceeds maximum of {max_bytes} bytes"
        )

    diff = _make_diff(old_content, new_content, relative_path)

    _atomic_write(full, new_bytes)

    result = {
        "project_id": project_id,
        "path": relative_path,
        "size": len(new_bytes),
        "encoding": "utf-8",
        "old_string": old_string,
        "new_string": new_string,
        "diff": diff,
        "replaced": True,
        "post_write": _post_write_confirmation(
            project_id=project_id,
            relative_path=relative_path,
            target_path=full,
            expected_content=new_content,
        ),
    }

    if safe:
        from app.workspace.receipts import make_receipt

        receipt = make_receipt(
            project_id=project_id,
            relative_path=relative_path,
            operation="edit",
            file_path=full,
            before_content=old_content,
            after_content=new_content,
        )
        result["receipt"] = receipt.to_dict()

    return result


# ── Patch helpers ────────────────────────────────────────────────


class PatchError(WorkspacePolicyError):
    """Raised when a patch cannot be applied."""


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,\d+)? @@(.*)$")


def _parse_unified_diff(patch_text: str) -> list[dict[str, Any]]:
    """Parse a unified diff into a list of hunks.

    Each hunk dict has:
        - old_start: int
        - old_count: int
        - old_lines: list[str]  (context + removed, without +/- prefix)
        - new_lines: list[str]  (context + added, without +/- prefix)
        - removed: list[str]    (lines with - prefix)
        - added: list[str]      (lines with + prefix)
        - context: list[str]    (lines with no prefix)
    """
    lines = patch_text.splitlines()
    hunks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in lines:
        m = _HUNK_HEADER_RE.match(line)
        if m:
            if current is not None:
                hunks.append(current)
            current = {
                "old_start": int(m.group(1)),
                "old_count": int(m.group(2)) if m.group(2) is not None else 1,
                "old_lines": [],
                "new_lines": [],
                "removed": [],
                "added": [],
                "context": [],
            }
            continue

        if current is None:
            continue

        if line.startswith("-"):
            content = line[1:]
            current["old_lines"].append(content)
            current["removed"].append(content)
        elif line.startswith("+"):
            content = line[1:]
            current["new_lines"].append(content)
            current["added"].append(content)
        elif line.startswith(" ") or line == "":
            content = line[1:] if line.startswith(" ") else ""
            current["old_lines"].append(content)
            current["new_lines"].append(content)
            current["context"].append(content)

    if current is not None:
        hunks.append(current)

    return hunks


def _apply_hunks(old_lines: list[str], hunks: list[dict[str, Any]]) -> list[str]:
    """Apply hunks to old_lines and return new_lines.

    Raises PatchError if any hunk context doesn't match.
    """
    result = list(old_lines)
    offset = 0

    for i, hunk in enumerate(hunks):
        old_lines_hunk = hunk["old_lines"]
        new_lines_hunk = hunk["new_lines"]
        empty_old_range = hunk["old_count"] == 0
        if empty_old_range != (not old_lines_hunk):
            raise PatchError(f"Hunk {i + 1}: inconsistent empty old range")

        # A zero-length unified diff range denotes the gap AFTER old_start
        # lines, including gap 0 before the first line. Nonempty ranges
        # instead identify the first old line using one-based numbering.
        original_start = hunk["old_start"] if empty_old_range else hunk["old_start"] - 1
        old_start = original_start + offset

        # A zero-context, pure-insertion hunk has old_lines_hunk == [], so
        # the per-line loop below never runs and never validates old_start
        # on its own -- check it explicitly first.
        if old_start < 0 or old_start > len(result):
            raise PatchError(
                f"Hunk {i + 1}: start line {hunk['old_start']} out of range"
            )

        # Validate context lines match
        for j, expected in enumerate(old_lines_hunk):
            idx = old_start + j
            if idx < 0 or idx >= len(result):
                raise PatchError(
                    f"Hunk {i + 1}: context line {j + 1} out of range"
                )
            if result[idx] != expected:
                raise PatchError(
                    f"Hunk {i + 1}: context line {j + 1} mismatch: "
                    f"expected {expected!r}, got {result[idx]!r}"
                )

        # Replace the old lines with new lines
        result[old_start : old_start + len(old_lines_hunk)] = new_lines_hunk
        offset += len(new_lines_hunk) - len(old_lines_hunk)

    return result


def _compute_backup_hash(content: str) -> str:
    """Compute SHA-256 hash of content for audit."""
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _post_write_confirmation(
    *,
    project_id: str,
    relative_path: str,
    target_path: Path,
    expected_content: str | None,
    deleted: bool = False,
) -> dict[str, Any]:
    """Return a same-plane, host-path-free post-mutation verification receipt."""
    exists = target_path.exists()
    if deleted:
        return {
            "project_id": project_id,
            "path": relative_path,
            "file_exists": exists,
            "current_hash": None,
            "expected_hash": None,
            "verified": not exists,
        }

    if expected_content is None:
        raise WriteError("post-write verification requires expected content")
    expected_bytes = expected_content.encode("utf-8")
    expected_hash = "sha256:" + hashlib.sha256(expected_bytes).hexdigest()
    try:
        current_bytes = target_path.read_bytes()
    except OSError as exc:
        raise WriteError("Post-write verification failed: file could not be read") from exc
    current_hash = "sha256:" + hashlib.sha256(current_bytes).hexdigest()
    verified = exists and current_hash == expected_hash
    if not verified:
        raise WriteError("Post-write verification failed: persisted bytes do not match expected content")
    return {
        "project_id": project_id,
        "path": relative_path,
        "file_exists": True,
        "current_hash": current_hash,
        "expected_hash": expected_hash,
        "verified": True,
    }


def _is_deletion_patch(patch_text: str) -> bool:
    """Detect a unified diff whose new-side file is ``/dev/null``.

    Git's convention for "file deleted" is a diff whose target is
    ``/dev/null`` (``+++ /dev/null``). ``_parse_unified_diff`` ignores
    ``---``/``+++`` header lines entirely and only consumes ``@@`` hunks,
    so without this check a deletion patch applied the hunks in memory
    (all lines removed) and the trailing-newline preservation wrote the
    file back as a 1-byte "\n" — the file survived as empty garbage.
    """
    for line in patch_text.splitlines():
        stripped = line.rstrip("\r")
        if stripped.startswith("+++"):
            rest = stripped[3:].strip()
            if rest == "/dev/null":
                return True
    return False


# ── Public tool ──────────────────────────────────────────────────


def _validate_deletion_patch(patch_text: str, existing_content: str) -> None:
    """Require a matching full-file deletion hunk before unlinking any file.

    A bare `+++ /dev/null` marker cannot authorize a delete: it must
    describe the actual file's contents, with no unremoved or added lines.
    """
    hunks = _parse_unified_diff(patch_text)
    if not hunks:
        raise PatchError("Deletion patch must contain at least one hunk")
    if any(hunk["added"] for hunk in hunks):
        raise PatchError("Deletion patch cannot add lines")
    remaining = _apply_hunks(existing_content.splitlines(), hunks)
    if remaining:
        raise PatchError("Deletion patch must remove all existing lines")


@_candidate_writer
def project_apply_patch(
    project_id: str,
    relative_path: str,
    patch: str,
    max_bytes: int = _WRITE_MAX_BYTES,
    registry: WorkspaceRegistry | None = None,
    safe: bool = False,
) -> dict[str, Any]:
    """Apply a unified diff patch to a file inside a project.

    Args:
        project_id: registered project identifier.
        relative_path: project-relative file path.
        patch: unified diff text (single file).
        max_bytes: maximum file size in bytes (default 1 MB).
        registry: optional WorkspaceRegistry instance.
        safe: if True, include change receipt in response.

    Returns:
        Dict with project_id, path, size, encoding, applied, backup_hash.
        If safe=True, includes nested receipt dict.

    Raises:
        PatchError: patch format invalid, hunk conflict, file not found.
        WorkspacePolicyError: unknown project, traversal, symlink escape.
        HiddenPathError: write to hidden/secret path denied.
        ScopeDeniedError: project:write scope required.
    """
    r = registry or get_registry()
    full = r._policy.validate_write(project_id, relative_path)
    project_root = r._policy._resolve_project_root(project_id)

    _symlink_safe_preflight(full, project_root)

    old_content, file_size = _exact_read(full, max_bytes, label=relative_path)

    # Compute backup hash before any mutation
    backup_hash = _compute_backup_hash(old_content)

    # A unified diff targeting /dev/null means "delete this file".
    if _is_deletion_patch(patch):
        _validate_deletion_patch(patch, old_content)
        full.unlink()
        result: dict[str, Any] = {
            "project_id": project_id,
            "path": relative_path,
            "size": 0,
            "encoding": "utf-8",
            "applied": True,
            "deleted": True,
            "backup_hash": backup_hash,
            "post_write": _post_write_confirmation(
                project_id=project_id,
                relative_path=relative_path,
                target_path=full,
                expected_content=None,
                deleted=True,
            ),
        }
        if safe:
            from app.workspace.receipts import make_receipt

            receipt = make_receipt(
                project_id=project_id,
                relative_path=relative_path,
                operation="patch",
                file_path=full,
                before_content=old_content,
                after_content="",
                deleted=True,
            )
            result["receipt"] = receipt.to_dict()
        return result

    # Parse the patch
    hunks = _parse_unified_diff(patch)
    if not hunks:
        raise PatchError("No hunks found in patch")

    # Apply hunks
    old_lines = old_content.splitlines()
    try:
        new_lines = _apply_hunks(old_lines, hunks)
    except PatchError:
        raise
    except Exception as exc:
        raise PatchError(f"Failed to apply patch: {exc}") from exc

    # Preserve the file's original line-ending style: splitlines() stripped
    # \r from CRLF files and a bare "\n".join() would silently rewrite every
    # untouched line to LF. Match the dominant terminator instead.
    newline = "\r\n" if "\r\n" in old_content else "\n"
    new_content = newline.join(new_lines)
    if old_content.endswith("\n") and not new_content.endswith("\n"):
        new_content += newline

    new_bytes = new_content.encode("utf-8")

    if len(new_bytes) > max_bytes:
        raise WriteError(
            f"Patched content exceeds maximum of {max_bytes} bytes"
        )

    _atomic_write(full, new_bytes)

    result = {
        "project_id": project_id,
        "path": relative_path,
        "size": len(new_bytes),
        "encoding": "utf-8",
        "applied": True,
        "backup_hash": backup_hash,
        "post_write": _post_write_confirmation(
            project_id=project_id,
            relative_path=relative_path,
            target_path=full,
            expected_content=new_content,
        ),
    }

    if safe:
        from app.workspace.receipts import make_receipt

        receipt = make_receipt(
            project_id=project_id,
            relative_path=relative_path,
            operation="patch",
            file_path=full,
            before_content=old_content,
            after_content=new_content,
        )
        result["receipt"] = receipt.to_dict()

    return result
