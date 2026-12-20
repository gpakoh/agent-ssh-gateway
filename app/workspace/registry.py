"""Multi-project workspace registry.

Loads projects.yaml, builds WorkspacePolicy, provides read-only tools:
  - workspace_list_projects()
  - project_info(project_id)
  - project_tree(project_id, path, depth)

All filesystem access is validated through WorkspacePolicy.
Secrets, caches, and vendor dirs are filtered from tree output.
No write or execute capability in this module.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

import yaml

from app.workspace.models import ProjectInfo
from app.workspace.policy import WorkspacePolicy, WorkspacePolicyError

logger = logging.getLogger(__name__)

# ── Default project registry path ─────────────────────────────────
_registry_root: Path | None = None
_ROOT_SELECTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def set_registry_root(path: str | Path) -> None:
    global _registry_root
    _registry_root = Path(path).resolve()


def resolve_registry_root() -> Path:
    """Deterministic workspace registry root, shared by REST and MCP.

    The REST API previously fell back to ``Path.cwd()`` while the MCP
    server resolved ``<repo>/projects.yaml`` explicitly — two processes
    launched from different directories silently loaded different (or
    empty) project registries, so ``apply_patch`` answered
    PROJECT_NOT_FOUND for a project the MCP workspace tools could see.

    Resolution order:
      1. ``WORKSPACE_REGISTRY_ROOT`` env var — explicit override.
      2. Repo-root ``projects.yaml`` (this module lives at
         ``<repo>/app/workspace/registry.py``) — the same file the MCP
         server uses, so both surfaces always agree.

    Raises:
      WorkspacePolicyError: if neither the env var nor the repo-root
        ``projects.yaml`` can determine a registry root.  A silent
        ``Path.cwd()`` fallback was removed because it silently selected
        an unrelated directory when the expected repo-root file was
        absent.
    """
    env_root = os.environ.get("WORKSPACE_REGISTRY_ROOT", "")
    if env_root:
        return Path(env_root).resolve()
    repo_root = Path(__file__).resolve().parent.parent.parent
    if (repo_root / "projects.yaml").exists():
        return repo_root
    raise WorkspacePolicyError(
        "Cannot determine workspace registry root: "
        "WORKSPACE_REGISTRY_ROOT is not set and "
        f"{repo_root / 'projects.yaml'} does not exist. "
        "Set WORKSPACE_REGISTRY_ROOT to the directory containing projects.yaml."
    )


def get_registry_root() -> Path:
    if _registry_root is not None:
        return _registry_root
    return resolve_registry_root()


def resolve_runtime_registry_path(registry_path: str | Path) -> Path | None:
    """Return the optional runtime project-registry overlay path.

    Supervisor-created temporary/candidate registrations must not dirty the
    source-controlled ``projects.yaml`` by default.  When the supervisor journal
    root is configured, keep those mutable registrations beside that durable
    control-plane state and load them as an overlay on top of the checked-in
    registry.  Operators that intentionally want source-controlled registry
    edits can still use the explicit persist-to-source path.
    """
    del registry_path  # reserved for future per-registry overlays
    explicit = os.environ.get("MCP_RUNTIME_PROJECTS_PATH", "").strip()
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            raise WorkspacePolicyError("MCP_RUNTIME_PROJECTS_PATH must be absolute")
        return path.resolve()

    supervisor_root = os.environ.get("MCP_SUPERVISOR_JOURNAL_ROOT", "").strip()
    if supervisor_root:
        path = Path(supervisor_root)
        if not path.is_absolute():
            raise WorkspacePolicyError("MCP_SUPERVISOR_JOURNAL_ROOT must be absolute")
        return path.resolve() / "runtime-projects.yaml"
    return None


# ── Default hidden / vendor / cache patterns ──────────────────────

VENDOR_CACHE_PATTERNS: tuple[str, ...] = (
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".benchmarks",
    "node_modules",
    ".hg",
    ".svn",
    ".DS_Store",
    "*.pyc",
    ".terraform",
    ".serverless",
    ".next",
    ".nuxt",
)

# ── Registry loader ───────────────────────────────────────────────


def _configured_registry_roots(data: dict[str, Any], path: Path) -> dict[str, Path]:
    raw_primary = data.get("registry_root", ".")
    if not isinstance(raw_primary, str) or not raw_primary.strip():
        raise WorkspacePolicyError("registry_root must be a non-empty path string")

    primary = Path(raw_primary.strip())
    if not primary.is_absolute():
        primary = (path.parent / primary).resolve()
    else:
        primary = primary.resolve()

    roots: dict[str, Path] = {"default": primary}
    raw_extra = data.get("registry_roots", {})
    if raw_extra is None:
        raw_extra = {}
    if not isinstance(raw_extra, dict):
        raise WorkspacePolicyError("registry_roots must be a mapping")

    for selector, raw_root in raw_extra.items():
        if (
            not isinstance(selector, str)
            or selector == "default"
            or not _ROOT_SELECTOR_RE.fullmatch(selector)
        ):
            raise WorkspacePolicyError("registry_roots contains an invalid selector")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise WorkspacePolicyError(
                "registry_roots values must be non-empty path strings"
            )
        candidate = Path(raw_root.strip())
        if not candidate.is_absolute():
            raise WorkspacePolicyError("registry_roots values must be absolute paths")
        roots[selector] = candidate.resolve()

    # The production registry is an operator-owned bind mount, which may lag
    # behind the reviewed source projects.yaml. Only the OAuth/admin plane
    # receives this non-secret env setting. Reconcile its one explicitly named
    # Astra root without rewriting the operator's registry or affecting other
    # named roots; an absent, escaped or conflicting source must fail closed.
    astro_sites_raw = os.environ.get("MCP_OAUTH_ASTRO_SITES_ROOT")
    if astro_sites_raw is not None:
        astro_sites = Path(astro_sites_raw)
        if not astro_sites_raw or not astro_sites.is_absolute():
            raise WorkspacePolicyError("astro-sites root must be absolute")
        if astro_sites.is_symlink() or not astro_sites.is_dir():
            raise WorkspacePolicyError("astro-sites root must be a provisioned directory")
        resolved_astro_sites = astro_sites.resolve()
        try:
            resolved_astro_sites.relative_to(primary)
        except ValueError as exc:
            raise WorkspacePolicyError("astro-sites root escapes the primary registry root") from exc
        configured_astro_sites = roots.get("astro-sites")
        if configured_astro_sites is not None and configured_astro_sites != resolved_astro_sites:
            raise WorkspacePolicyError("astro-sites root mismatch with operator registry")
        roots["astro-sites"] = resolved_astro_sites

    return roots


def _load_yaml_mapping(path: Path, *, label: str) -> dict[str, Any]:
    """Parse a YAML mapping, normalizing parse errors to WorkspacePolicyError.

    A corrupt or partially written registry file must fail closed with a
    stable, diagnosable error instead of leaking a raw ``yaml.YAMLError``
    (or silently dropping registrations). Empty files parse to ``None``
    and are rejected here; callers that tolerate an empty overlay handle
    that case before calling this helper.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise WorkspacePolicyError(f"{label} cannot be read: {path}") from exc
    except yaml.YAMLError as exc:
        raise WorkspacePolicyError(f"{label} is not valid YAML: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspacePolicyError(f"{label} must be a YAML mapping")
    return data


def load_registry_roots(path: str | Path) -> dict[str, Path]:
    """Return the server-configured project-root allowlist."""
    path = Path(path)
    if not path.exists():
        raise WorkspacePolicyError(f"Registry file not found: {path}")
    if not path.is_file():
        raise WorkspacePolicyError(f"Registry path is not a file: {path}")
    data = _load_yaml_mapping(path, label="Registry file")
    return _configured_registry_roots(data, path)


def _resolve(registry_root: Path, relative_root: str) -> Path:
    """Resolve project root relative to registry_root, with traversal check."""
    resolved = (registry_root / relative_root).resolve()
    try:
        resolved.relative_to(registry_root.resolve())
    except ValueError as exc:
        raise WorkspacePolicyError(
            f"Project root {relative_root} resolves outside registry root {registry_root}"
        ) from exc
    return resolved


def _add_project_entries(
    projects: dict[str, ProjectInfo],
    projects_raw: dict[str, Any],
    registry_roots: dict[str, Path],
    *,
    source: str,
    unavailable: dict[str, dict[str, str]] | None = None,
    coordination_only: dict[str, dict[str, Any]] | None = None,
    conflicts: dict[str, dict[str, str]] | None = None,
) -> None:
    """Merge one registry source into ``projects``.

    Priority rule (single source of truth for both readers and the
    control-plane): the runtime overlay wins over the source registry for
    the same project id.  An overlay entry replaces the source entry
    entirely -- including when the overlay entry is invalid or its root is
    missing, in which case the project becomes unavailable instead of
    silently falling back to the source entry.  Every shadowed id is
    recorded in ``conflicts`` and logged so the divergence is diagnosable
    instead of invisible.

    Exception: a source ``coordination-only`` reservation is never
    shadowed by an overlay checkout.  Coordination-only mappings are
    valid only from the source registry (they authorize Gitea-only
    coordination without a filesystem root); an overlay entry for the
    same id is rejected and the reservation stays unavailable, so a
    runtime write cannot turn a Gitea-only project into a local
    workspace.
    """
    for pid, cfg in projects_raw.items():
        previous: ProjectInfo | None = None
        if source == "runtime_overlay" and (
            pid in projects
            or (coordination_only is not None and pid in coordination_only)
            or (
                unavailable is not None
                and unavailable.get(pid, {}).get("reason") == "invalid_coordination_mapping"
            )
        ):
            if (
                (coordination_only is not None and pid in coordination_only)
                or (
                    unavailable is not None
                    and unavailable.get(pid, {}).get("reason") == "invalid_coordination_mapping"
                )
            ):
                logger.warning(
                    "Rejecting runtime_overlay entry for %s: source coordination-only "
                    "reservation is not shadowable", pid,
                )
                if unavailable is not None:
                    unavailable[pid] = {
                        "project_id": str(pid),
                        "type": "coordination-only",
                        "source": "runtime_overlay",
                        "reason": "invalid_coordination_mapping",
                    }
                continue
            previous = projects.pop(pid, None)
            if unavailable is not None:
                unavailable.pop(pid, None)
            if conflicts is not None:
                conflicts[pid] = {
                    "project_id": str(pid),
                    "source": "source_registry",
                    "overlay": "runtime_overlay",
                    "resolution": "runtime_overlay_wins",
                }
            logger.warning(
                "Project %s from runtime_overlay shadows source_registry entry; "
                "overlay wins", pid,
            )
        elif pid in projects or (coordination_only is not None and pid in coordination_only):
            logger.warning("Skipping project %s from %s: duplicate project id", pid, source)
            continue
        if not isinstance(cfg, dict):
            logger.warning("Skipping project %s from %s: config must be a mapping", pid, source)
            if source == "runtime_overlay" and unavailable is not None:
                unavailable[pid] = {
                    "project_id": str(pid),
                    "type": "unknown",
                    "source": source,
                    "reason": "invalid_mapping",
                }
            continue
        if cfg.get("type") == "coordination-only":
            repo = cfg.get("gitea_repo")
            valid = (
                source == "source_registry"
                and isinstance(pid, str)
                and isinstance(repo, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo)
                and repo.split("/", 1)[1] == pid
                and repo.split("/", 1)[0] == os.environ.get("MCP_COORD_GITEA_OWNER", "gpakoh").strip()
                and not cfg.get("root")
                and not cfg.get("parent")
            )
            if valid and coordination_only is not None:
                coordination_only[pid] = {
                    "project_id": pid,
                    "type": "coordination-only",
                    "gitea_repo": repo,
                    "description": str(cfg.get("description", "")),
                    "tags": list(cfg.get("tags", [])),
                }
                if unavailable is not None:
                    unavailable.pop(pid, None)
            else:
                logger.warning("Skipping project %s from %s: invalid Gitea-only mapping", pid, source)
                if unavailable is not None:
                    unavailable[pid] = {
                        "project_id": str(pid),
                        "type": "coordination-only",
                        "source": source,
                        "reason": "invalid_coordination_mapping",
                    }
            continue
        relative_root = cfg.get("root", "")
        if not isinstance(relative_root, str) or not relative_root.strip():
            logger.warning("Skipping project %s from %s: missing or invalid 'root'", pid, source)
            if source == "runtime_overlay" and unavailable is not None:
                unavailable[pid] = {
                    "project_id": str(pid),
                    "type": str(cfg.get("type", "unknown")),
                    "source": source,
                    "reason": "root_missing_config" if not relative_root else "invalid_root_config",
                }
            continue
        root_selector = cfg.get("root_selector", "default")
        if not isinstance(root_selector, str) or root_selector not in registry_roots:
            logger.warning(
                "Skipping project %s from %s: unknown root_selector",
                pid,
                source,
            )
            if source == "runtime_overlay" and unavailable is not None:
                unavailable[pid] = {
                    "project_id": str(pid),
                    "root": str(relative_root),
                    "type": str(cfg.get("type", "unknown")),
                    "source": source,
                    "reason": "invalid_root_selector",
                }
            continue
        try:
            root = _resolve(registry_roots[root_selector], relative_root)
        except WorkspacePolicyError:
            if source == "runtime_overlay" and unavailable is not None:
                unavailable[pid] = {
                    "project_id": str(pid),
                    "root": str(relative_root),
                    "type": str(cfg.get("type", "unknown")),
                    "source": source,
                    "reason": "invalid_root",
                }
            if source == "runtime_overlay":
                logger.warning("Skipping project %s from %s: invalid project root", pid, source)
                continue
            raise
        if not root.is_dir():
            reason = "root_missing" if not root.exists() else "root_not_directory"
            logger.warning("Skipping project %s from %s: %s", pid, source, reason)
            if unavailable is not None:
                unavailable[pid] = {
                    "project_id": pid,
                    "root": str(relative_root),
                    "type": str(cfg.get("type", "unknown")),
                    "source": source,
                    "reason": reason,
                }
            continue

        # gitea_repo is a source-registry-only identity: an overlay entry
        # may shadow metadata, but it must never rebind a project to a
        # different Gitea repository.  When the overlay shadows a source
        # entry, carry the source entry's gitea_repo forward.
        gitea_repo = cfg.get("gitea_repo") if source == "source_registry" else None
        if gitea_repo is None and source == "runtime_overlay":
            gitea_repo = previous.gitea_repo if previous is not None else None
        projects[pid] = ProjectInfo(
            project_id=pid,
            root=root,
            type=str(cfg.get("type", "unknown")),
            description=str(cfg.get("description", "")),
            tags=list(cfg.get("tags", [])),
            parent=cfg.get("parent"),
            gitea_repo=gitea_repo,
        )
        if unavailable is not None:
            unavailable.pop(pid, None)


def load_registry(
    path: str | Path,
    *,
    unavailable: dict[str, dict[str, str]] | None = None,
    coordination_only: dict[str, dict[str, Any]] | None = None,
    conflicts: dict[str, dict[str, str]] | None = None,
) -> tuple[dict[str, ProjectInfo], Path]:
    """Load project registry from a YAML file plus optional runtime overlay.

    The runtime overlay has priority over the source registry for the same
    project id (see ``_add_project_entries``); shadowed ids are recorded in
    ``conflicts`` when provided.  Returns (projects dict, registry_root).
    Raises WorkspacePolicyError on invalid config.
    """
    path = Path(path)
    if not path.exists():
        raise WorkspacePolicyError(f"Registry file not found: {path}")
    if not path.is_file():
        raise WorkspacePolicyError(f"Registry path is not a file: {path}")

    data = _load_yaml_mapping(path, label="Registry file")

    registry_roots = _configured_registry_roots(data, path)
    registry_root = registry_roots["default"]

    projects_raw = data.get("projects")
    if not isinstance(projects_raw, dict):
        raise WorkspacePolicyError("Registry file must contain a 'projects' mapping")

    projects: dict[str, ProjectInfo] = {}
    _add_project_entries(
        projects, projects_raw, registry_roots,
        source="source_registry", unavailable=unavailable,
        coordination_only=coordination_only, conflicts=conflicts,
    )

    runtime_path = resolve_runtime_registry_path(path)
    if runtime_path is not None and runtime_path.exists():
        if not runtime_path.is_file():
            raise WorkspacePolicyError("Runtime registry overlay path is not a file")
        try:
            overlay_loaded = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            raise WorkspacePolicyError(
                f"Runtime registry overlay cannot be read: {runtime_path}"
            ) from exc
        except yaml.YAMLError as exc:
            raise WorkspacePolicyError(
                f"Runtime registry overlay is not valid YAML: {runtime_path}: {exc}"
            ) from exc
        # An empty overlay file is a valid no-op (seeded by the control
        # plane); a non-empty overlay must be a YAML mapping.
        overlay_data: dict[str, Any] = {} if overlay_loaded is None else overlay_loaded
        if not isinstance(overlay_data, dict):
            raise WorkspacePolicyError("Runtime registry overlay must be a YAML mapping")
        overlay_projects = overlay_data.get("projects", {})
        if overlay_projects is None:
            overlay_projects = {}
        if not isinstance(overlay_projects, dict):
            raise WorkspacePolicyError("Runtime registry overlay must contain a 'projects' mapping")
        _add_project_entries(
            projects, overlay_projects, registry_roots,
            source="runtime_overlay", unavailable=unavailable,
            coordination_only=coordination_only, conflicts=conflicts,
        )

    return projects, registry_root


# ── WorkspaceRegistry ─────────────────────────────────────────────


class WorkspaceRegistry:
    """Read-only project registry with path validation and file tree browsing.

    Usage:
        registry = WorkspaceRegistry.load("projects.yaml")
        projects = registry.list_projects()
        info = registry.project_info("web-ssh-gateway")
        tree = registry.project_tree("web-ssh-gateway", depth=2)
    """

    def __init__(
        self,
        projects: dict[str, ProjectInfo],
        allowed_roots: list[Path],
        granted_scopes: set[str] | None = None,
        unavailable_projects: dict[str, dict[str, str]] | None = None,
        coordination_projects: dict[str, dict[str, Any]] | None = None,
        registry_conflicts: dict[str, dict[str, str]] | None = None,
    ):
        self._projects = projects
        self._coordination_projects = dict(coordination_projects or {})
        self._allowed_roots = allowed_roots
        self._unavailable_projects = dict(unavailable_projects or {})
        self._registry_conflicts = dict(registry_conflicts or {})

        project_roots_raw: dict[str, Path] = {
            pid: info.root for pid, info in projects.items()
        }
        self._policy = WorkspacePolicy(
            project_roots=project_roots_raw,
            allowed_roots=allowed_roots,
            granted_scopes=granted_scopes or {"project:read", "workspace:read"},
        )

    @classmethod
    def load(
        cls,
        registry_path: str | Path,
        allowed_roots: list[Path] | None = None,
        granted_scopes: set[str] | None = None,
    ) -> WorkspaceRegistry:
        """Load registry from a YAML file.

        If allowed_roots is None, the registry_root from the YAML file is used.
        """
        unavailable: dict[str, dict[str, str]] = {}
        coordination: dict[str, dict[str, Any]] = {}
        conflicts: dict[str, dict[str, str]] = {}
        projects, _yaml_registry_root = load_registry(
            registry_path, unavailable=unavailable, coordination_only=coordination,
            conflicts=conflicts,
        )
        if allowed_roots is None:
            allowed_roots = list(load_registry_roots(registry_path).values())
        return cls(
            projects, allowed_roots, granted_scopes,
            unavailable_projects=unavailable, coordination_projects=coordination,
            registry_conflicts=conflicts,
        )

    def _display_project_root(self, root: Path) -> str:
        """Return a registry-relative project root without exposing host paths."""
        resolved = root.resolve()
        for allowed_root in self._allowed_roots:
            try:
                relative = resolved.relative_to(allowed_root.resolve())
            except ValueError:
                continue
            rendered = relative.as_posix()
            return "." if rendered == "." else rendered
        return root.name

    def list_projects(self) -> list[dict[str, Any]]:
        """Return summary of all registered projects with visible root metadata."""
        result: list[dict[str, Any]] = []
        for pid, info in sorted(self._projects.items()):
            row = {
                "project_id": pid,
                "root": self._display_project_root(info.root),
                "type": info.type,
                "description": info.description,
                "tags": info.tags,
            }
            if info.parent:
                row["parent"] = info.parent
            result.append(row)
        result.extend(dict(info) for _, info in sorted(self._coordination_projects.items()))
        return sorted(result, key=lambda row: row["project_id"])

    def list_unavailable_projects(self) -> list[dict[str, str]]:
        """Expose configured but inaccessible roots as read-only diagnostics.

        These entries are NOT active workspaces and may not authorize writes.
        Paths are registry-relative, never resolved host-absolute paths.
        """
        return [dict(self._unavailable_projects[pid]) for pid in sorted(self._unavailable_projects)]

    def list_registry_conflicts(self) -> list[dict[str, str]]:
        """Expose project ids present in both source and runtime overlay.

        The runtime overlay wins (see ``_add_project_entries``); this is
        diagnostics only and never authorizes workspace access.
        """
        return [dict(self._registry_conflicts[pid]) for pid in sorted(self._registry_conflicts)]

    def project_info(self, project_id: str, *, display_root: bool = False) -> dict[str, Any]:
        """Return detailed metadata for a single project.

        By default ``root`` is the resolved host-absolute filesystem path,
        which internal callers (workspace tools, MCP adapters, Gateway
        client) rely on.  Public surfaces (REST, MCP ``info``) pass
        ``display_root=True`` to get the registry-relative root instead,
        so host paths never leak through the API.
        """
        info = self._projects.get(project_id)
        if info is None:
            coordination = self._coordination_projects.get(project_id)
            if coordination is not None:
                return dict(coordination)
            raise WorkspacePolicyError(f"Unknown project: {project_id}")
        result: dict[str, Any] = {
            "project_id": info.project_id,
            "root": (
                self._display_project_root(info.root)
                if display_root
                else str(info.root)
            ),
            "type": info.type,
            "description": info.description,
            "tags": info.tags,
        }
        if info.parent:
            result["parent"] = info.parent
        if info.gitea_repo is not None:
            result["gitea_repo"] = info.gitea_repo
        return result

    def project_tree(
        self,
        project_id: str,
        relative_path: str = "",
        depth: int = 3,
        max_nodes: int = 500,
    ) -> dict[str, Any]:
        """Return a file tree for a project (or subdirectory within it).

        Args:
            project_id: registered project identifier.
            relative_path: path within the project (empty = project root).
            depth: how many levels of nesting to show (0 = no children).
            max_nodes: maximum number of entries at each directory level.

        Returns:
            A dict with name, path, type, size, children, and truncated flag.

        Raises:
            WorkspacePolicyError: unknown project, traversal, symlink escape.
            HiddenPathError: path matches secret patterns.
        """
        full_path = self._policy.validate_read(project_id, relative_path or ".")

        if not full_path.exists():
            raise WorkspacePolicyError(f"Path does not exist: {full_path}")
        if not full_path.is_dir():
            raise WorkspacePolicyError(f"Path is not a directory: {full_path}")

        project_root = self._policy._resolve_project_root(project_id)
        return self._build_tree(full_path, project_root, depth, max_nodes)

    def _build_tree(
        self,
        dir_path: Path,
        project_root: Path,
        depth: int,
        max_nodes: int,
    ) -> dict[str, Any]:
        """Recursively build a file tree node, filtering secrets and vendors."""
        name = dir_path.name if dir_path != project_root else project_root.name
        node: dict[str, Any] = {
            "name": name,
            "path": str(dir_path.relative_to(project_root)) if dir_path != project_root else "",
            "type": "directory",
            "size": 0,
            "truncated": False,
        }

        if depth <= 0:
            return node

        try:
            entries = sorted(
                dir_path.iterdir(),
                key=lambda e: (0 if e.is_dir() else 1, e.name.lower()),
            )
        except PermissionError:
            logger.warning("Permission denied reading: %s", dir_path)
            node["children"] = []
            return node
        except OSError as exc:
            logger.warning("Error reading directory %s: %s", dir_path, exc)
            node["children"] = []
            return node

        children: list[dict[str, Any]] = []
        count = 0
        for entry in entries:
            if count >= max_nodes:
                node["truncated"] = True
                break

            entry_name = entry.name
            rel = str(entry.relative_to(project_root))

            if self._policy._is_hidden_or_secret(rel):
                continue

            if _is_vendor_or_cache(entry_name):
                continue

            if entry.is_dir() and not entry.is_symlink():
                subtree = self._build_tree(entry, project_root, depth - 1, max_nodes)
                children.append(subtree)
                count += 1
            elif entry.is_file() or entry.is_symlink():
                try:
                    stat = entry.stat()
                    sz = stat.st_size
                except OSError:
                    sz = 0
                child_type = "symlink" if entry.is_symlink() else "file"
                children.append({
                    "name": entry_name,
                    "path": rel,
                    "type": child_type,
                    "size": sz,
                })
                count += 1

        node["children"] = children
        return node

    def __contains__(self, project_id: str) -> bool:
        return project_id in self._projects

    def __len__(self) -> int:
        return len(self._projects)


# ── Module-level singleton (lazy) ─────────────────────────────────

_registry: WorkspaceRegistry | None = None
_registry_path: Path | None = None
_registry_fingerprint: tuple | None = None
_registry_lock = threading.RLock()


def _registry_fingerprint_for(path: Path) -> tuple:
    """Fingerprint of the source registry and its runtime overlay.

    Each entry is ``(path, exists, st_dev, st_ino, st_mtime_ns, st_size)``
    or ``None`` when the overlay is not configured.  A missing overlay
    fingerprints as ``exists=False``, so its later appearance (or
    disappearance) is detected without a restart.  ``st_ino`` catches
    atomic replacements that preserve mtime/size; ``st_mtime_ns`` catches
    in-place edits (the control-plane writes through a pinned fd).
    """
    def _stat(entry: Path | None) -> tuple | None:
        if entry is None:
            return None
        try:
            st = entry.stat()
        except OSError:
            return (str(entry), False, None, None, None, None)
        return (str(entry), True, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    return (_stat(path), _stat(resolve_runtime_registry_path(path)))


def get_registry(registry_path: str | Path | None = None) -> WorkspaceRegistry:
    """Get or create the module-level WorkspaceRegistry singleton.

    The first call determines registry_path.  Subsequent calls return the
    cached instance unless the source registry or the runtime overlay
    changed on disk (mtime/size/inode fingerprint), in which case the
    registry is reloaded under a lock and the new snapshot is published
    atomically -- callers never observe a partially loaded state.  A
    failed reload raises and leaves the previous snapshot in place. A
    before/after fingerprint check prevents publishing a mixed snapshot.
    """
    global _registry, _registry_path, _registry_fingerprint
    with _registry_lock:
        if _registry is not None and _registry_path is not None:
            requested = (
                Path(registry_path).resolve()
                if registry_path is not None
                else _registry_path
            )
            if requested == _registry_path:
                try:
                    current = _registry_fingerprint_for(_registry_path)
                except Exception:
                    current = None
                if current is not None and current == _registry_fingerprint:
                    return _registry
        path = Path(registry_path).resolve() if registry_path else get_registry_root() / "projects.yaml"
        # Source and overlay are read separately. Never cache their contents
        # under a fingerprint observed only after the load.
        for attempt in range(3):
            before = _registry_fingerprint_for(path)
            loaded = WorkspaceRegistry.load(path)
            after = _registry_fingerprint_for(path)
            if before != after:
                logger.warning(
                    "Workspace registry changed during load; retrying (%s/3)",
                    attempt + 1,
                )
                continue
            _registry = loaded
            _registry_path = path
            _registry_fingerprint = after
            return loaded
        raise WorkspacePolicyError(
            "Workspace registry changed during all 3 load attempts; "
            "previous cached snapshot was preserved"
        )


def set_registry(registry: WorkspaceRegistry, registry_path: str | Path) -> None:
    """Inject a pre-loaded registry (tests / explicit bootstrap).

    Records the current on-disk fingerprint so subsequent ``get_registry()``
    calls return this instance until the source or overlay actually changes.
    """
    global _registry, _registry_path, _registry_fingerprint
    with _registry_lock:
        _registry = registry
        _registry_path = Path(registry_path).resolve()
        _registry_fingerprint = _registry_fingerprint_for(_registry_path)


def reset_registry() -> None:
    """Reset the singleton (for testing)."""
    global _registry, _registry_path, _registry_fingerprint
    with _registry_lock:
        _registry = None
        _registry_path = None
        _registry_fingerprint = None


# ── Helpers ──────────────────────────────────────────────────────


def _is_vendor_or_cache(name: str) -> bool:
    """Check if a directory/file name matches vendor/cache patterns."""
    for pattern in VENDOR_CACHE_PATTERNS:
        if fnmatch.fnmatch(name, pattern):
            return True
    return False
