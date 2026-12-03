"""Control-plane git operations for MCP write mode.

Credentials stay in the MCP control plane. SSH executors may create local
objects/branches/commits, but push happens here against the bind-mounted
project root using an ephemeral HTTPS credential boundary.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from tool_results import build_command_result, tool_error, tool_success

_GIT_TIMEOUT = 60
_GIT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")
_REDACTED = "***"
_PROTECTED_BRANCHES = {"main", "master"}
_STAGING_ROOT = Path("/app/data/control-plane-git")


def _validate_name(value: str, field: str) -> str:
    if not value or not _GIT_NAME_RE.match(value):
        raise ValueError(f"INVALID_INPUT: {field} {value!r} is not a valid git remote/branch name")
    return value


def _resolve_project_root(project: str) -> Path:
    from app.workspace.registry import get_registry

    info = get_registry().project_info(project)
    return Path(info["root"])


def _redact_text(text: str, *, token: str, project_root: Path) -> str:
    if not text:
        return ""
    redacted = text.replace(token, _REDACTED)
    redacted = redacted.replace(str(project_root) + "/", "./")
    redacted = redacted.replace(str(project_root), ".")
    redacted = re.sub(r"(https?://)[^@\s/]+@", r"\1***@", redacted)
    redacted = re.sub(r"(https?://)[^:@\s/]+:[^@\s/]+@", r"\1***:***@", redacted)
    return redacted


def _run_git(argv: list[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
    base_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/usr/local/bin"),
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if env:
        base_env.update(env)
    return subprocess.run(
        ["git", "-c", f"safe.directory={cwd}", *argv[1:]] if argv and argv[0] == "git" else argv,
        cwd=str(cwd),
        env=base_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _current_branch(cwd: Path) -> str:
    result = _run_git(["git", "branch", "--show-current"], cwd=cwd)
    branch = result.stdout.strip()
    if result.returncode != 0 or not branch:
        raise RuntimeError("GIT_DETACHED_HEAD")
    return branch


def _remote_url(cwd: Path, remote: str) -> str:
    result = _run_git(["git", "remote", "get-url", "--push", remote], cwd=cwd)
    if result.returncode != 0:
        raise RuntimeError("GIT_REMOTE_NOT_ALLOWED")
    url = result.stdout.strip()
    if not url:
        raise RuntimeError("GIT_REMOTE_NOT_ALLOWED")
    return url


def _verify_local_branch(cwd: Path, branch: str) -> None:
    result = _run_git(
        [
            "git",
            "-c",
            f"safe.directory={cwd}",
            "-c",
            f"safe.directory={cwd / '.git'}",
            "rev-parse",
            "--verify",
            f"refs/heads/{branch}",
        ],
        cwd=cwd,
    )
    if result.returncode != 0:
        raise RuntimeError("GIT_LOCAL_REF_MISSING")


def _staging_git_dir(project: str, project_root: Path) -> Path:
    digest = hashlib.sha256(f"{project}\0{project_root}".encode()).hexdigest()
    return _STAGING_ROOT / f"{digest}.git"


def _ensure_bare_repo(staging_git_dir: Path) -> None:
    staging_git_dir.parent.mkdir(parents=True, exist_ok=True)
    if staging_git_dir.is_dir() and (staging_git_dir / "HEAD").exists():
        return
    result = _run_git(["git", "init", "--bare", str(staging_git_dir)], cwd=staging_git_dir.parent)
    if result.returncode != 0:
        raise RuntimeError("GIT_PUSH_FAILED")


def _stage_branch_from_checkout(project_root: Path, staging_git_dir: Path, branch: str) -> None:
    git_dir = project_root / ".git"
    with tempfile.TemporaryDirectory(prefix="git-stage-bundle-") as temp_dir:
        bundle_path = Path(temp_dir) / f"{branch.replace('/', '_')}.bundle"
        bundle_result = _run_git(
            [
                "git",
                "-c",
                f"safe.directory={project_root}",
                "-c",
                f"safe.directory={git_dir}",
                "-C",
                str(project_root),
                "bundle",
                "create",
                str(bundle_path),
                f"refs/heads/{branch}",
            ],
            cwd=project_root,
        )
        if bundle_result.returncode != 0:
            raise RuntimeError("GIT_LOCAL_REF_MISSING")

        fetch_result = _run_git(
            [
                "git",
                "--git-dir",
                str(staging_git_dir),
                "fetch",
                "--no-tags",
                str(bundle_path),
                f"refs/heads/{branch}:refs/heads/{branch}",
            ],
            cwd=staging_git_dir.parent,
        )
        if fetch_result.returncode != 0:
            raise RuntimeError("GIT_LOCAL_REF_MISSING")


def _verify_staged_ref(staging_git_dir: Path, branch: str) -> str:
    result = _run_git(
        ["git", "--git-dir", str(staging_git_dir), "rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=staging_git_dir.parent,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("GIT_LOCAL_REF_MISSING")
    return result.stdout.strip()


def _add_allowed_remote_host(allowed_hosts: set[str], raw: str) -> None:
    value = raw.strip()
    if not value:
        return
    if "://" in value:
        host = urlparse(value).hostname or ""
    else:
        host = urlparse(f"//{value}").hostname or value.split(":", 1)[0]
    if host:
        allowed_hosts.add(host.lower())


def _parse_gitea_remote(remote_url: str) -> tuple[str, str, str]:
    if remote_url.startswith("git@") and ":" in remote_url:
        host_part, repo_part = remote_url.split(":", 1)
        host = host_part.split("@", 1)[1].lower()
        path = repo_part
    elif remote_url.startswith("ssh://") or remote_url.startswith("http://") or remote_url.startswith("https://"):
        parsed = urlparse(remote_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lstrip("/")
    else:
        raise RuntimeError("GIT_REMOTE_NOT_ALLOWED")

    path = path.removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2:
        raise RuntimeError("GIT_REMOTE_NOT_ALLOWED")
    owner, repo = parts

    allowed_hosts: set[str] = set()
    for env_name in ("GITEA_FORWARDED_HOST", "GITEA_API_BASE", "GITEA_GIT_BASE"):
        _add_allowed_remote_host(allowed_hosts, os.environ.get(env_name, ""))
    for item in re.split(r"[,\s]+", os.environ.get("GITEA_TRUSTED_REMOTE_HOSTS", "")):
        _add_allowed_remote_host(allowed_hosts, item)
    allowed_hosts.update({"gitea", "mcp-gitea", "192.0.2.103", "git.example.com"})

    if host not in allowed_hosts:
        raise RuntimeError("GIT_REMOTE_NOT_ALLOWED")
    return host, owner, repo


def _gitea_headers(token: str) -> dict[str, str]:
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": "agent-ssh-gateway-mcp/1.0",
    }
    forwarded_host = os.environ.get("GITEA_FORWARDED_HOST", "").strip()
    forwarded_proto = os.environ.get("GITEA_FORWARDED_PROTO", "https").strip() or "https"
    if forwarded_host:
        headers["X-Forwarded-Host"] = forwarded_host
        headers["X-Forwarded-Proto"] = forwarded_proto
        headers["Host"] = forwarded_host
    return headers


def _gitea_get(path: str, *, token: str) -> dict:
    api_base = os.environ.get("GITEA_API_BASE", "").strip()
    if not api_base:
        raise RuntimeError("GIT_REMOTE_UNAVAILABLE")
    try:
        with httpx.Client(base_url=api_base, headers=_gitea_headers(token), timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = client.get(path)
            if resp.status_code in (401, 403):
                raise RuntimeError("GIT_AUTH_FAILED")
            resp.raise_for_status()
            return resp.json()
    except RuntimeError:
        raise
    except httpx.TransportError as exc:
        raise RuntimeError("GIT_REMOTE_UNAVAILABLE") from exc
    except httpx.HTTPStatusError as exc:
        raise RuntimeError("GIT_PUSH_FAILED") from exc


def _repo_https_target(owner: str, repo: str, *, token: str) -> tuple[str, str]:
    user = _gitea_get("/user", token=token)
    repo_data = _gitea_get(f"/repos/{owner}/{repo}", token=token)
    username = str(user.get("login") or "").strip()
    clone_url = str(repo_data.get("clone_url") or "").strip()
    if not username or not clone_url:
        raise RuntimeError("GIT_PUSH_FAILED")
    return username, clone_url


def _classify_push_failure(stderr: str, stdout: str) -> str:
    text = f"{stderr}\n{stdout}".lower()
    if "authentication failed" in text or "access denied" in text or "forbidden" in text:
        return "GIT_AUTH_FAILED"
    if "non-fast-forward" in text or "fetch first" in text or "rejected" in text and "non-fast-forward" in text:
        return "GIT_NON_FAST_FORWARD"
    if "protected branch" in text or "protected" in text and "branch" in text:
        return "GIT_PROTECTED_BRANCH"
    return "GIT_PUSH_FAILED"


def _write_askpass() -> str:
    script = "#!/bin/sh\ncase \"$1\" in\n*Username*) printf '%s' \"$GIT_USERNAME\" ;;\n*Password*) printf '%s' \"$GIT_PASSWORD\" ;;\n*) exit 1 ;;\nesac\n"
    fd, path = tempfile.mkstemp(prefix="git-askpass-", suffix=".sh")
    os.close(fd)
    p = Path(path)
    p.write_text(script, encoding="utf-8")
    p.chmod(0o700)
    return path


def _push_staged_ref(staging_git_dir: Path, clone_url: str, branch: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    refspec = f"refs/heads/{branch}:refs/heads/{branch}"
    return _run_git(
        ["git", "--git-dir", str(staging_git_dir), "push", clone_url, refspec],
        cwd=staging_git_dir.parent,
        env=env,
        timeout=_GIT_TIMEOUT,
    )


def _full_commit_id(value: str | None, field: str) -> str | None:
    if value is None or value == "":
        return None
    normalized = value.strip().lower()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", normalized):
        raise ValueError(f"INVALID_INPUT: {field} must be a full 40- or 64-character hex commit id")
    return normalized


def _read_ref(cwd: Path, ref: str) -> str | None:
    result = _run_git(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=cwd)
    if result.returncode != 0:
        return None
    value = result.stdout.strip().lower()
    return value or None


def git_fetch_ref_control_plane(
    project: str,
    remote: str = "origin",
    branch: str = "master",
    expected_remote_head: str | None = None,
) -> dict[str, Any]:
    """Fetch one trusted remote branch into its remote-tracking ref with SHA guards."""
    remote = _validate_name(remote, "remote")
    branch = _validate_name(branch, "branch")
    expected_remote_head = _full_commit_id(expected_remote_head, "expected_remote_head")
    token = os.environ.get("GITEA_TOKEN", "").strip()
    if not token:
        return tool_error(tool="git_fetch_ref", code="GIT_AUTH_FAILED", message="GITEA_TOKEN not configured", retryable=False, source="gitea")

    try:
        project_root = _resolve_project_root(project)
        remote_url = _remote_url(project_root, remote)
        if not remote_url.startswith(("git@", "ssh://", "http://", "https://")):
            from examples.mcp_server.candidate_fetch import fetch_managed_candidate_base

            return fetch_managed_candidate_base(
                project, project_root, remote, branch, expected_remote_head, token=token
            )
        _host, owner, repo = _parse_gitea_remote(remote_url)
        username, clone_url = _repo_https_target(owner, repo, token=token)
        branch_data = _gitea_get(
            f"/repos/{owner}/{repo}/branches/{quote(branch, safe='')}", token=token
        )
        remote_head = _full_commit_id(
            str((branch_data.get("commit") or {}).get("id") or ""), "remote_head"
        )
        if remote_head is None:
            raise RuntimeError("SOURCE_REF_NOT_AVAILABLE")
    except (RuntimeError, ValueError) as exc:
        code = str(exc)
        allowed = {
            "GIT_REMOTE_NOT_ALLOWED",
            "GIT_AUTH_FAILED",
            "GIT_REMOTE_UNAVAILABLE",
            "SOURCE_REF_NOT_AVAILABLE",
        }
        return tool_error(
            tool="git_fetch_ref",
            code=code if code in allowed else "GIT_OPERATION_FAILED",
            message="Could not resolve trusted remote branch for fetch.",
            retryable=code == "GIT_REMOTE_UNAVAILABLE",
            source="gitea",
        )

    if expected_remote_head and remote_head != expected_remote_head:
        return tool_error(
            tool="git_fetch_ref",
            code="HEAD_MISMATCH",
            message="Remote branch HEAD does not match expected_remote_head; refusing fetch.",
            retryable=True,
            details={
                "project": project,
                "remote": remote,
                "branch": branch,
                "expected_remote_head": expected_remote_head,
                "actual_remote_head": remote_head,
            },
            source="gitea",
        )

    local_ref = f"refs/remotes/{remote}/{branch}"
    previous_head = _read_ref(project_root, local_ref)
    temp_ref = f"refs/mcp-fetch/{uuid.uuid4().hex}"
    askpass = _write_askpass()
    try:
        env = {
            "GIT_ASKPASS": askpass,
            "GIT_USERNAME": username,
            "GIT_PASSWORD": token,
            "GIT_TERMINAL_PROMPT": "0",
        }
        refspec = f"refs/heads/{branch}:{temp_ref}"
        result = _run_git(
            ["git", "fetch", "--no-tags", clone_url, refspec],
            cwd=project_root,
            env=env,
            timeout=_GIT_TIMEOUT,
        )
    except FileNotFoundError:
        return tool_error(tool="git_fetch_ref", code="GIT_DEPENDENCY_MISSING", message="git binary not found in MCP control plane image.", retryable=False)
    except subprocess.TimeoutExpired:
        return tool_error(tool="git_fetch_ref", code="TIMEOUT", message="git fetch timed out.", retryable=True)
    finally:
        Path(askpass).unlink(missing_ok=True)

    stdout = _redact_text(result.stdout, token=token, project_root=project_root)
    stderr = _redact_text(result.stderr, token=token, project_root=project_root)
    if result.returncode != 0:
        _run_git(["git", "update-ref", "-d", temp_ref], cwd=project_root)
        return tool_error(
            tool="git_fetch_ref",
            code="GIT_OPERATION_FAILED",
            message=f"git fetch failed: {stderr.strip() or stdout.strip() or 'unknown error'}",
            result=build_command_result(outcome="failed", exit_code=result.returncode, stdout=stdout, stderr=stderr),
            retryable=True,
            redacted=(stdout != result.stdout or stderr != result.stderr),
            source="gitea",
        )

    fetched_head = _read_ref(project_root, temp_ref)
    try:
        if fetched_head != remote_head:
            return tool_error(
                tool="git_fetch_ref",
                code="HEAD_MISMATCH",
                message="Remote branch changed while fetch was in progress; fetched ref does not match the preflight SHA.",
                retryable=True,
                details={
                    "project": project,
                    "remote": remote,
                    "branch": branch,
                    "preflight_remote_head": remote_head,
                    "fetched_head": fetched_head,
                    "local_ref": local_ref,
                    "phase": "post_fetch_remote_head_race",
                    "local_ref_unchanged": True,
                },
                source="gitea",
            )

        expected_old = previous_head or ("0" * len(remote_head))
        update = _run_git(
            ["git", "update-ref", local_ref, fetched_head, expected_old],
            cwd=project_root,
        )
        if update.returncode != 0:
            current_head = _read_ref(project_root, local_ref)
            details = {
                "project": project,
                "remote": remote,
                "branch": branch,
                "local_ref": local_ref,
                "expected_previous_head": previous_head,
                "actual_head": current_head,
                "fetched_head": fetched_head,
                "phase": "tracking_ref_update",
            }
            if current_head is not None and current_head != previous_head:
                return tool_error(
                    tool="git_fetch_ref",
                    code="WORKSPACE_CONTENDED",
                    message="Local tracking ref changed after fetch preflight; refusing to overwrite it.",
                    retryable=True,
                    details=details,
                    source="gitea",
                )
            # update-ref can fail while the old ref is unchanged (for example
            # permission to create its lock or append the reflog). Do not
            # manufacture a concurrent write or expose raw Git stderr.
            if any(marker in update.stderr.lower() for marker in (
                "permission denied", "operation not permitted",
                "read-only file system", "insufficient permission",
            )):
                return tool_error(
                    tool="git_fetch_ref",
                    code="GIT_WRITE_CAPABILITY_BLOCKED",
                    message="Tracking ref or reflog is not writeable on the Git control plane.",
                    retryable=False,
                    hint="Verify exact tracking metadata permissions with the workspace owner; do not blindly retry.",
                    details={**details, "blocked_components": ["tracking_refs"]},
                    source="gitea",
                )
            return tool_error(
                tool="git_fetch_ref",
                code="GIT_OPERATION_FAILED",
                message="Tracking-ref update failed without proven ref drift; inspect local Git metadata before retry.",
                retryable=False,
                details=details,
                source="gitea",
            )

        committed_head = _read_ref(project_root, local_ref)
        if committed_head != fetched_head:
            return tool_error(
                tool="git_fetch_ref",
                code="WORKSPACE_VERIFICATION_FAILED",
                message="Tracking-ref update returned success but exact-head postconditions were not met.",
                retryable=False,
                details={
                    "project": project,
                    "remote": remote,
                    "branch": branch,
                    "local_ref": local_ref,
                    "expected_head": fetched_head,
                    "actual_head": committed_head,
                },
                source="gitea",
            )

        return tool_success(
            tool="git_fetch_ref",
            result={
                **build_command_result(outcome="passed", exit_code=0, stdout=stdout, stderr=stderr),
                "project": project,
                "remote": remote,
                "branch": branch,
                "local_ref": local_ref,
                "previous_head": previous_head,
                "remote_head": remote_head,
                "fetched_head": fetched_head,
            },
            redacted=(stdout != result.stdout or stderr != result.stderr),
            source="gitea",
        )
    finally:
        _run_git(["git", "update-ref", "-d", temp_ref], cwd=project_root)


def git_push_control_plane(project: str, remote: str = "origin", branch: str | None = None) -> dict[str, Any]:
    remote = _validate_name(remote, "remote")
    token = os.environ.get("GITEA_TOKEN", "").strip()
    if not token:
        return tool_error(tool="git_push", code="GIT_AUTH_FAILED", message="GITEA_TOKEN not configured", retryable=False, source="gitea")

    try:
        project_root = _resolve_project_root(project)
    except Exception:
        return tool_error(tool="git_push", code="PROJECT_NOT_FOUND", message="Project is not registered or unavailable.", retryable=False)

    try:
        branch_name = _current_branch(project_root) if branch is None else _validate_name(branch, "branch")
    except RuntimeError as exc:
        if str(exc) == "GIT_DETACHED_HEAD":
            return tool_error(tool="git_push", code="GIT_DETACHED_HEAD", message="Cannot push from detached HEAD.", retryable=False)
        raise

    if branch_name in _PROTECTED_BRANCHES:
        return tool_error(tool="git_push", code="GIT_PROTECTED_BRANCH", message=f"Pushing protected branch {branch_name!r} is not allowed.", retryable=False)

    try:
        _verify_local_branch(project_root, branch_name)
        staging_git_dir = _staging_git_dir(project, project_root)
        _ensure_bare_repo(staging_git_dir)
        _stage_branch_from_checkout(project_root, staging_git_dir, branch_name)
        _verify_staged_ref(staging_git_dir, branch_name)
        remote_url = _remote_url(project_root, remote)
        _host, owner, repo = _parse_gitea_remote(remote_url)
        username, clone_url = _repo_https_target(owner, repo, token=token)
    except RuntimeError as exc:
        code = str(exc)
        messages = {
            "GIT_LOCAL_REF_MISSING": "Local branch/ref does not exist.",
            "GIT_REMOTE_NOT_ALLOWED": "Remote is invalid or not allowed for server-side push.",
            "GIT_AUTH_FAILED": "Authentication with Gitea failed.",
            "GIT_REMOTE_UNAVAILABLE": "Gitea API is unavailable.",
            "GIT_PUSH_FAILED": "Could not resolve push target from Gitea.",
        }
        return tool_error(tool="git_push", code=code if code in {"GIT_LOCAL_REF_MISSING", "GIT_REMOTE_NOT_ALLOWED", "GIT_AUTH_FAILED", "GIT_REMOTE_UNAVAILABLE", "GIT_PUSH_FAILED"} else "GIT_PUSH_FAILED", message=messages.get(code, "Server-side git push failed."), retryable=code == "GIT_REMOTE_UNAVAILABLE", source="gitea")

    askpass = _write_askpass()
    try:
        env = {
            "GIT_ASKPASS": askpass,
            "GIT_USERNAME": username,
            "GIT_PASSWORD": token,
            "GIT_TERMINAL_PROMPT": "0",
        }
        result = _push_staged_ref(staging_git_dir, clone_url, branch_name, env)
    except FileNotFoundError:
        return tool_error(tool="git_push", code="GIT_DEPENDENCY_MISSING", message="git binary not found in MCP control plane image.", retryable=False)
    except subprocess.TimeoutExpired:
        return tool_error(tool="git_push", code="TIMEOUT", message="git push timed out.", retryable=True)
    finally:
        Path(askpass).unlink(missing_ok=True)

    stdout = _redact_text(result.stdout, token=token, project_root=project_root)
    stderr = _redact_text(result.stderr, token=token, project_root=project_root)
    if result.returncode != 0:
        code = _classify_push_failure(stderr, stdout)
        retryable = code == "GIT_REMOTE_UNAVAILABLE"
        return tool_error(
            tool="git_push",
            code=code,
            message=f"git push failed: {stderr.strip() or stdout.strip() or 'unknown error'}",
            result=build_command_result(outcome="failed", exit_code=result.returncode, stdout=stdout, stderr=stderr),
            retryable=retryable,
            redacted=(stdout != result.stdout or stderr != result.stderr),
            source="gitea",
        )

    return tool_success(
        tool="git_push",
        result=build_command_result(outcome="passed", exit_code=0, stdout=stdout, stderr=stderr),
        redacted=(stdout != result.stdout or stderr != result.stderr),
        source="gitea",
    )
