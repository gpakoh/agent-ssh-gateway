"""Read-only Git metadata write-capability probing on the SSH execution plane.

The project root's ordinary filesystem writeability is not evidence that Git can
create index locks, loose objects, branch refs, or HEAD locks.  Registered
projects can be mounted with mixed ownership where some of those components are
writeable and others are not.  This module probes the same SSH-side filesystem
namespace used by project Git mutation tools without creating lock files, refs,
objects, or any other repository state.
"""

from __future__ import annotations

import re
import shlex
from typing import Any

_COMPONENTS = ("index", "objects", "refs", "head", "fetch_head", "tracking_refs")
_GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

# The wrapper used by GatewayClient.execute_project_script() creates and removes
# its own temporary script under /tmp.  The body below is repository-read-only:
# git rev-parse plus POSIX test/dirname/printf only.  In particular it never
# creates a test lock/ref/object to infer writeability.
_GIT_WRITE_CAPABILITY_SCRIPT = r"""
set -eu

nearest_writeable_dir() {
    candidate="$1"
    while [ ! -d "$candidate" ]; do
        parent=$(dirname "$candidate")
        if [ "$parent" = "$candidate" ]; then
            return 1
        fi
        candidate="$parent"
    done
    [ -w "$candidate" ] && [ -x "$candidate" ]
}

lock_parent_writeable() {
    target="$1"
    parent=$(dirname "$target")
    nearest_writeable_dir "$parent"
}

# A tracking ref uses a lock beside its loose ref; an existing reflog also
# needs append permission. Reject non-file targets and obstructed parents.
tracking_target_writeable() {
    target="$1"
    if [ -L "$target" ] || { [ -e "$target" ] && [ ! -f "$target" ]; }; then
        return 1
    fi
    directory=$(dirname "$target")
    while [ ! -d "$directory" ]; do
        if [ -e "$directory" ] || [ -L "$directory" ]; then
            return 1
        fi
        ancestor=$(dirname "$directory")
        if [ "$ancestor" = "$directory" ]; then
            return 1
        fi
        directory="$ancestor"
    done
    [ ! -L "$directory" ] && [ -w "$directory" ] && [ -x "$directory" ]
}

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    printf 'available=0\nreason=not_git_repo\n'
    exit 0
fi

index_path=$(git rev-parse --git-path index)
objects_path=$(git rev-parse --git-path objects)
head_path=$(git rev-parse --git-path HEAD)
fetch_head_path=$(git rev-parse --git-path FETCH_HEAD)
branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || printf 'HEAD')

if [ -n "$target_ref" ]; then
    refs_path=$(git rev-parse --git-path "$target_ref")
elif [ "$branch" != "HEAD" ]; then
    refs_path=$(git rev-parse --git-path "refs/heads/$branch")
else
    refs_path=$(git rev-parse --git-path refs/heads)
fi

index_ok=0
objects_ok=0
refs_ok=0
head_ok=0
fetch_head_ok=0
tracking_refs_ok=0

if lock_parent_writeable "$index_path"; then
    index_ok=1
fi

if [ -d "$objects_path" ] && [ -w "$objects_path" ] && [ -x "$objects_path" ]; then
    objects_ok=1
    # A loose object may hash into any already-existing fanout directory.  If
    # one of those directories is non-writeable, object creation is not a
    # reliable capability and the probe must fail closed.
    for fanout in "$objects_path"/[0-9a-f][0-9a-f]; do
        if [ ! -e "$fanout" ]; then
            continue
        fi
        if [ ! -d "$fanout" ] || [ ! -w "$fanout" ] || [ ! -x "$fanout" ]; then
            objects_ok=0
            break
        fi
    done
fi

if nearest_writeable_dir "$refs_path"; then
    refs_ok=1
fi

if lock_parent_writeable "$head_path"; then
    head_ok=1
fi

# Git fetch writes to an existing FETCH_HEAD even if its parent is writable.
# A read-only file or symlink must fail closed without creating any probe file.
if [ -L "$fetch_head_path" ]; then
    :
elif [ -e "$fetch_head_path" ]; then
    if [ -f "$fetch_head_path" ] && [ -w "$fetch_head_path" ]; then
        fetch_head_ok=1
    fi
elif lock_parent_writeable "$fetch_head_path"; then
    fetch_head_ok=1
fi

# Public probes inspect the current origin tracking ref; fetch preflights
# bind the exact requested remote/branch, including when HEAD is detached.
if [ -z "$tracking_ref" ] && [ "$branch" != "HEAD" ]; then
    tracking_ref="refs/remotes/origin/$branch"
fi
if [ -z "$tracking_ref" ]; then
    # No current tracking ref applies to a detached HEAD.
    tracking_refs_ok=1
else
    tracking_path=$(git rev-parse --git-path "$tracking_ref")
    reflog_path=$(git rev-parse --git-path "logs/$tracking_ref")
    if tracking_target_writeable "$tracking_path" &&
       tracking_target_writeable "$reflog_path" &&
       { [ ! -e "$reflog_path" ] || [ -w "$reflog_path" ]; }; then
        tracking_refs_ok=1
    fi
fi

if [ "$branch" = "HEAD" ]; then
    detached=1
else
    detached=0
fi

printf 'available=1\n'
printf 'index=%s\n' "$index_ok"
printf 'objects=%s\n' "$objects_ok"
printf 'refs=%s\n' "$refs_ok"
printf 'head=%s\n' "$head_ok"
printf 'fetch_head=%s\n' "$fetch_head_ok"
printf 'tracking_refs=%s\n' "$tracking_refs_ok"
printf 'detached=%s\n' "$detached"

# An index/refs lock can be writable while the current local branch cannot
# safely fast-forward to its cached origin/<branch>. This is ONLY a read-only
# relation to an existing local tracking ref; it says nothing about the live
# remote's current HEAD and never changes Git's mutation authorization.
tracking_status=missing_tracking
tracking_local_only=
tracking_remote_only=
if [ "$detached" = 1 ]; then
    tracking_status=detached
elif git show-ref --verify --quiet "refs/remotes/origin/$branch"; then
    tracking_status=unavailable
    if counts=$(git rev-list --left-right --count "refs/heads/$branch...refs/remotes/origin/$branch" 2>/dev/null); then
        if printf '%s\n' "$counts" | grep -Eq '^[0-9]+[[:space:]]+[0-9]+$'; then
            set -- $counts
            tracking_local_only="$1"
            tracking_remote_only="$2"
            if [ "$1" -eq 0 ] && [ "$2" -eq 0 ]; then
                tracking_status=up_to_date
            elif [ "$1" -eq 0 ]; then
                tracking_status=behind
            elif [ "$2" -eq 0 ]; then
                tracking_status=ahead
            else
                tracking_status=diverged
            fi
        fi
    fi
fi
printf 'tracking_status=%s\n' "$tracking_status"
printf 'tracking_branch=%s\n' "$branch"
printf 'tracking_local_only=%s\n' "$tracking_local_only"
printf 'tracking_remote_only=%s\n' "$tracking_remote_only"
""".strip()


