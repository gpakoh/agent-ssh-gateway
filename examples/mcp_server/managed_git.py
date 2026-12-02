"""Credential-safe local Git push helpers for the trusted MCP control plane.

The ordinary gateway ``git_push`` tool executes inside the SSH executor and
therefore inherits whatever credentials a checkout happens to contain.  This
module is deliberately different: it never reads a checkout remote, never
accepts a caller-provided URL, and never persists the Gitea token.  The token
is supplied only to one child ``git`` process through environment-backed Git
configuration.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from app.gitea_push_diagnostics import safe_transport_failure
from examples.mcp_client_remote.fleet.shared import validate_repo_owner_or_name
from examples.mcp_server.registered_source_clone import (
    RegisteredSourceCloneError,
    clone_registered_commit_via_bundle,
)

_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_PROTECTED_BRANCHES = frozenset({"main", "master"})


class ManagedGitError(RuntimeError):
    """A sanitized managed-Git failure safe to expose through MCP."""


class ManagedGitMutationError(ManagedGitError):
    """A managed-Git failure after a remote mutation command was started.

    The remote may already have accepted the write even when the local Git
    process times out or exits non-zero, so callers must reconcile the remote
    postcondition before deciding whether a retry is safe.
    """

    def __init__(self, message: str, *, transport_failure: object = None) -> None:
        super().__init__(message)
        self.transport_failure = safe_transport_failure(transport_failure)


def validate_feature_branch(branch: str) -> str:
    branch = branch.strip()
    if (
        not branch
        or branch in _PROTECTED_BRANCHES
        or not _BRANCH_RE.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.endswith("/")
        or branch.startswith("-")
    ):
        raise ValueError(f"Invalid or protected destination branch: {branch!r}")
    return branch


def validate_expected_sha(expected_sha: str) -> str:
    value = expected_sha.strip().lower()
    if not _SHA1_RE.fullmatch(value):
        raise ValueError("expected_sha must be a full 40-character lowercase Git SHA-1")
    return value


def configured_gitea_git_base() -> str:
    """Return a credential-free HTTPS Git origin from trusted configuration."""

    explicit = os.environ.get("GITEA_GIT_BASE", "").strip()
    if explicit:
        raw = explicit
    else:
        forwarded_host = os.environ.get("GITEA_FORWARDED_HOST", "").strip()
        forwarded_proto = os.environ.get("GITEA_FORWARDED_PROTO", "https").strip().lower()
        if not forwarded_host:
            raise ManagedGitError(
                "GITEA_GIT_BASE or GITEA_FORWARDED_HOST is required for managed Git push"
            )
        raw = f"{forwarded_proto}://{forwarded_host}"

    parsed = urlsplit(raw)
    if parsed.scheme != "https":
        raise ManagedGitError("managed Git push requires an HTTPS Gitea origin")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ManagedGitError("managed Git origin must be a credential-free HTTPS origin")
    if parsed.path not in {"", "/"}:
        raise ManagedGitError("managed Git origin must not contain a path prefix")
    return urlunsplit(("https", parsed.netloc, "", "", "")).rstrip("/")


def _minimal_git_env(username: str, token: str) -> dict[str, str]:
    """Build the one-shot environment used by authenticated Git transport.

    The Basic-auth header exists only in the child environment. It is never
    written to .git/config, a credential helper, a URL, or argv. System and
    global Git config are disabled so ``url.*.insteadOf`` cannot rewrite the
    trusted HTTPS destination while that header is attached. Redirects are
    disabled for the same reason.
    """

    encoded = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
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
    env.update(
        {
            "HOME": "/nonexistent",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {encoded}",
            "GIT_CONFIG_KEY_1": "http.followRedirects",
            "GIT_CONFIG_VALUE_1": "false",
            "GIT_CONFIG_KEY_2": "credential.helper",
            "GIT_CONFIG_VALUE_2": "",
        }
    )
    return env


def push_exact_sha(
    *,
    project_root: str | Path,
    owner: str,
    repo: str,
    destination_branch: str,
    expected_sha: str,
    username: str,
    token: str,
    git_base: str,
    timeout: int = 60,
) -> None:
    """Push exactly ``expected_sha`` from one registered local repository."""

    owner = validate_repo_owner_or_name(owner, label="owner")
    repo = validate_repo_owner_or_name(repo, label="repo")
    destination_branch = validate_feature_branch(destination_branch)
    expected_sha = validate_expected_sha(expected_sha)
    if not username or not token:
        raise ManagedGitError("managed Git credentials are not configured")

    root = Path(project_root).resolve()
    if not root.is_dir():
        raise ManagedGitError("registered project root does not exist")

    remote = f"{git_base.rstrip('/')}/{owner}/{repo}.git"
    with tempfile.TemporaryDirectory(prefix="mcp-managed-git-") as tmp:
        staging = Path(tmp) / "repo"
        clean_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        }
        try:
            try:
                clone_registered_commit_via_bundle(
                    source_root=root,
                    expected_sha=expected_sha,
                    destination=staging,
                    base_env=clean_env,
                    timeout=30,
                )
            except RegisteredSourceCloneError as exc:
                # Only emit our fixed diagnostic category, never raw Git stderr.
                raise ManagedGitError(
                    f"failed to stage registered Git repository during {exc.phase}"
                    f" (failure_class={exc.failure_class})"
                ) from exc

            resolved = subprocess.run(
                ["git", "rev-parse", "--verify", f"{expected_sha}^{{commit}}"],
                cwd=staging,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
                env=clean_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManagedGitError("failed to stage exact local Git object") from exc
        if resolved.returncode != 0 or resolved.stdout.strip().lower() != expected_sha:
            raise ManagedGitError("expected_sha is not the exact staged commit object")

        auth_env = _minimal_git_env(username, token)
        auth_env["HOME"] = tmp
        auth_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        try:
            pushed = subprocess.run(
                [
                    "git",
                    "push",
                    "--porcelain",
                    remote,
                    f"{expected_sha}:refs/heads/{destination_branch}",
                ],
                cwd=staging,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=auth_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            kind = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "os_error"
            raise ManagedGitMutationError(
                "managed Git push did not complete", transport_failure={"kind": kind}
            ) from exc
        if pushed.returncode != 0:
            # Never surface raw stdout/stderr: Git can echo remote URLs and auth
            # diagnostics. The caller gets only a stable, credential-free error.
            raise ManagedGitMutationError(
                f"managed Git push failed with exit code {pushed.returncode}",
                transport_failure={"kind": "nonzero_exit", "exit_code": pushed.returncode},
            )


def push_trusted_staging_sha(
    *,
    staging_root: Path,
    owner: str,
    repo: str,
    destination_branch: str,
    expected_sha: str,
    username: str,
    token: str,
    git_base: str,
    timeout: int = 60,
) -> None:
    """Push one already-authorized commit from a receipt-bound staging repo.

    ``staging_root`` is deliberately not an MCP/user argument.  The only caller
    is the task-candidate adapter after ``validate_task_candidate_for_push``
    derived the path from the control-plane-only candidate store and verified
    that its HEAD is exactly the receipt's candidate SHA.
    """
    owner = validate_repo_owner_or_name(owner, label="owner")
    repo = validate_repo_owner_or_name(repo, label="repo")
    destination_branch = validate_feature_branch(destination_branch)
    expected_sha = validate_expected_sha(expected_sha)
    if not username or not token:
        raise ManagedGitError("managed Git credentials are not configured")
    root = staging_root.resolve()
    if not root.is_dir():
        raise ManagedGitError("trusted candidate staging repository is unavailable")

    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(root.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        resolved = subprocess.run(
            ["git", "rev-parse", "--verify", f"{expected_sha}^{{commit}}"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env=clean_env,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env=clean_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManagedGitError("trusted candidate object verification did not complete") from exc
    if (
        resolved.returncode != 0
        or resolved.stdout.strip().lower() != expected_sha
        or head.returncode != 0
        or head.stdout.strip().lower() != expected_sha
    ):
        raise ManagedGitError("trusted candidate staging does not resolve to expected_sha")

    remote = f"{git_base.rstrip('/')}/{owner}/{repo}.git"
    auth_env = _minimal_git_env(username, token)
    auth_env["HOME"] = str(root.parent)
    auth_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    try:
        pushed = subprocess.run(
            [
                "git",
                "push",
                "--porcelain",
                remote,
                f"{expected_sha}:refs/heads/{destination_branch}",
            ],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=auth_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManagedGitError("managed Git push did not complete") from exc
    if pushed.returncode != 0:
        raise ManagedGitError(f"managed Git push failed with exit code {pushed.returncode}")


def delete_remote_branch_with_lease(
    *,
    owner: str,
    repo: str,
    branch: str,
    expected_sha: str,
    username: str,
    token: str,
    git_base: str,
    timeout: int = 60,
) -> None:
    """Delete one remote feature branch only while it still equals ``expected_sha``.

    The remote is derived from trusted Gitea configuration and credentials
    exist only in the one-shot child environment.  The explicit
    ``--force-with-lease=<ref>:<expect>`` turns deletion into a remote-side
    compare-and-delete: if another actor moves the branch, Git rejects it.
    Deletion is confirmed only with an exact ``ls-remote`` ref lookup.
    """

    owner = validate_repo_owner_or_name(owner, label="owner")
    repo = validate_repo_owner_or_name(repo, label="repo")
    branch = validate_feature_branch(branch)
    expected_sha = validate_expected_sha(expected_sha)
    if not username or not token:
        raise ManagedGitError("managed Git credentials are not configured")

    remote = f"{git_base.rstrip('/')}/{owner}/{repo}.git"
    exact_ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="mcp-managed-git-delete-") as tmp:
        clean_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        }
        try:
            initialized = subprocess.run(
                ["git", "init", "--bare", "."],
                cwd=tmp,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
                env=clean_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManagedGitError("failed to stage managed branch deletion") from exc
        if initialized.returncode != 0:
            raise ManagedGitError("failed to stage managed branch deletion")

        auth_env = _minimal_git_env(username, token)
        auth_env["HOME"] = tmp
        auth_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        lease = f"--force-with-lease={exact_ref}:{expected_sha}"
        refspec = f":{exact_ref}"
        try:
            deleted = subprocess.run(
                ["git", "push", "--porcelain", lease, remote, refspec],
                cwd=tmp,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=auth_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManagedGitError("managed Git branch deletion did not complete") from exc
        if deleted.returncode != 0:
            # Do not surface stdout/stderr; Git may echo remote/auth diagnostics.
            raise ManagedGitError(
                f"managed Git branch deletion rejected with exit code {deleted.returncode}"
            )

        try:
            checked = subprocess.run(
                ["git", "ls-remote", "--exit-code", remote, exact_ref],
                cwd=tmp,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=auth_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManagedGitError("managed Git branch existence check did not complete") from exc
        if checked.returncode == 2:
            return
        if checked.returncode == 0:
            refs = [line.split() for line in checked.stdout.splitlines() if line.strip()]
            if any(len(parts) == 2 and parts[1] == exact_ref for parts in refs):
                raise ManagedGitError("remote branch still exists after managed deletion")
            raise ManagedGitError("managed Git branch existence check returned ambiguous output")
        raise ManagedGitError(
            f"managed Git branch existence check failed with exit code {checked.returncode}"
        )
