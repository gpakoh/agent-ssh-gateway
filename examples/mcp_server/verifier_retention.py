"""Bounded observation of historical verifier roots, never cleanup authority.

Join an existing modern verifier key with its exact current cleanup journal.
Only candidate_cleanup may perform a fresh delivery/reference/audit proof and
reclaim under the lineage, registry and verifier locks. No scan creates locks,
writes journals, removes data or opens a Git/network connection.
"""

from __future__ import annotations

import os
import re
import stat
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from examples.mcp_server.agent_source_lifecycle import open_directory
from examples.mcp_server.candidate_clone import (
    _PROJECT_ID_RE,
    CandidateCloneError,
    _candidate_clones_root,
    _cleanup_tombstone_path,
    _read_cleanup_tombstone,
    _registry_store_paths,
    _slug,
    _validate_branch,
    _validate_ref,
    _workspace_root,
)
from examples.mcp_server.verifier_storage import (
    _generated_trees,
    _lock_identity,
    _real_owned_dir,
    _trusted_base,
    verifier_project_root,
    verifier_root_config,
)

_ROOT_KEY = re.compile(r"(candidate-[A-Za-z0-9_.-]+)-[0-9a-f]{12}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_MAX_REGISTRY_BYTES = 16 * 1024**2
_MAX_ROOTS = 10000


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_nlink, info.st_mtime_ns, info.st_ctime_ns)


def _registered_ids(config_dir: Path) -> set[str]:
    """Read both registry stores once, including rows omitted by the resolver."""
    result: set[str] = set()
    for path in _registry_store_paths(config_dir):
        with open_directory(path.parent) as directory:
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=directory)
            except FileNotFoundError:
                if path == config_dir / "projects.yaml":
                    raise
                continue
            with os.fdopen(fd, "rb", buffering=0) as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or not 0 < before.st_size <= _MAX_REGISTRY_BYTES):
                    raise ValueError("unsafe registry")
                content = stream.read(before.st_size)
                after = os.fstat(stream.fileno())
                named = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if (len(content) != before.st_size or _identity(before) != _identity(after)
                        or _identity(before) != _identity(named)):
                    raise ValueError("unstable registry")
            value = yaml.safe_load(content)
            if not isinstance(value, dict) or not isinstance(value.get("projects"), dict):
                raise ValueError("invalid registry")
            if any(not isinstance(key, str) for key in value["projects"]):
                raise ValueError("invalid registry key")
            result.update(value["projects"])
    return result


def _exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _record_row(record: dict[str, Any], project_id: str, source: str) -> dict[str, Any]:
    if (type(record.get("version")) is not int or record["version"] != 1
            or record.get("project_id") != project_id or record.get("source_project") != source
            or record.get("registry_root") != f".mcp-candidate-clones/{project_id}"
            or record.get("phase") != "complete"
            or not isinstance(record.get("head"), str) or not _SHA.fullmatch(record["head"])
            or "preserved_ref" not in record):
        raise ValueError("unqualified journal")
    raw_branch = record.get("branch")
    if not isinstance(raw_branch, str):
        raise ValueError("invalid branch")
    branch = _validate_branch(raw_branch)
    if branch != raw_branch:
        raise ValueError("ambiguous branch")
    preserved = record["preserved_ref"]
    if preserved is not None and _validate_ref(preserved) != preserved:
        raise ValueError("ambiguous preserved ref")
    if (
        record.get("abandon_unmodified") is not None
        or record.get("equivalent_merge") is not None
        or record.get("tree_equivalent") is not None
    ):
        raise ValueError("special cleanup mode")
    return {
        "project_id": project_id,
        "expected_source_project": source,
        "expected_branch": branch,
        "expected_head_sha": record["head"],
        "preserved_ref": preserved,
    }