def _build_probe_script(branch: str | None = None, *, tracking_ref: str | None = None) -> str:
    """Bind an optional exact branch ref without exposing a shell-injection surface."""
    target_ref = ""
    if branch is not None:
        if not branch or not _GIT_BRANCH_RE.fullmatch(branch) or ".." in branch.split("/"):
            raise ValueError(f"INVALID_INPUT: branch {branch!r} is not valid for Git capability probing")
        target_ref = f"refs/heads/{branch}"
    if tracking_ref is not None and (
        not tracking_ref.startswith("refs/remotes/")
        or not _GIT_BRANCH_RE.fullmatch(tracking_ref)
        or any(part in {"", ".", ".."} for part in tracking_ref.split("/"))
    ):
        raise ValueError("INVALID_INPUT: invalid tracking ref for Git capability probing")
    assignment = f"target_ref={shlex.quote(target_ref)}\ntracking_ref={shlex.quote(tracking_ref or '')}"
    return _GIT_WRITE_CAPABILITY_SCRIPT.replace("set -eu", f"set -eu\n{assignment}", 1)


def _parse_probe_stdout(stdout: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _cached_origin_alignment(parsed: dict[str, str]) -> dict[str, Any]:
    """Report cached ancestry, never remote authority or mutation permission."""
    status = parsed.get("tracking_status")
    branch = parsed.get("tracking_branch", "")
    unknown: dict[str, Any] = {
        "status": "unavailable",
        "tracking_ref": None,
        "local_only_commits": None,
        "tracking_only_commits": None,
        "fast_forward_possible": None,
        "authoritative_remote": False,
    }
    if (
        status not in {
            "up_to_date", "behind", "ahead", "diverged",
            "missing_tracking", "detached", "unavailable",
        }
        or (
            branch != "HEAD"
            and (
                not _GIT_BRANCH_RE.fullmatch(branch)
                or ".." in branch.split("/")
            )
        )
    ):
        return unknown

    tracking_ref = f"refs/remotes/origin/{branch}" if branch != "HEAD" else None
    if status not in {"up_to_date", "behind", "ahead", "diverged"}:
        return {**unknown, "status": status, "tracking_ref": tracking_ref}

    local_raw = parsed.get("tracking_local_only", "")
    remote_raw = parsed.get("tracking_remote_only", "")
    # Bound parsing and never interpret malformed counts as a safe FF proof.
    if (
        not re.fullmatch(r"[0-9]{1,12}", local_raw)
        or not re.fullmatch(r"[0-9]{1,12}", remote_raw)
        or tracking_ref is None
    ):
        return unknown
    local_count, remote_count = int(local_raw), int(remote_raw)
    expected_status = (
        "up_to_date" if local_count == 0 and remote_count == 0
        else "behind" if local_count == 0
        else "ahead" if remote_count == 0
        else "diverged"
    )
    if status != expected_status:
        return unknown
    return {
        "status": status,
        "tracking_ref": tracking_ref,
        "local_only_commits": local_count,
        "tracking_only_commits": remote_count,
        "fast_forward_possible": local_count == 0,
        "authoritative_remote": False,
    }


def probe_git_write_capabilities(
    client: Any,
    project: str,
    *,
    branch: str | None = None,
    tracking_ref: str | None = None,
) -> dict[str, Any]:
    """Probe Git metadata write capabilities without mutating the repository.

    The probe runs through ``execute_project_script`` so permission checks use
    the same SSH user and filesystem namespace as project-level Git mutations.
    When ``branch`` is supplied, the refs capability is evaluated for that exact
    ``refs/heads/<branch>`` parent path; otherwise an attached worktree probes
    its current branch ref. The tracking_refs component checks the current
    origin tracking ref/reflog or the exact tracking_ref supplied for fetch.
    Returned data is intentionally host-path-free.
    """
    script = _build_probe_script(branch, tracking_ref=tracking_ref)
    try:
        raw = client.execute_project_script(
            project,
            script,
            timeout_s=30,
        )
    except Exception as exc:
        return {
            "available": False,
            "reason": "probe_transport_failed",
            "retryable": True,
            "diagnostic": type(exc).__name__,
            "non_mutating": True,
            "execution_plane": "ssh_project",
        }

    if raw.get("exit_code", 1) != 0:
        return {
            "available": False,
            "reason": "probe_command_failed",
            "retryable": True,
            "exit_code": raw.get("exit_code"),
            "non_mutating": True,
            "execution_plane": "ssh_project",
        }

    parsed = _parse_probe_stdout(str(raw.get("stdout", "")))
    if parsed.get("available") != "1":
        return {
            "available": False,
            "reason": parsed.get("reason", "probe_unavailable"),
            "retryable": False,
            "non_mutating": True,
            "execution_plane": "ssh_project",
        }

    if any(parsed.get(name) not in {"0", "1"} for name in (*_COMPONENTS, "detached")):
        return {
            "available": False,
            "reason": "malformed_probe_output",
            "retryable": True,
            "non_mutating": True,
            "execution_plane": "ssh_project",
        }

    components = {
        name: {"writeable": parsed[name] == "1"}
        for name in _COMPONENTS
    }
    blocked = [name for name in _COMPONENTS if not components[name]["writeable"]]
    return {
        "available": True,
        "components": components,
        "blocked_components": blocked,
        "fully_writeable": not blocked,
        "detached": parsed["detached"] == "1",
        "cached_origin_alignment": _cached_origin_alignment(parsed),
        "non_mutating": True,
        "execution_plane": "ssh_project",
        "note": (
            "Capability probe is an immediate read-only preflight, not an atomic lease; "
            "mutation tools re-run it immediately before Git and still classify runtime permission failures. "
            "Tracking-ref permissions cover the current origin branch (if attached) or the exact fetch target. "
            "Cached origin alignment is not proof of the authoritative remote SHA or permission to update a branch."
        ),
    }


def probe_script_for_tests(branch: str | None = None) -> str:
    """Expose the bound script for regression assertions without duplicating it."""
    return _build_probe_script(branch)


# Kept separate from the metadata lock probe: checkout also needs permission to
# create/replace tracked worktree paths, not just to update refs and index.
_REFRESH_PATH_SCRIPT = r"""python3 - <<'PY'
import json
import os
import pathlib
import stat
import subprocess

old = "__CURRENT_HEAD__"
new = "__TARGET_HEAD__"
result = subprocess.run(
    ["git", "diff", "--name-only", "--no-renames", "--diff-filter=ACMRTD", "-z", old, new],
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    check=False,
    timeout=20,
)
if result.returncode:
    raise SystemExit("cannot inspect exact-head changed paths")

raw_names = result.stdout.split(bytes([0]))
if raw_names[-1:] != [b""]:
    raise SystemExit("malformed NUL-delimited git diff")
names = raw_names[:-1]
if len(names) > 10000:
    raise SystemExit("changed-path preflight bound exceeded")

root = pathlib.Path.cwd()
blocked = []
for raw in names:
    name = os.fsdecode(raw)
    rel = pathlib.PurePosixPath(name)
    if not name or rel.is_absolute() or ".." in rel.parts or rel.parts[0] == ".":
        raise SystemExit("unsafe path in git changed-path preflight")
    parent = root
    invalid_parent = False
    for component in rel.parts[:-1]:
        candidate = parent / component
        try:
            meta = candidate.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(meta.st_mode) or stat.S_ISLNK(meta.st_mode):
            invalid_parent = True
            break
        parent = candidate
    if invalid_parent:
        blocked.append({"path": name, "reason": "unsafe_parent"})
    elif not os.access(parent, os.W_OK | os.X_OK):
        blocked.append({"path": name, "reason": "parent_not_writeable"})

print(json.dumps({
    "available": True,
    "checked_count": len(names),
    "blocked_count": len(blocked),
    "blocked_paths": blocked[:40],
}, ensure_ascii=True, separators=(",", ":")))
PY"""


def probe_git_refresh_worktree_paths(
    client: Any, project: str, *, current_head: str, target_head: str
) -> dict[str, Any]:
    """Read-only exact-diff destination permission preflight on the SSH plane.

    This is a non-atomic check: a concurrent permission change may still make
    Git fail, so callers must retain error classification and unknown-mutation
    recovery. No parent directory, file, lock, or temporary repository is
    created by this probe.
    """
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in (current_head, target_head)):
        raise ValueError("INVALID_INPUT: exact Git commit SHA required for worktree preflight")
    script = _REFRESH_PATH_SCRIPT.replace("__CURRENT_HEAD__", current_head).replace(
        "__TARGET_HEAD__", target_head
    )
    try:
        raw = client.execute_project_script(project, script, timeout_s=30)
    except Exception:
        return {"available": False, "reason": "probe_transport_failed", "non_mutating": True}
    if raw.get("exit_code") != 0:
        return {"available": False, "reason": "probe_command_failed", "non_mutating": True}
    try:
        import json

        parsed = json.loads(str(raw.get("stdout", "")))
        if (
            not isinstance(parsed, dict)
            or parsed.get("available") is not True
            or type(parsed.get("checked_count")) is not int
            or type(parsed.get("blocked_count")) is not int
            or not isinstance(parsed.get("blocked_paths"), list)
            or parsed["checked_count"] < 0
            or parsed["blocked_count"] < 0
            or parsed["blocked_count"] > parsed["checked_count"]
            or len(parsed["blocked_paths"]) != min(parsed["blocked_count"], 40)
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("path"), str)
                or item.get("reason") not in {"unsafe_parent", "parent_not_writeable"}
                for item in parsed["blocked_paths"]
            )
        ):
            raise ValueError("invalid worktree permission evidence")
    except (ValueError, TypeError):
        return {"available": False, "reason": "malformed_probe_output", "non_mutating": True}
    return {
        "available": True,
        "blocked_paths": parsed["blocked_paths"],
        "blocked_count": parsed["blocked_count"],
        "checked_count": parsed["checked_count"],
        "non_mutating": True,
        "execution_plane": "ssh_project",
    }