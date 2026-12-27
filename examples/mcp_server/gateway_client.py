"""HTTP client for the experimental MCP server example."""

from __future__ import annotations

import copy
import dataclasses
import functools
import math
import os
import re
import threading
import time
import weakref
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any

import anyio
import httpx
from command_policy import validate_readonly_command


def _project_root() -> str:
    root = os.environ.get("MCP_GATEWAY_PROJECT_ROOT", "").strip().rstrip("/")
    if not root:
        raise GatewayClientError("MCP_GATEWAY_PROJECT_ROOT is required for project tools")
    return root


def _safe_project(project: str) -> str:
    if not project:
        raise GatewayClientError("project argument is required")
    parts = project.strip("/").split("/")
    for p in parts:
        if p in ("..", ".", "~", ""):
            raise GatewayClientError(f"Invalid project name: {project!r}")
    return "/".join(parts)


_SCRIPT_BODY_DELIM = "__AGENT_SCRIPT_BODY__"


def _script_stdin_wrapper(script: str) -> str:
    """Wrap a script so the SSH target materializes it to a temp file and
    runs ``sh`` on the file, instead of ``sh`` consuming the script from
    the channel stdin.

    With stdin piping, a long-running child of the script (opencode spawns
    a background snapshot ``git add`` after its run) inherits the channel
    stdin. The shell's un-parsed script tail is then gone when the shell
    reaches it, and ``sh`` aborts at EOF with 'unexpected end of file
    (expecting \"fi\")' (exit 2) right after the child -- the agent's diff
    is already saved, so the job looks failed despite complete work
    (confirmed live in the E2E smoke, runs 1-4). Running from a file makes
    the shell's input the file: heredocs are read from the file, not stdin,
    and the inner script's children inherit a drained pipe (EOF), so
    nothing can consume the script source.

    The temp file lives in the SSH target's /tmp (writable there); the
    project root itself is never touched, preserving the read-only-root
    guarantee for the MCP container.
    """
    return (
        "tmpf=$(mktemp /tmp/agent-script-XXXXXX)\n"
        f"cat > \"$tmpf\" <<'{_SCRIPT_BODY_DELIM}'\n"
        + script.rstrip("\n")
        + f"\n{_SCRIPT_BODY_DELIM}\n"
        'sh "$tmpf"\n'
        "rc=$?\n"
        'rm -f "$tmpf"\n'
        "exit $rc\n"
    )


def resolve_file_path(path: str) -> str:
    """Resolve a file path for gateway file operations.

    Relative paths are resolved under MCP_GATEWAY_PROJECT_ROOT.
    Absolute paths must be an exact root or its path-component descendant,
    not merely start with the same string as a sibling directory.
    Path traversal (..) is blocked.

    Returns the gateway-target path without filesystem dereferencing.
    """
    if not isinstance(path, str) or not path:
        raise GatewayClientError("path must be a non-empty string")

    if ".." in path.split("/"):
        raise GatewayClientError("path traversal blocked")

    raw_root = os.environ.get("MCP_GATEWAY_PROJECT_ROOT", "").strip()
    # Keep filesystem root as "/" instead of treating it as unset.
    root = raw_root.rstrip("/") or ("/" if raw_root.startswith("/") else "")

    if path.startswith("/"):
        if root and path != root and not path.startswith(root.rstrip("/") + "/"):
            raise GatewayClientError("absolute path is outside allowed project root")
        return path

    if root:
        return root.rstrip("/") + "/" + path.lstrip("/")

    return path


class GatewayClientError(RuntimeError):
    """Raised when the gateway returns an error.

    Attributes:
        status_code: HTTP status code from the gateway, or None for client-side errors.
        body: Parsed JSON body from the gateway response, or None.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _http_rate_limit_error_body(
    response: httpx.Response, body: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Allowlisted 429 recovery evidence without proxy-supplied body content.

    The Gateway REST 429 can be flat or nested under detail; an intermediate
    proxy may replace either with arbitrary, sensitive text. Preserve known
    machine codes and bounded retry/bucket hints, never untrusted messages,
    debugging fields or unknown keys. No retries, caching or coalescing.
    """
    if response.status_code != 429:
        return body

    top = body if isinstance(body, dict) else {}
    detail = top.get("detail")
    nested = detail if isinstance(detail, dict) else {}
    known_codes = {"RATE_LIMITED", "RATE_LIMIT_EXCEEDED", "SESSION_LIMIT_EXCEEDED"}
    code = next(
        (
            value
            for value in (top.get("code"), nested.get("code"))
            if isinstance(value, str) and value in known_codes
        ),
        "RATE_LIMIT_EXCEEDED",
    )
    retry = top.get("retryable")
    if type(retry) is not bool:
        retry = nested.get("retryable")
    if type(retry) is not bool:
        retry = True

    top_details = top.get("details")
    nested_details = nested.get("details")
    sources = tuple(
        value for value in (top_details, nested_details) if isinstance(value, dict)
    )
    metadata: dict[str, Any] = {}
    for source in sources:
        operation = source.get("operation_class")
        if isinstance(operation, str) and operation in {
            "request", "connect", "execute", "prewarm", "port-check"
        }:
            metadata["operation_class"] = operation
        bucket = source.get("bucket_class")
        if isinstance(bucket, str) and bucket in {"ip", "master", "session"}:
            metadata["bucket_class"] = bucket
        identifier = source.get("bucket_id")
        if isinstance(identifier, str) and re.fullmatch(r"bkt_[0-9a-f]{24}", identifier):
            metadata["bucket_id"] = identifier
        seconds = source.get("retry_after_seconds")
        if type(seconds) is int and 1 <= seconds <= 86400:
            metadata["retry_after_seconds"] = seconds

    raw_retry = response.headers.get("Retry-After", "")
    if (
        isinstance(raw_retry, str)
        and 1 <= len(raw_retry) <= 5
        and raw_retry.isascii()
        and raw_retry.isdecimal()
        and int(raw_retry) <= 86400
    ):
        metadata["retry_after_seconds"] = max(1, int(raw_retry))
    bucket = response.headers.get("X-RateLimit-Bucket", "")
    if bucket in {"ip", "master", "session"}:
        metadata["bucket_class"] = bucket
    bucket_id = response.headers.get("X-RateLimit-Bucket-ID", "")
    if isinstance(bucket_id, str) and re.fullmatch(r"bkt_[0-9a-f]{24}", bucket_id):
        metadata["bucket_id"] = bucket_id

    sanitized: dict[str, Any] = {
        "code": code,
        "message": (
            "Gateway session capacity exceeded"
            if code == "SESSION_LIMIT_EXCEEDED"
            else "Gateway rate limit response"
        ),
        "retryable": retry,
    }
    if metadata:
        sanitized["details"] = metadata
    return sanitized