def inventory_verifier_retention(
    *, config_dir: Path, journal_root: Path, source_project: str,
    max_rows: int = 50, max_roots: int = _MAX_ROOTS,
    after_project_id: str | None = None,
) -> dict[str, Any]:
    """Return bounded retry review rows, not executable deletion plans.

    This scan is intentionally non-atomic and only covers modern exact keys
    in the configured verifier root. Missing/unsafe/special records and
    legacy keys require separate investigation. It does not recursively
    account bytes or attest tree ownership, absence of mounts or lock
    quiescence. The normal cleanup tool must repeat all authoritative checks.
    """
    if (not isinstance(source_project, str) or not _PROJECT_ID_RE.fullmatch(source_project)
            or (after_project_id is not None and (not isinstance(after_project_id, str)
                or not _PROJECT_ID_RE.fullmatch(after_project_id)))
            or type(max_rows) is not int or not 1 <= max_rows <= 100
            or type(max_roots) is not int or not 1 <= max_roots <= _MAX_ROOTS):
        raise ValueError("invalid verifier inventory request")
    counts: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    scanned = 0
    complete = False
    reason: str | None = None
    prefix = f"candidate-{_slug(source_project, limit=32)}-"
    try:
        candidates = _candidate_clones_root(_workspace_root(config_dir))
        # Never derive absence from a missing or aliased candidate store.
        with open_directory(candidates), open_directory(journal_root / "candidate-cleanup"):
            registered = _registered_ids(config_dir)
            base = Path(verifier_root_config())
            device = _trusted_base(base)
            with open_directory(base) as fd, os.scandir(fd) as entries:
                initial = os.fstat(fd)
                for entry in entries:
                    if scanned >= max_roots:
                        reason = "root_budget_exhausted"
                        break
                    scanned += 1
                    if not entry.name.startswith(prefix):
                        continue
                    match = _ROOT_KEY.fullmatch(entry.name)
                    if match is None or not _PROJECT_ID_RE.fullmatch(match.group(1)):
                        counts["legacy_or_unknown_key"] += 1
                        continue
                    project_id = match.group(1)
                    candidate = candidates / project_id
                    if project_id in registered or _exists(candidate):
                        counts["candidate_present_or_registered"] += 1
                        continue
                    root = base / entry.name
                    if Path(verifier_project_root(str(candidate))) != root:
                        counts["legacy_or_unknown_key"] += 1
                        continue
                    try:
                        _real_owned_dir(root, device)
                        _lock_identity((root / ".sync.lock").lstat(), device)
                        targets = _generated_trees(root, device)
                    except (OSError, ValueError):
                        counts["unsafe_or_unrecognized_root"] += 1
                        continue
                    if not targets:
                        counts["no_generated_trees_observed"] += 1
                        continue
                    path, tombstone_id = _cleanup_tombstone_path(journal_root, project_id)
                    try:
                        record = _read_cleanup_tombstone(path)
                        if record is None:
                            counts["journal_missing"] += 1
                            continue
                        row = _record_row(record, project_id, source_project)
                    except (CandidateCloneError, ValueError, OSError):
                        counts["journal_unqualified"] += 1
                        continue
                    if _exists(candidate):
                        counts["candidate_present_or_registered"] += 1
                        continue
                    counts["review_candidate"] += 1
                    if after_project_id is None or project_id > after_project_id:
                        rows.append({**row, "tombstone_id": tombstone_id,
                                     "generated_tree_count": len(targets)})
                else:
                    complete = True
                with open_directory(base) as current:
                    if (_identity(initial) != _identity(os.fstat(fd))
                            or _identity(initial) != _identity(os.fstat(current))):
                        complete = False
                        reason = "verifier_root_changed"
            if registered != _registered_ids(config_dir):
                complete = False
                reason = "registry_changed"
    except (OSError, ValueError, TypeError, RecursionError, CandidateCloneError, yaml.YAMLError):
        complete = False
        reason = "inventory_unavailable"
    if not complete:
        # Do not present an arbitrary prefix as a complete review queue.
        rows.clear()
    rows.sort(key=lambda row: row["project_id"])
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    return {
        "source_project": source_project,
        "scan_complete": complete,
        "incomplete_reason": reason,
        "observation_atomic": False,
        "deletion_authorized": False,
        "roots_scanned": scanned,
        "counts": dict(sorted(counts.items())),
        "review_candidates": rows,
        "review_candidates_truncated": truncated,
        "review_candidate_limit": max_rows,
        "next_after_project_id": rows[-1]["project_id"] if truncated else None,
    }
