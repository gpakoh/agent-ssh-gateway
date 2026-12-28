"""Build metadata — single source of truth for build SHA, time, and process start.

BUILD_SHA and BUILD_TIME are resolved once at import time from env vars.
STARTED_AT is set explicitly in the app lifespan (not at import time).
"""

import os
import subprocess
import time as _time
from datetime import UTC, datetime
from pathlib import Path

BUILD_SHA: str = ""
BUILD_TIME: str = ""
_started_at: float | None = None


def _resolve_build_sha_from_gitlink(git_dir: Path) -> str | None:
    """Resolve HEAD commit from a .git/HEAD file (works without `git` binary)."""
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return None
    try:
        ref = head_file.read_text("utf-8").strip()
        if ref.startswith("ref: "):
            ref_path = ref[5:]
            ref_file = git_dir / ref_path
            if ref_file.is_file():
                return ref_file.read_text("utf-8").strip()
        elif len(ref) == 40:
            return ref
    except OSError:
        pass
    return None


def _resolve_build_sha() -> str:
    env_sha = os.environ.get("BUILD_SHA", "").strip()
    if env_sha:
        return env_sha
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    sha = _resolve_build_sha_from_gitlink(Path(".git"))
    if sha:
        return sha
    sha = _resolve_build_sha_from_gitlink(Path(__file__).resolve().parent.parent / ".git")
    if sha:
        return sha
    return "unknown"


def _resolve_build_time() -> str:
    return os.environ.get("BUILD_TIME", "").strip()


BUILD_SHA = _resolve_build_sha()
BUILD_TIME = _resolve_build_time()


def set_started_at() -> None:
    """Call once during app lifespan to record process start time."""
    global _started_at
    _started_at = _time.time()


def get_started_at() -> float | None:
    """Return process start time as float, or None if not yet set."""
    return _started_at


def current_build_sha() -> str | None:
    """Return the canonical build SHA, or None when it is truly unknown.

    This is the single source of truth for callers that must distinguish a
    baked release SHA from a development checkout. ``_resolve_build_sha``
    returns the literal ``"unknown"`` when neither the environment nor git
    can provide a SHA; callers that need a fixed release identifier (e.g.
    schema ETag leases) must treat that sentinel as absent, not as a
    build id. Resolved once at import time, so the value is stable for the
    process lifetime.
    """
    return None if BUILD_SHA in ("", "unknown") else BUILD_SHA


def get_build_metadata() -> dict[str, str]:
    """Return build metadata as an ISO-8601 dict suitable for JSON serialization."""
    started_iso = ""
    if _started_at is not None:
        started_iso = datetime.fromtimestamp(_started_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "build_sha": BUILD_SHA,
        "build_time": BUILD_TIME,
        "started_at": started_iso,
    }