def _transport_error(exc: httpx.RequestError) -> GatewayClientError:
    """Translate httpx transport failures into the local client error contract.

    Request details are deliberately not copied: httpx exception strings may
    contain internal hostnames, URLs, query parameters, or other deployment
    details that must not cross the MCP boundary.
    """
    if isinstance(exc, httpx.TimeoutException):
        message = "Gateway request timed out"
        code = "TIMEOUT"
    else:
        message = "Gateway transport unavailable"
        code = "REMOTE_UNAVAILABLE"
    return GatewayClientError(
        message,
        body={
            "message": message,
            "code": code,
            "retryable": True,
        },
    )


def _is_missing_session_cleanup(exc: Exception) -> bool:
    """Return True only when disconnect says the target SID is already gone.

    Reconnect cleanup is idempotent: a gateway-side idle reaper may delete the
    stale SID before the scoped client gets a chance to disconnect it. That
    specific outcome must not become permanent ``_retired`` debt. Transport
    failures and other server errors remain real cleanup failures.
    """
    if not isinstance(exc, GatewayClientError):
        return False
    body = exc.body or {}
    detail = body.get("detail")
    body_code = detail.get("code") if isinstance(detail, dict) else body.get("code")
    has_missing_code = body_code == GatewayClient._SESSION_NOT_FOUND
    has_missing_sentinel = GatewayClient._SESSION_NOT_FOUND in str(exc)
    if exc.status_code == 404:
        # A bare 404 can also mean an absent route/proxy mismatch. Only the
        # gateway's machine-readable missing-session outcome is idempotent.
        return has_missing_code or has_missing_sentinel
    if exc.status_code is not None:
        return False
    return has_missing_code or has_missing_sentinel


@dataclasses.dataclass(frozen=True)
class CleanupTargets:
    """Frozen set of SIDs that need network disconnect after pool lock release.

    ``prepare_release()`` is LOCAL ONLY (no network I/O). It freezes ownership
    state into this structure so callers can perform cleanup *after* releasing
    pool-level locks.  Borrowed seed SIDs are never included.
    """

    current_sid: str = ""
    retired_sids: frozenset[str] = dataclasses.field(default_factory=frozenset)

    @property
    def all_sids(self) -> set[str]:
        """Every SID that must be attempted for disconnect."""
        result: set[str] = set()
        if self.current_sid:
            result.add(self.current_sid)
        result.update(self.retired_sids)
        return result


class GatewayClient:
    """Small HTTP wrapper around agent-ssh-gateway."""

    _SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    _CONNECT_GOVERNOR_LOCK = threading.Lock()
    _connect_retry_not_before = 0.0

    # Share only concurrent transport-agnostic reads across MCP lifecycles.
    # All other GETs remain scoped to the instance and its logical SSH SID.
    # The key contains the exact URL and API authority; a completed future
    # is always removed, so this is not a cross-session response cache.
    _SHARED_GET_INFLIGHT_LOCK = threading.Lock()
    _SHARED_GET_MAX_INFLIGHT = 128
    _shared_get_inflight: dict[
        tuple[str, str, str, str, tuple[tuple[str, str], ...], int],
        Future[dict[str, Any]],
    ] = {}

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        session_id: str | None = None,
        ssh_host: str | None = None,
        ssh_port: int | None = None,
        ssh_user: str | None = None,
        ssh_password: str | None = None,
        ssh_private_key: str | None = None,
        ssh_key_path: str | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("GATEWAY_BASE_URL", "http://localhost:8085")
        ).rstrip("/")
        self.api_key = api_key or os.environ.get("GATEWAY_API_KEY", "")
        self.session_id = (
            session_id if session_id is not None else os.environ.get("GATEWAY_SESSION_ID", "")
        )
        self.command_timeout = int(os.environ.get("MCP_GATEWAY_COMMAND_TIMEOUT", "120"))
        self.async_job_timeout = int(os.environ.get("MCP_GATEWAY_ASYNC_JOB_TIMEOUT", "3600"))
        self.job_timeout = int(os.environ.get("MCP_GATEWAY_JOB_TIMEOUT", "180"))
        self._http_timeout = int(os.environ.get("MCP_GATEWAY_HTTP_TIMEOUT", "120"))
        self._release_http_timeout = float(os.environ.get("MCP_GATEWAY_RELEASE_HTTP_TIMEOUT", "2"))

        self._reconnect_lock = threading.Lock()
        self._get_inflight_lock = threading.Lock()
        self._get_inflight: dict[
            tuple[str, str, str, str, tuple[tuple[str, str], ...], int],
            Future[dict[str, Any]],
        ] = {}
        self._retired: set[str] = set()
        self._reuse_existing = True
        self._release_managed = False
        self._owns_session = False
        self._released = False
        self._ephemeral = False
        self._idle_timeout_seconds: int | None = None
        self._ssh_host = (
            ssh_host if ssh_host is not None else os.environ.get("GATEWAY_SSH_HOST", "")
        )
        self._ssh_port = (
            ssh_port if ssh_port is not None else int(os.environ.get("GATEWAY_SSH_PORT", "22"))
        )
        self._ssh_user = (
            ssh_user
            if ssh_user is not None
            else (
                os.environ.get("GATEWAY_SSH_USER", "") or os.environ.get("GATEWAY_SSH_USERNAME", "")
            )
        )
        self._ssh_password = (
            ssh_password if ssh_password is not None else os.environ.get("GATEWAY_SSH_PASSWORD", "")
        )
        self._ssh_private_key = (
            ssh_private_key
            if ssh_private_key is not None
            else os.environ.get("GATEWAY_SSH_PRIVATE_KEY", "")
        )
        if not self._ssh_private_key:
            key_path = (
                ssh_key_path
                if ssh_key_path is not None
                else os.environ.get("GATEWAY_SSH_KEY_PATH", "")
            )
            if key_path:
                try:
                    with open(key_path) as f:
                        self._ssh_private_key = f.read()
                except OSError:
                    pass

    def _headers(self, api_key: str | None = None) -> dict[str, str]:
        effective_api_key = self.api_key if api_key is None else api_key
        if not effective_api_key:
            raise GatewayClientError("GATEWAY_API_KEY is required")
        return {"X-API-Key": effective_api_key}

    def fork_session(self) -> GatewayClient:
        """Clone connection/auth configuration with independent mutable session state.

        MCP transports may execute concurrently inside one server process.  Sharing
        ``self.session_id`` between those logical clients makes an auto-reconnect in
        one transport mutate the default session selected by every other transport.
        The current session id is copied as an initial immutable value so deployments
        that intentionally provide only ``GATEWAY_SESSION_ID`` keep working. It is a
        borrowed seed: releasing the MCP transport must not disconnect it. Any later
        connect/reconnect creates a distinct gateway logical SID for this MCP transport.

        Gateway ``reuse_existing=True`` returns the same logical SID, and disconnecting
        that SID removes it for every holder. Scoped clients therefore deliberately
        disable SID reuse rather than trying to implement a process-local refcount that
        could not protect holders in another MCP server process.
        """
        fork = GatewayClient(
            base_url=self.base_url,
            api_key=self.api_key,
            session_id=self.session_id,
            ssh_host=self._ssh_host,
            ssh_port=self._ssh_port,
            ssh_user=self._ssh_user,
            ssh_password=self._ssh_password,
            ssh_private_key=self._ssh_private_key,
        )
        fork.command_timeout = self.command_timeout
        fork.async_job_timeout = self.async_job_timeout
        fork.job_timeout = self.job_timeout
        fork._http_timeout = self._http_timeout
        fork._release_http_timeout = self._release_http_timeout
        fork._reuse_existing = False
        fork._release_managed = True
        fork._owns_session = False
        fork._ephemeral = True
        fork._idle_timeout_seconds = 300
        return fork

    def _reconnect_session(self) -> None:
        if self._released:
            raise GatewayClientError("MCP session is closed")
        for retired_sid in list(self._retired):
            if retired_sid == self.session_id:
                continue
            try:
                self._post(
                    "/api/ssh/disconnect",
                    {"session_id": retired_sid},
                    timeout=self._release_http_timeout,
                )
                self._retired.discard(retired_sid)
            except Exception as exc:
                if _is_missing_session_cleanup(exc):
                    self._retired.discard(retired_sid)
        if self._retired:
            raise GatewayClientError(
                f"reconnect blocked: {len(self._retired)} retired SID(s) still awaiting cleanup"
            )
        old_owned_sid = self.session_id if self._release_managed and self._owns_session else ""
        if not self._ssh_host or not self._ssh_user:
            raise GatewayClientError(
                "GATEWAY_SSH_HOST and GATEWAY_SSH_USER are required for auto-reconnect"
            )
        payload: dict[str, Any] = {
            "host": self._ssh_host,
            "port": self._ssh_port,
            "username": self._ssh_user,
            "reuse_existing": self._reuse_existing,
        }
        if self._ssh_password:
            payload["password"] = self._ssh_password
        if self._ssh_private_key:
            payload["private_key"] = self._ssh_private_key
        if self._ephemeral:
            payload["ephemeral"] = True
        if self._idle_timeout_seconds is not None:
            payload["idle_timeout_seconds"] = self._idle_timeout_seconds

        with GatewayClient._CONNECT_GOVERNOR_LOCK:
            remaining = GatewayClient._connect_retry_not_before - time.monotonic()
            if remaining > 0:
                raise GatewayClientError(
                    "auto-reconnect cooldown active after 429",
                    status_code=429,
                    body={
                        "message": "Gateway connection rate limit active",
                        "code": "RATE_LIMIT_EXCEEDED",
                        "retryable": True,
                        "details": {"retry_after_seconds": math.ceil(remaining)},
                    },
                )
            try:
                response = httpx.post(
                    f"{self.base_url}/api/ssh/connect",
                    json=payload,
                    headers=self._headers(),
                    timeout=30,
                    trust_env=False,
                )
            except httpx.RequestError as exc:
                raise _transport_error(exc) from exc
            if response.status_code >= 400:
                body: dict[str, Any] = {}
                try:
                    parsed = response.json()
                    if isinstance(parsed, dict):
                        body = parsed
                except Exception:
                    pass
                if response.status_code == 429:
                    err_body = _http_rate_limit_error_body(response, body)
                    assert isinstance(err_body, dict)
                    # Session capacity is not a request-rate bucket: another
                    # client must be able to connect once a slot is freed.
                    # Only a numeric HTTP header from a real request-rate
                    # 429 may install the shared reconnect cooldown.
                    raw_wait = response.headers.get("Retry-After", "")
                    if (
                        err_body["code"] != "SESSION_LIMIT_EXCEEDED"
                        and isinstance(raw_wait, str)
                        and 1 <= len(raw_wait) <= 5
                        and raw_wait.isascii()
                        and raw_wait.isdecimal()
                        and int(raw_wait) <= 86400
                    ):
                        GatewayClient._connect_retry_not_before = (
                            time.monotonic() + max(1, int(raw_wait))
                        )
                else:
                    err_body = body or {
                        "message": "Gateway returned an error",
                        "code": "HTTP_ERROR",
                        "retryable": response.status_code >= 500,
                        "http_status": response.status_code,
                    }
                code = err_body.get("code") or "HTTP_ERROR"
                raise GatewayClientError(
                    f"auto-reconnect failed: {response.status_code} ({code})",
                    status_code=response.status_code,
                    body=err_body,
                )
        data = response.json()
        self.session_id = data["session_id"]
        if self._release_managed:
            self._owns_session = True
        if old_owned_sid and old_owned_sid != self.session_id:
            try:
                self._post(
                    "/api/ssh/disconnect",
                    {"session_id": old_owned_sid},
                    timeout=self._release_http_timeout,
                )
            except Exception as exc:
                if self._release_managed and not _is_missing_session_cleanup(exc):
                    self._retired.add(old_owned_sid)

    def connect(self) -> str:
        """Establish SSH session and return session_id."""
        with self._reconnect_lock:
            self._reconnect_session()
            assert self.session_id is not None
            return self.session_id

    def disconnect(self, session_id: str | None = None) -> None:
        """Close SSH session. Best-effort — never raises."""
        sid = session_id or self.session_id
        if not sid:
            return
        try:
            self._post("/api/ssh/disconnect", {"session_id": sid})
        except Exception:
            pass
        if sid == self.session_id:
            self.session_id = ""

    def prepare_release(self) -> CleanupTargets:
        """Atomically end local ownership and return cleanup targets.

        LOCAL ONLY — no network I/O.  Returns a frozen snapshot of every SID
        that needs a remote disconnect attempt.  After this call the client is
        released and can no longer reconnect.

        Borrowed seed SIDs are never included in the targets.
        """
        with self._reconnect_lock:
            if not self._release_managed or self._released:
                return CleanupTargets()
            current_sid = self.session_id if self._owns_session else ""
            retired_sids = frozenset(self._retired)
            self._released = True
            self.session_id = ""
            self._owns_session = False
            self._retired.clear()
            return CleanupTargets(current_sid=current_sid, retired_sids=retired_sids)

    def release(self) -> None:
        """Release resources owned by an MCP-scoped fork exactly once.

        Synchronous callers keep the historical best-effort behavior.  MCP lifespan
        teardown uses ``prepare_release()`` plus ``release_sid_async()`` so network
        cleanup remains cancellable and cannot escape the owning lifecycle.
        """
        targets = self.prepare_release()
        for sid in targets.all_sids:
            try:
                self._post(
                    "/api/ssh/disconnect",
                    {"session_id": sid},
                    timeout=self._release_http_timeout,
                )
            except Exception:
                # Lifecycle cleanup is best-effort. Gateway idle cleanup remains the
                # final safety net if teardown happens during a gateway outage.
                pass

    async def _post_async(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float | int,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(trust_env=False) as async_client:
                response = await async_client.post(
                    f"{self.base_url}{path}",
                    json=payload,
                    headers=self._headers(),
                    timeout=timeout,
                )
        except httpx.RequestError as exc:
            raise _transport_error(exc) from exc
        if response.status_code >= 400:
            if response.status_code == 429:
                raw: dict[str, Any] | None = None
                try:
                    data = response.json()
                    if isinstance(data, dict):
                        raw = data
                except Exception:
                    pass
                safe = _http_rate_limit_error_body(response, raw)
                assert isinstance(safe, dict)
                raise GatewayClientError(
                    safe["message"], status_code=429, body=safe
                )
            raise GatewayClientError(
                f"POST {path} failed: {response.status_code} {response.text}",
                status_code=response.status_code,
            )
        data = response.json()
        return data if isinstance(data, dict) else {}

    async def heartbeat_owned_session_async(self) -> bool:
        """Touch this scoped client's currently owned SID without reconnecting.

        The SID snapshot is taken under the client's reconnect lock, but network I/O
        happens after the lock is released. Borrowed seed SIDs and released clients
        are deliberately ignored: an MCP lifecycle may keep alive only a session it
        created and owns. A failed heartbeat is advisory only; the next real SSH
        operation retains the existing SESSION_NOT_FOUND reconnect path, avoiding a
        background reconnect burst against the rate-limited connect endpoint.
        """
        with self._reconnect_lock:
            if (
                not self._release_managed
                or self._released
                or not self._owns_session
                or not self.session_id
            ):
                return False
            sid = self.session_id
            timeout = self._release_http_timeout

        try:
            with anyio.move_on_after(timeout):
                await self._post_async(
                    "/api/ssh/heartbeat",
                    {"session_id": sid},
                    timeout=timeout,
                )
                return True
        except Exception:
            return False
        return False

    async def release_sid_async(self, sid: str) -> None:
        """Best-effort cancellable disconnect for a SID already detached locally."""
        if not sid:
            return
        try:
            with anyio.move_on_after(self._release_http_timeout):
                await self._post_async(
                    "/api/ssh/disconnect",
                    {"session_id": sid},
                    timeout=self._release_http_timeout,
                )
        except Exception:
            # Request failures are best-effort. Cancellation classes inherit
            # BaseException and therefore still propagate to the owning task group.
            pass

    @staticmethod
    def _retry_on_session_not_found(
        func: Any,
    ) -> Any:
        @functools.wraps(func)
        def wrapper(self: GatewayClient, *args: Any, **kwargs: Any) -> Any:
            for attempt in range(2):
                stale_sid = self.session_id
                try:
                    return func(self, *args, **kwargs)
                except GatewayClientError as e:
                    if attempt == 0 and GatewayClient._SESSION_NOT_FOUND in str(e):
                        with self._reconnect_lock:
                            if self.session_id == stale_sid:
                                self._reconnect_session()
                        continue
                    raise
            return None  # unreachable

        return wrapper

    @staticmethod
    def _coalescible_get_params(
        path: str, params: dict[str, Any] | None
    ) -> tuple[tuple[str, str], ...] | None:
        """Return a canonical query key only for bounded, idempotent reads.

        Long-poll waits and every unreviewed GET remain independent. This is
        in-flight singleflight only; completed responses are never cached.
        """
        query = params if params is not None else {}
        if not isinstance(query, dict):
            return None

        def safe_segment(value: str) -> bool:
            return (
                1 <= len(value) <= 128
                and value.isascii()
                and all(char.isalnum() or char in "._-" for char in value)
            )

        if path in {"/health", "/api/ssh/sessions"}:
            return () if not query else None

        parts = path.strip("/").split("/")
        if (
            len(parts) == 5
            and parts[:3] == ["api", "ssh", "session"]
            and parts[4] == "health"
            and safe_segment(parts[3])
            and not query
        ):
            return ()

        if path == "/api/jobs/submissions/resolve":
            submission_key = query.get("submission_key")
            if (
                not isinstance(submission_key, str)
                or not submission_key
                or len(submission_key) > 512
            ):
                return None
            if set(query) == {"submission_key"}:
                return (("submission_key", submission_key),)
            if (
                set(query) == {"submission_key", "family"}
                and query.get("family") == "true"
            ):
                return (("family", "true"), ("submission_key", submission_key))
            return None

        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and safe_segment(parts[2]):
            if parts[3] == "status" and not query:
                return ()
            if parts[3] == "result" and set(query) == {"redact_output"}:
                redact_output = query.get("redact_output")
                if isinstance(redact_output, str) and redact_output in {"true", "false"}:
                    return (("redact_output", redact_output),)
        return None

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        coalesced_params = self._coalescible_get_params(path, params)
        if (
            coalesced_params is None
            or not self._ephemeral
            or self._released
            or timeout <= 0
        ):
            return self._get_direct(path, params=params, timeout=timeout)

        # Snapshot the request identity and use the same values on the wire.
        # A concurrent auth/base URL mutation must never join another identity.
        base_url = self.base_url
        api_key = self.api_key
        session_id = self.session_id
        params_snapshot = dict(coalesced_params) if coalesced_params else None
        # /health and /api/ssh/sessions are independent of the selected SSH
        # session. Other clients with precisely the same API authority may
        # share their in-flight read. All session/job/submission reads retain
        # their existing instance-local and SID-specific isolation.
        transport_independent = (
            bool(api_key)
            and path in {"/health", "/api/ssh/sessions"}
            and coalesced_params == ()
        )
        if transport_independent:
            inflight_lock = GatewayClient._SHARED_GET_INFLIGHT_LOCK
            inflight = GatewayClient._shared_get_inflight
            flight_session_id = ""
        else:
            inflight_lock = self._get_inflight_lock
            inflight = self._get_inflight
            flight_session_id = session_id
        key = (base_url, api_key, flight_session_id, path, coalesced_params, timeout)
        with inflight_lock:
            shared = inflight.get(key)
            leader = shared is None
            # Preserve in-flight matches even at capacity, but never allocate
            # another process-shared Future for a new identity once full.
            overflow = (
                transport_independent
                and leader
                and len(inflight) >= GatewayClient._SHARED_GET_MAX_INFLIGHT
            )
            if shared is None and not overflow:
                shared = Future()
                inflight[key] = shared
        if overflow:
            # No global flight entry and no caching: use the exact snapped
            # transport authority, not mutable client properties.
            return self._get_direct(
                path,
                params=params_snapshot,
                timeout=timeout,
                base_url=base_url,
                api_key=api_key,
            )
        assert shared is not None

        if not leader:
            try:
                # Independent caller deadline: do not wait forever for a leader.
                return copy.deepcopy(shared.result(timeout=timeout))
            except GatewayClientError as exc:
                if transport_independent:
                    # A process-wide flight must not hand the same mutable
                    # exception/body object to two separate MCP lifecycles.
                    raise GatewayClientError(
                        str(exc),
                        status_code=exc.status_code,
                        body=copy.deepcopy(exc.body),
                    ) from None
                raise
            except FutureTimeoutError as exc:
                raise GatewayClientError(
                    "Gateway request timed out",
                    body={
                        "message": "Gateway request timed out",
                        "code": "TIMEOUT",
                        "retryable": True,
                    },
                ) from exc

        try:
            result = self._get_direct(
                path,
                params=params_snapshot,
                timeout=timeout,
                base_url=base_url,
                api_key=api_key,
            )
            # A different client must not observe post-return mutations to
            # the leader's successful response while receiving its own copy.
            shared.set_result(copy.deepcopy(result) if transport_independent else result)
            return result
        except BaseException as exc:
            shared.set_exception(exc)
            raise
        finally:
            with inflight_lock:
                if inflight.get(key) is shared:
                    del inflight[key]

    def _get_direct(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        try:
            response = httpx.get(
                f"{self.base_url if base_url is None else base_url}{path}",
                params=params,
                headers=self._headers(api_key),
                timeout=timeout,
                trust_env=False,
            )
        except httpx.RequestError as exc:
            raise _transport_error(exc) from exc
        if response.status_code >= 400:
            body: dict[str, Any] | None = None
            try:
                body = response.json()
            except Exception:
                pass
            body = _http_rate_limit_error_body(response, body)
            raise GatewayClientError(
                (
                    body["message"]
                    if response.status_code == 429 and isinstance(body, dict)
                    else f"GET {path} failed: {response.status_code} {response.text}"
                ),
                status_code=response.status_code,
                body=body,
            )
        data = response.json()
        if isinstance(data, dict) and data.get("error") == "NOT_SUPPORTED":
            raise GatewayClientError(
                "NOT_SUPPORTED",
                status_code=response.status_code,
                body=data,
            )
        return data

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float | int | None = None,
    ) -> dict[str, Any]:
        try:
            response = httpx.post(
                f"{self.base_url}{path}",
                json=payload,
                headers=self._headers(),
                timeout=self._http_timeout if timeout is None else timeout,
                trust_env=False,
            )
        except httpx.RequestError as exc:
            raise _transport_error(exc) from exc
        if response.status_code >= 400:
            body: dict[str, Any] | None = None
            try:
                body = response.json()
            except Exception:
                pass
            body = _http_rate_limit_error_body(response, body)
            raise GatewayClientError(
                (
                    body["message"]
                    if response.status_code == 429 and isinstance(body, dict)
                    else f"POST {path} failed: {response.status_code} {response.text}"
                ),
                status_code=response.status_code,
                body=body,
            )
        return response.json()

    def _require_session_id(self) -> str:
        if not self.session_id:
            if self._ssh_host and self._ssh_user:
                # No session configured yet, but SSH credentials to
                # establish one ARE present -- raise with the same
                # _SESSION_NOT_FOUND sentinel _retry_on_session_not_found
                # already looks for (every caller of this method is
                # wrapped with that decorator), so the auto-reconnect
                # path already built for a session that went STALE also
                # covers a session that never existed in the first
                # place. Confirmed live: a real GPT/MCP client hit
                # "GATEWAY_SESSION_ID is required" on git_status against
                # a deployment with valid GATEWAY_SSH_HOST/USERNAME/
                # KEY_PATH already configured -- nothing was ever
                # attempting to use them for a first connection.
                raise GatewayClientError(
                    f"{self._SESSION_NOT_FOUND}: no active session "
                    "(GATEWAY_SESSION_ID not set) -- auto-connecting"
                )
            raise GatewayClientError(
                "GATEWAY_SESSION_ID is required (no session configured and "
                "no GATEWAY_SSH_HOST/GATEWAY_SSH_USER to auto-connect one)"
            )
        return self.session_id

    def health(self, *, timeout: int = 30) -> dict[str, Any]:
        """Read Gateway readiness, with an optional bounded caller deadline."""
        return self._get("/health", timeout=timeout)

    def list_sessions(self) -> dict[str, Any]:
        return self._get("/api/ssh/sessions")

    @_retry_on_session_not_found
    def session_health(self, session_id: str | None = None) -> dict[str, Any]:
        sid = session_id or self._require_session_id()
        return self._get(f"/api/ssh/session/{sid}/health")

    @_retry_on_session_not_found
    def execute_restricted(self, command: str, session_id: str | None = None) -> dict[str, Any]:
        sid = session_id or self._require_session_id()
        safe_command = validate_readonly_command(command)
        return self._post(
            "/api/ssh/execute",
            {
                "session_id": sid,
                "command": safe_command,
                "async_mode": True,
                "redact_output": True,
                "timeout": self.command_timeout,
            },
        )

    @_retry_on_session_not_found
    def execute_project_command(
        self, project: str, command: str, session_id: str | None = None
    ) -> dict[str, Any]:
        sid = session_id or self._require_session_id()
        from app.workspace.registry import get_registry

        info = get_registry().project_info(project)
        cwd = str(info["root"])
        import shlex as _shlex

        argv = _shlex.split(command)
        return self._post(
            "/api/ssh/execute-argv",
            {
                "session_id": sid,
                "argv": argv,
                "cwd": cwd,
                "timeout_s": self.command_timeout,
            },
        )

    @_retry_on_session_not_found
    def execute_raw(
        self,
        command: str,
        redact_path_prefix: str | None = None,
        stdin: str = "",
        submission_key: str | None = None,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Execute a command directly without cd wrapping.

        Unlike execute_project_command, this does NOT prepend ``cd <root>/<project> &&``.
        Use for commands that carry their own working-directory semantics
        (e.g. ``uv --directory <dir>``) or commands that must not contain
        shell metacharacters (``&&`` is blocked by the server metachar gate).

        ``redact_path_prefix``: pass the absolute host project root when
        ``command`` embeds it (e.g. ``--directory <root>`` or a generated
        script's own absolute path) -- this always runs async_mode=True, so
        a caller that only gets a job_id back and polls job_result() later
        would otherwise have that absolute path echoed back verbatim in the
        job's command/stdout/stderr (M8).

        ``stdin``: data to feed the command's stdin (e.g. ``sh`` with a
        multi-line script piped in, avoiding a temp file entirely).
        """
        sid = self._require_session_id()
        payload: dict[str, Any] = {
            "session_id": sid,
            "command": command,
            "async_mode": True,
            "redact_output": True,
            "timeout": timeout_s or self.command_timeout,
        }
        if redact_path_prefix:
            payload["redact_path_prefix"] = redact_path_prefix
        if stdin:
            payload["stdin"] = stdin
        if submission_key:
            payload["submission_key"] = submission_key
        return self._post("/api/ssh/execute", payload)

    @_retry_on_session_not_found
    def execute_argv(
        self,
        argv: list[str],
        stdin: str = "",
        timeout_s: int = 30,
        session_id: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute explicit argv via /api/ssh/execute-argv.

        Uses shlex.join on the Gateway side — no bash -c wrapping.
        """
        sid = session_id or self._require_session_id()
        payload: dict[str, Any] = {
            "session_id": sid,
            "argv": argv,
            "stdin": stdin,
            "timeout_s": timeout_s,
        }
        if cwd:
            payload["cwd"] = cwd
        return self._post(
            "/api/ssh/execute-argv",
            payload,
        )

    @_retry_on_session_not_found
    def execute_diagnostic(
        self,
        argv: list[str],
        timeout_s: int = 5,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded diagnostic argv via /api/ssh/execute-diagnostic.

        Diagnostic-only endpoint: the server re-validates argv against the
        SSOT diagnostic policy (app/diagnostic_policy.py) and caps timeout
        to 1-10s with empty stdin. Callers must validate locally first
        (gateway_execute_diagnostic does); this method only transports.
        """
        sid = session_id or self._require_session_id()
        payload: dict[str, Any] = {
            "session_id": sid,
            "argv": argv,
            "stdin": "",
            "timeout_s": timeout_s,
        }
        return self._post("/api/ssh/execute-diagnostic", payload)

    def execute_script(
        self,
        script: str,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Execute a wrapped script on this client's SSH target without project cwd."""
        return self.execute_argv(
            ["sh"],
            stdin=_script_stdin_wrapper(script),
            timeout_s=timeout_s or self.command_timeout,
        )

    def execute_script_async(
        self,
        script: str,
        submission_key: str | None = None,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Submit a wrapped script to this client's SSH target without project cwd."""
        return self.execute_raw(
            "sh",
            stdin=_script_stdin_wrapper(script),
            submission_key=submission_key,
            timeout_s=timeout_s or self.async_job_timeout,
        )

    @_retry_on_session_not_found
    def execute_project_script(
        self,
        project: str,
        script: str,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Pipe a wrapped bash script to ``sh`` over SSH via stdin.

        Multi-line scripts with shell syntax (if/then, $(), heredocs, &&, ||)
        cannot survive shlex.split() → shlex.join(). The wrapper makes the
        target materialize the script to a /tmp temp file and run ``sh`` on
        it -- piping a bare ``sh`` via stdin is safe for short scripts, but
        any long-running child inherits the channel stdin and can consume
        the shell's un-parsed script tail (see _script_stdin_wrapper).
        This deliberately does NOT write to the project root: that
        directory is read-only in this process (bind-mounted ``:ro`` for the
        MCP container) even though it's writable on the real SSH target --
        an earlier version wrote a temp file under ``<root>/.ai-bridge/tmp``
        locally and always failed with EROFS before the script ever ran.
        """
        cwd: str | None = None
        try:
            from app.workspace.registry import get_registry

            info = get_registry().project_info(project)
            cwd = str(info["root"])
        except Exception:
            raise

        return self.execute_argv(
            ["sh"],
            stdin=_script_stdin_wrapper(script),
            timeout_s=timeout_s or self.command_timeout,
            cwd=cwd,
        )

    @_retry_on_session_not_found
    def execute_project_script_async(
        self,
        project: str,
        script: str,
        submission_key: str | None = None,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Submit a wrapped bash script to ``sh`` over SSH, asynchronously.

        Like execute_project_script, but submits through execute_raw
        (async_mode=True, stdin=<wrapper>) and returns the job_id
        immediately instead of blocking on the full run. See
        execute_project_script's docstring for why this never writes to the
        project root.
        """
        cwd: str | None = None
        try:
            from app.workspace.registry import get_registry

            info = get_registry().project_info(project)
            cwd = str(info["root"])
        except Exception:
            raise

        return self.execute_raw(
            "sh",
            stdin=_script_stdin_wrapper(script),
            redact_path_prefix=cwd,
            submission_key=submission_key,
            timeout_s=timeout_s or self.async_job_timeout,
        )

    @_retry_on_session_not_found
    def apply_patch(
        self,
        project: str,
        patch: str,
        expected_hashes: dict[str, str],
        strip: int = 1,
        dry_run: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply a unified diff patch to project files via Gateway."""
        sid = session_id or self._require_session_id()
        proj = _safe_project(project)
        return self._post(
            f"/api/projects/{proj}/apply-patch",
            {
                "session_id": sid,
                "project": proj,
                "patch": patch,
                "expected_hashes": expected_hashes,
                "strip": strip,
                "dry_run": dry_run,
            },
        )

    def resolve_submission_job(self, submission_key: str) -> str | None:
        """Resolve one exact durable submission key to its accepted job id.

        The Gateway enforces jobs:read ownership and exposes no Redis details.
        A missing claim is a normal historical-migration miss; transport,
        authorization, or backend inconsistency remain hard errors.
        """
        if not submission_key:
            raise GatewayClientError("submission_key is required")
        try:
            result = self._get(
                "/api/jobs/submissions/resolve",
                {"submission_key": submission_key},
            )
        except GatewayClientError as exc:
            detail = (exc.body or {}).get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            if exc.status_code == 404 and code == "SUBMISSION_NOT_FOUND":
                return None
            raise
        job_id = result.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise GatewayClientError("Gateway returned an invalid durable submission binding")
        return job_id.strip()

    def resolve_submission_job_family(self, submission_prefix: str) -> str | None:
        """Resolve one unique retained attempt-family job for recovery.

        Gateway restricts family lookup to the master API key and validates the
        retained durable envelope plus authoritative job state. A typed 404 is
        a normal family miss; authorization, ambiguity, or backend inconsistency
        remains a hard error so the caller cannot silently fall through.
        """
        if not submission_prefix:
            raise GatewayClientError("submission_prefix is required")
        try:
            result = self._get(
                "/api/jobs/submissions/resolve",
                {"submission_key": submission_prefix, "family": "true"},
            )
        except GatewayClientError as exc:
            detail = (exc.body or {}).get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            if exc.status_code == 404 and code == "SUBMISSION_NOT_FOUND":
                return None
            raise
        job_id = result.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise GatewayClientError("Gateway returned an invalid durable submission binding")
        return job_id.strip()

    def job_status(self, job_id: str) -> dict[str, Any]:
        return self._get(f"/api/jobs/{job_id}/status")

    def job_result(self, job_id: str, redact_output: bool = True) -> dict[str, Any]:
        return self._get(
            f"/api/jobs/{job_id}/result",
            {"redact_output": str(redact_output).lower()},
        )

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """Request cancellation of a gateway background job."""
        return self._post(f"/api/jobs/{job_id}/cancel", {})

    def wait_job(self, job_id: str, timeout_sec: int | None = None) -> dict[str, Any]:
        """Wait for job completion using long-poll, falling back to polling.

        Falls back to polling on NOT_SUPPORTED (multi-worker) or 404 (old gateway).
        No fallback on PERMISSION_DENIED, JOB_NOT_FOUND, or other real errors.

        A job that outlives the wait window (e.g. a full test suite run
        taking longer than MCP_GATEWAY_JOB_TIMEOUT) does NOT fail server-side
        -- the gateway's own /wait endpoint returns {"wait_timed_out": True}
        while the job keeps running in the background, retrievable later via
        job_status()/job_result(). Silently `return`ing that dict as if it
        were the finished job's result (the old behavior) fed a bare
        {"job_id", "status": "running", "wait_timed_out": True} -- with no
        exit_code/stdout -- into callers that assumed a completed job shape,
        which read the missing exit_code as -1 and reported a fabricated
        "exit code -1" failure instead of "still running, check back with
        this job_id". Raise a structured, job_id-bearing error instead so
        callers (run_tool()'s GatewayClientError handling) can surface the
        job_id for the caller to actually poll, per _classify_gateway_error's
        WAIT_TIMEOUT handling.
        """
        effective_timeout = timeout_sec or self.job_timeout
        http_timeout = effective_timeout + 5

        def _wait_timeout_error() -> GatewayClientError:
            return GatewayClientError(
                f"Job {job_id} did not finish before timeout",
                body={"job_id": job_id, "status": "running", "wait_timed_out": True},
            )

        try:
            result = self._get(
                f"/api/jobs/{job_id}/wait",
                params={"timeout": effective_timeout},
                timeout=http_timeout,
            )
            if result.get("wait_timed_out"):
                raise _wait_timeout_error()
            return result
        except GatewayClientError as exc:
            if exc.body and exc.body.get("wait_timed_out"):
                raise

            should_fallback = False
            if exc.status_code == 404:
                should_fallback = True
            elif exc.body and exc.body.get("error") == "NOT_SUPPORTED":
                should_fallback = True
            elif exc.status_code == 200 and exc.body and exc.body.get("error") == "NOT_SUPPORTED":
                should_fallback = True

            if not should_fallback:
                raise

        # Polling fallback
        deadline = time.time() + effective_timeout
        while time.time() < deadline:
            status = self.job_status(job_id)
            # Match the server's terminal set, including locally interrupted
            # jobs whose remote termination is unproven. Preserve ambiguity
            # rather than converting it into a misleading wait timeout.
            if status.get("status") in {"completed", "failed", "cancelled", "ambiguous"}:
                result = self.job_result(job_id)
                if "execution_duration_ms" not in result and result.get("duration") is not None:
                    result["execution_duration_ms"] = int(result["duration"] * 1000)
                return result
            time.sleep(1)
        raise _wait_timeout_error()

    @_retry_on_session_not_found
    def read_file(self, path: str, session_id: str | None = None) -> dict[str, Any]:
        sid = session_id or self._require_session_id()
        return self._post("/api/file/read", {"session_id": sid, "path": path})

    @_retry_on_session_not_found
    def write_file(
        self,
        path: str,
        content: str,
        session_id: str | None = None,
        mode: str = "overwrite",
    ) -> dict[str, Any]:
        sid = session_id or self._require_session_id()
        return self._post(
            "/api/file/write",
            {
                "session_id": sid,
                "path": path,
                "content": content,
                "mode": mode,
            },
        )

    def repo_status(
        self, session_id: str | None = None, project: str | None = None
    ) -> dict[str, Any]:
        commands = {
            "status": "git status --short",
            "recent_commits": "git log --oneline -10",
            "tags": "git tag --list --sort=-creatordate",
        }
        output: dict[str, Any] = {}
        for name, command in commands.items():
            if project:
                result = self.execute_project_command(project, command, session_id=session_id)
            else:
                job = self.execute_restricted(command, session_id=session_id)
                result = self.wait_job(job["job_id"])
            if name == "tags" and isinstance(result, dict):
                stdout = result.get("stdout") or result.get("output") or ""
                lines = stdout.strip().split("\n")[:10]
                result["stdout"] = "\n".join(lines)
            output[name] = result
        all_failed = all(
            isinstance(r, dict) and r.get("exit_code", -1) != 0 for r in output.values()
        )
        if all_failed:
            output["ok"] = False
        return output


class GatewayClientSessionPool:
    """Bind mutable GatewayClient state to server-side MCP lifecycles.

    Active SDK ``ServerSession`` objects never share a mutable ``GatewayClient``.
    Authenticated transports may, however, return an owned logical SSH client to
    a bounded idle pool after their lifecycle ends. A later transport carrying
    the same opaque reuse key can borrow that idle client instead of destroying
    and recreating its gateway SID on every short-lived MCP transport.

    The reuse key is supplied by ``server.py`` from authenticated request context;
    this class never derives identity from client-supplied headers. Callers that
    provide no reuse key retain the historical destroy-on-teardown behavior.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: weakref.WeakKeyDictionary[
            Any, tuple[GatewayClient, GatewayClient, Any | None, str | None]
        ] = weakref.WeakKeyDictionary()
        self._idle: list[tuple[GatewayClient, GatewayClient, str]] = []
        try:
            idle_limit = int(os.environ.get("MCP_GATEWAY_REUSABLE_SESSION_IDLE_LIMIT", "4"))
        except ValueError:
            idle_limit = 4
        self._idle_limit = max(0, idle_limit)

    def get(
        self,
        base: Any,
        mcp_session: Any,
        lifecycle_owner: Any | None = None,
        reuse_key: str | None = None,
    ) -> Any:
        if not isinstance(base, GatewayClient):
            # Tests and embedding applications deliberately replace the server
            # facade client with a stub/mock. Preserve that exact object rather
            # than attempting to clone an unknown implementation.
            return base

        with self._lock:
            existing = self._clients.get(mcp_session)
            if existing is not None:
                if existing[0] is base:
                    return existing[1]
                # Different base for the same mcp_session key.  The old scoped
                # client may own a live gateway session.  Silently overwriting
                # it would orphan that session — no pool entry and no lifecycle
                # owner reference remain to release it.  Fail closed: all
                # production call sites pass a process-singleton base, so a
                # changed identity is a programming error.
                raise RuntimeError(
                    "GatewayClientSessionPool: base identity changed for"
                    f" existing mcp_session {mcp_session!r}; the previous"
                    " scoped client may own a live gateway session and"
                    " cannot be safely replaced without explicit lifecycle"
                    " teardown"
                )

            scoped: GatewayClient | None = None
            if reuse_key:
                for index in range(len(self._idle) - 1, -1, -1):
                    idle_base, idle_client, idle_key = self._idle[index]
                    if idle_base is base and idle_key == reuse_key:
                        self._idle.pop(index)
                        scoped = idle_client
                        break

            if scoped is None:
                scoped = base.fork_session()
                if reuse_key:
                    # Authenticated reusable transports must never concurrently
                    # borrow the process-global seed SID. With no idle owned
                    # client available, force this scoped client through the
                    # existing credential-backed auto-connect path instead.
                    # Keep fork_session()'s finite ephemeral idle timeout: an MCP
                    # transport that the client abandons without DELETE must not
                    # retain a gateway SID forever. A later tool call can safely
                    # auto-reconnect after the gateway reaps that idle SID.
                    scoped.session_id = ""
            self._clients[mcp_session] = (
                base,
                scoped,
                lifecycle_owner,
                reuse_key,
            )
            return scoped

    def owned_clients_for_owner(self, lifecycle_owner: Any) -> tuple[GatewayClient, ...]:
        """Snapshot currently owned active clients for one lifecycle.

        The snapshot is local-only and is taken under the pool lock. Network I/O
        belongs to the caller after the lock is released. Borrowed seed SIDs are
        excluded because this lifecycle does not own them.
        """
        with self._lock:
            return tuple(
                entry[1]
                for entry in self._clients.values()
                if entry[2] is lifecycle_owner
                and entry[1]._release_managed
                and entry[1]._owns_session
                and bool(entry[1].session_id)
                and not entry[1]._released
            )

    def detach_owner(self, lifecycle_owner: Any) -> list[tuple[GatewayClient, CleanupTargets]]:
        """Detach one lifecycle without forcing reusable logical SIDs closed.

        A reusable client is inserted into the idle pool only after its active
        lifecycle is detached, so parallel MCP transports cannot borrow the same
        mutable client. Clients with retired-SID cleanup debt are never reused.

        Returns cleanup targets for non-reusable clients and bounded-pool
        eviction. Network I/O remains outside the pool lock.
        """
        detached: list[tuple[GatewayClient, CleanupTargets]] = []
        with self._lock:
            for mcp_session, entry in list(self._clients.items()):
                if entry[2] is lifecycle_owner:
                    self._clients.pop(mcp_session, None)
                    scoped = entry[1]
                    reuse_key = entry[3]
                    reusable = bool(
                        reuse_key
                        and self._idle_limit > 0
                        and scoped._owns_session
                        and scoped.session_id
                        and not scoped._retired
                        and not scoped._released
                    )
                    if reusable and reuse_key is not None:
                        self._idle.append((entry[0], scoped, reuse_key))
                    else:
                        targets = scoped.prepare_release()
                        if targets.all_sids:
                            detached.append((scoped, targets))

            while len(self._idle) > self._idle_limit:
                _base, evicted, _key = self._idle.pop(0)
                targets = evicted.prepare_release()
                if targets.all_sids:
                    detached.append((evicted, targets))
        return detached

    def drain_idle(self) -> list[tuple[GatewayClient, CleanupTargets]]:
        """Detach all reusable idle clients for process shutdown/tests."""
        detached: list[tuple[GatewayClient, CleanupTargets]] = []
        with self._lock:
            idle, self._idle = self._idle, []
            for _base, scoped, _key in idle:
                targets = scoped.prepare_release()
                if targets.all_sids:
                    detached.append((scoped, targets))
        return detached

    def release_owner(self, lifecycle_owner: Any) -> int:
        """Synchronously release all non-reusable clients for one lifespan."""
        detached = self.detach_owner(lifecycle_owner)
        for scoped, targets in detached:
            for sid in targets.all_sids:
                try:
                    scoped._post(
                        "/api/ssh/disconnect",
                        {"session_id": sid},
                        timeout=scoped._release_http_timeout,
                    )
                except Exception:
                    pass
        return len(detached)
