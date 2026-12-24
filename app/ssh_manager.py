"""SSH session management using Paramiko."""

import asyncio
import builtins
import hashlib
import io
import ipaddress
import logging
import socket
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

import paramiko
from paramiko.ssh_exception import (
    AuthenticationException,
    NoValidConnectionsError,
    SSHException,
)

from app.circuit_breaker import CircuitBreakerRegistry
from app.config import settings
from app.known_hosts import HostKeyStore, KnownHostsPolicy, NullHostKeyStore
from app.security import SecretManager
from app.ssh_pool import ConnectionPool

# Lazy Import To Avoid Circular Dependency


class CommandResult(TypedDict):
    stdout: str
    stderr: str
    exit_code: int
    duration: float


_emit_event_fn: Callable[..., Any] | None = None


def _emit(event: str, **kw: Any) -> None:
    global _emit_event_fn
    fn = _emit_event_fn
    if fn is None:
        from app.event_hook_emitter import emit_event as _emit_event_fn

        fn = _emit_event_fn
    assert fn is not None
    task = asyncio.ensure_future(fn(event, **kw))

    def _on_emit_done(t: asyncio.Task) -> None:
        exc = t.exception()
        if exc:
            logger.error("_emit failed: %s", exc)

    task.add_done_callback(_on_emit_done)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------


class SSHManagerError(Exception):
    """Base exception for SSH manager errors."""

    pass


class ConnectionError(SSHManagerError):
    """Failed to establish SSH connection."""

    pass


class AuthenticationError(SSHManagerError):
    """SSH authentication failed."""

    pass


class SessionNotFoundError(SSHManagerError):
    """Session ID not found."""

    pass


class TimeoutError(SSHManagerError):
    """Command execution timed out."""

    pass


class ExecutionError(SSHManagerError):
    """Error during command execution."""

    pass


class SessionLimitError(SSHManagerError):
    """Too many active sessions from a single source IP."""

    pass


def _credential_fingerprint(
    auth_method: str,
    password: str | None,
    private_key: str | None,
    key_passphrase: str | None,
) -> str:
    """One-way hash identifying the presented credential for pool-key use.

    Never reversible, never logged — only used so that the connection
    pool cannot hand out a transport authenticated under one credential
    to a caller presenting a different one for the same host/port/user.
    """
    if auth_method == "password":
        material = "pw:" + (password or "")
    else:
        material = "key:" + (private_key or "") + "\x00" + (key_passphrase or "")
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Session Record
# ---------------------------------------------------------------------------


@dataclass
class SessionRecord:
    """Stores an active SSH session and its metadata.

    Credentials are used only for the initial connection and are not stored.
    Reconnect requires credentials to be provided again by the caller.
    ``credential_fingerprint`` is a one-way SHA-256 hash (see
    ``_credential_fingerprint``), not the credential itself — kept only so
    the pool-release path can rebuild the same pool key used at acquire time.
    """

    session_id: str
    client: paramiko.SSHClient
    host: str
    port: int
    username: str
    connected_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    reconnect_count: int = 0
    last_reconnect_reason: str | None = None
    owner_type: str = "master"
    owner_name: str | None = None
    owner_token_fingerprint: str | None = None
    source_ip: str | None = None
    auth_method: str = "password"
    credential_fingerprint: str = ""
    destination_ip: str | None = None
    tenant_labels: tuple[str, ...] = ()
    effective_idle_timeout: int = 0
    ephemeral: bool = False
    active_operations: int = 0

    def touch(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = time.time()

    @property
    def idle_time(self) -> float:
        """Seconds since last activity."""
        return time.time() - self.last_activity

    def is_connected(self) -> bool:
        """Check if the SSH connection is still active."""
        try:
            transport = self.client.get_transport()
            return transport is not None and transport.is_active()
        except Exception:
            return False


# ---------------------------------------------------------------------------
# SSH Session Manager
# ---------------------------------------------------------------------------


class SSHSessionManager:
    """Manages multiple SSH sessions with automatic cleanup."""

    def __init__(
        self,
        session_timeout: int = 300,
        cleanup_interval: int = 60,
        host_key_store: HostKeyStore | None = None,
        circuit_breakers: CircuitBreakerRegistry | None = None,
        connection_pool_size: int = 0,
        connection_pool_ttl_seconds: int = 60,
    ) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self._lock = asyncio.Lock()
        self._pending_sessions_by_ip: dict[str, int] = {}
        self._session_timeout = session_timeout
        self._cleanup_interval = cleanup_interval
        self._cleanup_task: asyncio.Task | None = None
        self._strict_host_key = settings.ssh_strict_host_key_checking
        self._host_key_store = host_key_store or NullHostKeyStore()
        self._circuit_breakers = circuit_breakers
        self._pool = (
            ConnectionPool(max_size=connection_pool_size, ttl_seconds=connection_pool_ttl_seconds)
            if connection_pool_size > 0
            else None
        )
        try:
            self._secret_manager = (
                SecretManager(settings.encryption_key) if settings.encryption_key else None
            )
        except Exception:
            self._secret_manager = None
        if self._secret_manager is None:
            logger.warning(
                "No Encryption Key Configured — SSH Credentials Stored In Plaintext In Memory"
            )
            self._secret_manager = None

    async def start_cleanup_task(self) -> None:
        """Start the background cleanup coroutine."""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            logger.info("Session Cleanup Task Started")

    async def stop_cleanup_task(self) -> None:
        """Stop the background cleanup coroutine."""
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            logger.info("Session Cleanup Task Stopped")

    async def _cleanup_loop(self) -> None:
        """Periodically remove stale sessions."""
        while True:
            try:
                await asyncio.sleep(self._cleanup_interval)
                await self.cleanup_stale_sessions()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Cleanup loop error: %s", exc)

    async def cleanup_stale_sessions(self) -> int:
        """Close sessions that have been idle longer than timeout. Returns count of closed."""
        stale: list[SessionRecord] = []
        now = time.time()

        async with self._lock:
            for sid, record in list(self._sessions.items()):
                limit = min(
                    record.effective_idle_timeout or self._session_timeout,
                    self._session_timeout,
                )
                if getattr(record, "active_operations", 0) == 0 and now - record.last_activity > limit:
                    del self._sessions[sid]
                    stale.append(record)

        for record in stale:
            logger.info(
                "Closing stale session %s (idle %.0fs)", record.session_id, record.idle_time
            )
            try:
                record.client.close()
            except Exception as exc:
                logger.warning("Error closing stale session %s: %s", record.session_id, exc)

        return len(stale)

    async def close_all(self) -> None:
        """Close all active sessions."""
        async with self._lock:
            ids = list(self._sessions.keys())
        for sid in ids:
            try:
                await self.disconnect(sid)
            except Exception as exc:
                logger.error("Error closing session %s: %s", sid, exc)

    def _get_host_key_policy(self, port: int = 22):
        """Return host key policy based on configuration.

        When a host key store is configured, use KnownHostsPolicy
        (checks store, rejects unknown/changed). When no store is
        configured, use RejectPolicy if strict, AutoAddPolicy otherwise.
        """
        if not isinstance(self._host_key_store, NullHostKeyStore):
            return KnownHostsPolicy(self._host_key_store, port=port)
        if self._strict_host_key:
            return paramiko.RejectPolicy()
        return paramiko.AutoAddPolicy()

    def _encrypt_cred(self, value: str | None) -> str | None:
        if value is None or self._secret_manager is None:
            return value
        return self._secret_manager.encrypt(value)

    def _decrypt_cred(self, value: str | None) -> str | None:
        if value is None or self._secret_manager is None:
            return value
        return self._secret_manager.decrypt(value)

    # ------------------------------------------------------------------
    # Create Session
    # ------------------------------------------------------------------

    async def find_reusable_session(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        key_passphrase: str | None = None,
        owner_type: str,
        owner_token_fingerprint: str | None,
        source_ip: str | None,
        validated_ips: tuple[str, ...] | list[str] | None = None,
    ) -> SessionRecord | None:
        """Return a live session only for an exact caller/target/credential match.

        This is intentionally stricter than session visibility.  In particular,
        master/admin callers must never adopt an arbitrary visible session after a
        process restart.  The presented credential is compared only through the
        same one-way fingerprint used by the connection pool.
        """
        if not owner_token_fingerprint or not source_ip or not validated_ips:
            return None

        validated_destinations = {str(ipaddress.ip_address(ip)) for ip in validated_ips}
        auth_method = "password" if password is not None else "key"
        credential_fingerprint = _credential_fingerprint(
            auth_method, password, private_key, key_passphrase
        )
        async with self._lock:
            for record in self._sessions.values():
                if (
                    record.owner_type != owner_type
                    or record.owner_token_fingerprint != owner_token_fingerprint
                    or record.source_ip != source_ip
                    or record.host != host
                    or record.port != port
                    or record.username != username
                    or record.auth_method != auth_method
                    or record.credential_fingerprint != credential_fingerprint
                    or record.destination_ip not in validated_destinations
                ):
                    continue
                if not record.is_connected():
                    continue
                record.touch()
                return record
        return None

    async def create_session(
        self,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        key_passphrase: str | None = None,
        owner_type: str = "master",
        owner_name: str | None = None,
        owner_token_fingerprint: str | None = None,
        source_ip: str | None = None,
        tenant_labels: tuple[str, ...] = (),
        session_id: str | None = None,
        pinned_ip: str | None = None,
        ephemeral: bool = False,
        idle_timeout_seconds: int | None = None,
        privileged_capacity: bool = False,
    ) -> str:
        """Create a new SSH session with race-free per-IP admission."""
        if idle_timeout_seconds is not None:
            effective_idle_timeout = min(idle_timeout_seconds, self._session_timeout)
        else:
            effective_idle_timeout = self._session_timeout

        reserved_source_ip: str | None = None
        reaped_records: list[SessionRecord] = []
        session_limit = settings.max_sessions_per_ip
        if (
            privileged_capacity
            and settings.api_auth_enabled
            and owner_type == "master"
            and settings.master_max_sessions_per_ip > 0
        ):
            session_limit = settings.master_max_sessions_per_ip

        if source_ip and session_limit > 0:
            async with self._lock:
                # Admission-time reap: remove expired sessions before 429 check
                if source_ip:
                    now = time.time()
                    for sid, record in list(self._sessions.items()):
                        if record.source_ip != source_ip:
                            continue
                        limit = min(
                            record.effective_idle_timeout or self._session_timeout,
                            self._session_timeout,
                        )
                        if getattr(record, "active_operations", 0) == 0 and now - record.last_activity > limit:
                            del self._sessions[sid]
                            reaped_records.append(record)

                active = sum(
                    1 for record in self._sessions.values() if record.source_ip == source_ip
                )
                pending = self._pending_sessions_by_ip.get(source_ip, 0)
                if active + pending >= session_limit:
                    raise SessionLimitError(
                        f"Too many active sessions from {source_ip} "
                        f"(limit {session_limit})"
                    )
                self._pending_sessions_by_ip[source_ip] = pending + 1
                reserved_source_ip = source_ip

            # Network close outside lock
            for record in reaped_records:
                logger.info(
                    "Admission-reaped stale session %s (idle %.0fs, limit %ds)",
                    record.session_id,
                    record.idle_time,
                    record.effective_idle_timeout or self._session_timeout,
                )
                try:
                    record.client.close()
                except Exception as exc:
                    logger.warning("Error closing reaped session %s: %s", record.session_id, exc)

        try:
            return await self._create_session_unreserved(
                host=host,
                port=port,
                username=username,
                password=password,
                private_key=private_key,
                key_passphrase=key_passphrase,
                owner_type=owner_type,
                owner_name=owner_name,
                owner_token_fingerprint=owner_token_fingerprint,
                source_ip=source_ip,
                tenant_labels=tenant_labels,
                session_id=session_id,
                pinned_ip=pinned_ip,
                effective_idle_timeout=effective_idle_timeout,
                ephemeral=ephemeral,
            )
        finally:
            if reserved_source_ip is not None:
                async with self._lock:
                    pending = self._pending_sessions_by_ip.get(reserved_source_ip, 0)
                    if pending <= 1:
                        self._pending_sessions_by_ip.pop(reserved_source_ip, None)
                    else:
                        self._pending_sessions_by_ip[reserved_source_ip] = pending - 1

    async def _create_session_unreserved(
        self,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        key_passphrase: str | None = None,
        owner_type: str = "master",
        owner_name: str | None = None,
        owner_token_fingerprint: str | None = None,
        source_ip: str | None = None,
        tenant_labels: tuple[str, ...] = (),
        session_id: str | None = None,
        pinned_ip: str | None = None,
        effective_idle_timeout: int = 0,
        ephemeral: bool = False,
    ) -> str:
        """Create a new SSH session after admission has been reserved.

        When a connection pool is enabled, an idle transport matching
        (host, port, username, auth_method, credential_fingerprint) is
        reused instead of paying a fresh TCP handshake. The credential
        fingerprint is a one-way hash of the presented password/key —
        never stored or logged in reversible form — so a pool hit only
        ever hands out a transport to a caller who has *already proven*
        they know that exact credential; a different (or wrong)
        password/key naturally misses the pool and goes through the
        normal paramiko auth handshake below.
        The optional ``session_id`` is used by the pre-warm endpoint so
        the caller can learn the id before the background connection
        finishes.

        ``pinned_ip``, when given, must be an IP address the caller has
        already validated (e.g. via security.validate_target_host) against
        the allowed/denied CIDR policy. We dial that exact IP via a raw
        socket and hand it to paramiko as ``sock=`` instead of letting
        paramiko resolve ``host`` itself — otherwise the CIDR check and the
        actual TCP connect are two separate DNS lookups moments apart, and
        an attacker controlling DNS for the target hostname (low-TTL
        record) can return an allowed IP for the first lookup and an
        internal/metadata IP for the second, bypassing the policy entirely
        (DNS rebinding). ``hostname=host`` is still passed to paramiko
        unchanged so host-key policy/known-hosts lookups keep working by
        the name the caller and operator actually recognize.
        """
        auth_method = "password" if password is not None else "key"
        credential_fingerprint = _credential_fingerprint(auth_method, password, private_key, key_passphrase)
        destination_ip = str(ipaddress.ip_address(pinned_ip)) if pinned_ip is not None else None
        pool_key = (
            host,
            port,
            username,
            auth_method,
            credential_fingerprint,
            destination_ip,
        )

        pooled_client = None
        if self._pool is not None and destination_ip is not None:
            pooled_client = await self._pool.acquire(pool_key)

        breaker = None
        if self._circuit_breakers is not None and pooled_client is None:
            breaker = await self._circuit_breakers.get_breaker(host)
            if not await breaker.can_execute():
                raise ConnectionError(
                    f"Circuit breaker open for {host} — too many recent connection "
                    "failures, refusing to attempt connection"
                )

        if pooled_client is not None:
            client = pooled_client
            logger.info(
                "Reused pooled SSH connection for %s@%s:%d", username, host, port
            )
            # Transport already exists; refresh window size is harmless no-op
            # but keep the same post-connect setup the fresh path applies.
        else:
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(self._get_host_key_policy(port=port))

            pkey = None
            if private_key:
                pkey = await self._load_private_key(private_key, key_passphrase)

            def _connect() -> None:
                sock = None
                if destination_ip is not None:
                    # Dial the pre-validated IP directly — see pinned_ip
                    # docstring above for why this must not re-resolve host.
                    sock = socket.create_connection((destination_ip, port), timeout=30)
                    actual_peer_ip = str(ipaddress.ip_address(str(sock.getpeername()[0])))
                    if actual_peer_ip != destination_ip:
                        sock.close()
                        raise OSError("Connected SSH peer did not match pinned destination")
                client.connect(
                    hostname=host,
                    port=port,
                    username=username,
                    password=password,
                    pkey=pkey,
                    sock=sock,
                    timeout=30,
                    banner_timeout=30,
                    auth_timeout=30,
                    look_for_keys=False,
                )

            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    _connect,
                )
            except AuthenticationException as exc:
                # Host is reachable, credentials are wrong — not a circuit-breaker
                # failure signal (would otherwise let repeated bad passwords
                # deny service to legitimate connections against a healthy host).
                client.close()
                raise AuthenticationError(
                    f"Authentication failed for {username}@{host}: {exc}"
                ) from exc
            except (NoValidConnectionsError, SSHException, OSError) as exc:
                if breaker is not None:
                    await breaker.record_failure()
                client.close()
                raise ConnectionError(f"Could not connect to {host}:{port}: {exc}") from exc

            if breaker is not None:
                await breaker.record_success()

            # Увеличить размер окна ssh для потоковой передачи
            transport = client.get_transport()
            if transport:
                transport.window_size = 2**20
                transport.packetizer.REKEY_BYTES = 2**30
                transport.packetizer.REKEY_PACKETS = 2**30

        resolved_id = session_id or str(uuid.uuid4())
        record = SessionRecord(
            session_id=resolved_id,
            client=client,
            host=host,
            port=port,
            username=username,
            owner_type=owner_type,
            owner_name=owner_name,
            owner_token_fingerprint=owner_token_fingerprint,
            source_ip=source_ip,
            auth_method=auth_method,
            credential_fingerprint=credential_fingerprint,
            destination_ip=destination_ip,
            tenant_labels=tuple(tenant_labels or ()),
            effective_idle_timeout=effective_idle_timeout,
            ephemeral=ephemeral,
        )

        async with self._lock:
            self._sessions[resolved_id] = record

        logger.info("SSH session %s created for %s@%s:%d", resolved_id, username, host, port)
        _emit(
            "session.connected",
            session_id=resolved_id,
            host=host,
            port=port,
            username=username,
        )
        return resolved_id

    async def reconnect(self, session_id: str) -> bool:
        """Reconnect a disconnected session.

        Credentials are not stored on SessionRecord, so reconnect requires
        fresh credentials via create_session().  In-memory reconnect is
        no longer supported as part of credential hygiene.

        Returns True if the session is already connected.
        """
        async with self._lock:
            record = self._sessions.get(session_id)
        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")

        if record.is_connected():
            return True

        logger.warning(
            "Session %s (%s@%s:%d) is disconnected. Credentials are not "
            "stored — call create_session() again with fresh credentials.",
            session_id,
            record.username,
            record.host,
            record.port,
        )
        return False

    async def _load_private_key(
        self, key_data: str, passphrase: str | None = None
    ) -> paramiko.PKey:
        """Load a private key from string data (never touches disk)."""
        key_file = io.StringIO(key_data)
        errors: list[str] = []

        for key_class in (
            paramiko.Ed25519Key,
            paramiko.RSAKey,
            paramiko.ECDSAKey,
        ):
            key_file.seek(0)
            try:
                return key_class.from_private_key(key_file, password=passphrase or None)
            except SSHException as exc:
                errors.append(f"{key_class.__name__}: {exc}")
                continue

        raise AuthenticationError(f"Could not parse private key. Tried: {'; '.join(errors)}")

    # ------------------------------------------------------------------
    # Execute
    # ------------------------------------------------------------------

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise builtins.TimeoutError
        return remaining

    async def _drain_command_streams(
        self,
        loop: asyncio.AbstractEventLoop,
        stdout,
        stderr,
        *,
        deadline: float,
    ) -> tuple[bytes, bytes, int]:
        """Drain stdout/stderr concurrently under one absolute deadline."""
        channel = stdout.channel
        try:
            out_future = loop.run_in_executor(None, stdout.read)
            err_future = loop.run_in_executor(None, stderr.read)
            out_data, err_data = await asyncio.wait_for(
                asyncio.gather(out_future, err_future),
                timeout=self._remaining_timeout(deadline),
            )
            exit_code = await asyncio.wait_for(
                loop.run_in_executor(None, channel.recv_exit_status),
                timeout=self._remaining_timeout(deadline),
            )
            return out_data, err_data, exit_code
        except builtins.TimeoutError:
            try:
                channel.close()
            except Exception:
                pass
            raise

    async def execute(self, session_id: str, command: str, timeout: int = 30) -> CommandResult:
        """Execute a command and return stdout, stderr, exit_code, duration.

        Auto-reconnects if the SSH connection is broken.
        """
        async with self._lock:
            record = self._sessions.get(session_id)
        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")

        # Auto-reconnect If Needed
        if not record.is_connected():
            logger.warning("Session %s disconnected, attempting auto-reconnect", session_id)
            reconnected = await self.reconnect(session_id)
            if not reconnected:
                raise ConnectionError(
                    f"Session {session_id} is disconnected and reconnection failed"
                )

        record.touch()
        host, port, username = record.host, record.port, record.username
        client = record.client
        loop = asyncio.get_running_loop()
        start = time.time()
        deadline = time.monotonic() + timeout

        _emit(
            "command.started",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            command=command,
        )

        record.active_operations += 1
        channel = None
        try:
            stdin, stdout, stderr = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: client.exec_command(
                        command,
                        timeout=max(1.0, self._remaining_timeout(deadline)),
                    ),
                ),
                timeout=self._remaining_timeout(deadline),
            )
            channel = stdout.channel
            # Close Stdin Immediately Since We Don't Need It
            stdin.channel.shutdown_write()
            out_data, err_data, exit_code = await self._drain_command_streams(
                loop, stdout, stderr, deadline=deadline
            )
        except builtins.TimeoutError:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass
            raise TimeoutError(f"Command timed out after {timeout}s: {command}") from None
        except SSHException as exc:
            # Try To Reconnect On SSH Errors
            logger.warning("SSH error during execution for session %s: %s", session_id, exc)
            raise ExecutionError(f"SSH error during execution: {exc}") from exc
        except Exception as exc:
            raise ExecutionError(f"Execution error: {exc}") from exc
        finally:
            record.active_operations = max(0, record.active_operations - 1)
            record.touch()

        duration = time.time() - start

        out_text = out_data.decode("utf-8", errors="replace")
        err_text = err_data.decode("utf-8", errors="replace")

        _emit(
            "command.completed" if exit_code == 0 else "command.failed",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            command=command,
            exit_code=exit_code,
            duration=duration,
            stdout=out_text,
            stderr=err_text,
        )

        return {
            "stdout": out_text,
            "stderr": err_text,
            "exit_code": exit_code,
            "duration": round(duration, 3),
        }

    async def execute_argv(
        self,
        session_id: str,
        command_str: str,
        stdin_data: bytes,
        timeout: int = 30,
    ) -> CommandResult:
        """Execute a pre-serialized command with optional stdin data.

        Unlike execute(), this method writes stdin_data to the channel before
        shutting down write, then reads stdout/stderr concurrently.
        """
        async with self._lock:
            record = self._sessions.get(session_id)
        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")

        if not record.is_connected():
            logger.warning("Session %s disconnected, attempting auto-reconnect", session_id)
            reconnected = await self.reconnect(session_id)
            if not reconnected:
                raise ConnectionError(
                    f"Session {session_id} is disconnected and reconnection failed"
                )

        record.touch()
        host, port, username = record.host, record.port, record.username
        client = record.client
        loop = asyncio.get_running_loop()
        start = time.time()
        deadline = time.monotonic() + timeout

        _emit(
            "command.started",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            command=command_str,
        )

        record.active_operations += 1
        channel = None
        try:
            stdin, stdout, stderr = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: client.exec_command(
                        command_str,
                        timeout=max(1.0, self._remaining_timeout(deadline)),
                    ),
                ),
                timeout=self._remaining_timeout(deadline),
            )
            channel = stdout.channel

            # Write stdin data if any, then shutdown write. The write shares
            # the same absolute deadline as command start and output drain.
            if stdin_data:
                await asyncio.wait_for(
                    loop.run_in_executor(None, stdin.write, stdin_data),
                    timeout=self._remaining_timeout(deadline),
                )
            # Paramiko shutdown_write may block on channel backpressure.
            # execute_argv is an ASGI coroutine: never block the event loop.
            await asyncio.wait_for(
                loop.run_in_executor(None, stdin.channel.shutdown_write),
                timeout=self._remaining_timeout(deadline),
            )

            out_data, err_data, exit_code = await self._drain_command_streams(
                loop, stdout, stderr, deadline=deadline
            )
        except asyncio.CancelledError:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass
            raise
        except builtins.TimeoutError:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass
            raise TimeoutError(
                f"Command timed out after {timeout}s: {command_str}"
            ) from None
        except SSHException as exc:
            logger.warning(
                "SSH error during execution for session %s: %s", session_id, exc
            )
            raise ExecutionError(f"SSH error during execution: {exc}") from exc
        except Exception as exc:
            raise ExecutionError(f"Execution error: {exc}") from exc
        finally:
            record.active_operations = max(0, record.active_operations - 1)
            record.touch()

        duration = time.time() - start

        out_text = out_data.decode("utf-8", errors="replace")
        err_text = err_data.decode("utf-8", errors="replace")

        _emit(
            "command.completed" if exit_code == 0 else "command.failed",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            command=command_str,
            exit_code=exit_code,
            duration=duration,
            stdout=out_text,
            stderr=err_text,
        )

        return {
            "stdout": out_text,
            "stderr": err_text,
            "exit_code": exit_code,
            "duration": round(duration, 3),
        }

    # ------------------------------------------------------------------
    # Streaming Execute (websocket)
    # ------------------------------------------------------------------

    async def execute_stream(
        self,
        session_id: str,
        command: str,
        timeout: int = 600,
        cancel_event: asyncio.Event | None = None,
        stdin_data: bytes = b"",
    ):
        """Execute a command and yield (type, data) tuples for WebSocket streaming.

        If cancel_event is provided and set, closes the channel and stops streaming.
        ``stdin_data``, if given, is written to the command's stdin before
        shutting down the write side -- mirrors execute_argv()'s stdin
        support so async job execution (which streams through this method)
        can run a multi-line script piped via stdin instead of needing it
        materialized as a file first.
        """
        async with self._lock:
            record = self._sessions.get(session_id)
        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")

        record.touch()
        host, port, username = record.host, record.port, record.username
        client = record.client
        loop = asyncio.get_event_loop()

        _emit(
            "command.started",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            command=command,
        )

        record.active_operations += 1
        out_channel = None
        # The executor thread cannot be canceled once Paramiko started
        # exec_command(). Record the channel under a lock so cancellation
        # before the await returns still closes a late-opened remote channel.
        exec_lock = threading.Lock()
        exec_cancelled = False
        issued_channel = None

        def _start_command():
            nonlocal issued_channel
            streams = client.exec_command(command)
            with exec_lock:
                issued_channel = streams[1].channel
                close_late_channel = exec_cancelled
            if close_late_channel:
                try:
                    issued_channel.close()
                except Exception:
                    pass
            return streams

        try:
            stdin, stdout, stderr = await loop.run_in_executor(
                None, _start_command,
            )
            out_channel = stdout.channel
            err_channel = stderr.channel
            deadline = time.monotonic() + timeout

            # Paramiko write/shutdown can wait on SSH channel backpressure.
            # Never perform them on the sole ASGI event-loop thread: even
            # /health would be unable to answer until the remote peer drains.
            def _send_stdin():
                if stdin_data:
                    stdin.write(stdin_data)
                stdin.channel.shutdown_write()

            try:
                await asyncio.wait_for(
                    loop.run_in_executor(None, _send_stdin),
                    timeout=max(0.001, deadline - time.monotonic()),
                )
            except builtins.TimeoutError:
                out_channel.close()
                raise TimeoutError(f"Command execution timed out after {timeout}s") from None

            # Stream Output In Chunks
            while not out_channel.exit_status_ready():
                if cancel_event and cancel_event.is_set():
                    out_channel.close()
                    yield ("exit", "-1")
                    return
                if time.monotonic() > deadline:
                    try:
                        out_channel.close()
                    except Exception:
                        pass
                    raise TimeoutError(f"Command execution timed out after {timeout}s")
                record.touch()

                if out_channel.recv_ready():
                    data = out_channel.recv(4096).decode("utf-8", errors="replace")
                    yield ("stdout", data)

                if err_channel.recv_stderr_ready():
                    data = err_channel.recv_stderr(4096).decode("utf-8", errors="replace")
                    yield ("stderr", data)

                await asyncio.sleep(0.05)

            # Drain Remaining Output. A cancel arriving here must still
            # interrupt the stream: the remote process may already have
            # exited, but the caller must not mistake a drained exit for a
            # proven remote stop when cancellation was requested.
            while out_channel.recv_ready():
                if cancel_event and cancel_event.is_set():
                    out_channel.close()
                    yield ("exit", "-1")
                    return
                data = out_channel.recv(4096).decode("utf-8", errors="replace")
                yield ("stdout", data)
            while err_channel.recv_stderr_ready():
                if cancel_event and cancel_event.is_set():
                    out_channel.close()
                    yield ("exit", "-1")
                    return
                data = err_channel.recv_stderr(4096).decode("utf-8", errors="replace")
                yield ("stderr", data)

            # A channel may report exit-status-ready while Paramiko still
            # waits on its synchronization primitives; do not block /health.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out_channel.close()
                raise TimeoutError(f"Command execution timed out after {timeout}s")
            try:
                exit_code = await asyncio.wait_for(
                    loop.run_in_executor(None, out_channel.recv_exit_status),
                    timeout=remaining,
                )
            except builtins.TimeoutError:
                out_channel.close()
                raise TimeoutError(f"Command execution timed out after {timeout}s") from None
            yield ("exit", str(exit_code))

            _emit(
                "command.completed" if exit_code == 0 else "command.failed",
                session_id=session_id,
                host=host,
                port=port,
                username=username,
                command=command,
                exit_code=exit_code,
            )

        except asyncio.CancelledError:
            # A pending run_in_executor() await can be canceled while the
            # remote command is still opening in the executor. The same lock
            # covers both completion orders, without waiting for a stalled
            # Paramiko call or discarding its eventually opened channel.
            with exec_lock:
                exec_cancelled = True
                channel_to_close = issued_channel
            if channel_to_close is not None:
                try:
                    channel_to_close.close()
                except Exception:
                    pass
            raise
        except SSHException as exc:
            _emit(
                "command.failed",
                session_id=session_id,
                host=host,
                port=port,
                username=username,
                command=command,
            )
            yield ("error", str(exc))
        except Exception as exc:
            _emit(
                "command.failed",
                session_id=session_id,
                host=host,
                port=port,
                username=username,
                command=command,
            )
            yield ("error", str(exc))
        finally:
            record.active_operations = max(0, record.active_operations - 1)
            record.touch()

    # ------------------------------------------------------------------
    # PTY Channel
    # ------------------------------------------------------------------

    async def create_pty_channel(self, session_id: str, term: str, rows: int, cols: int):
        async with self._lock:
            record = self._sessions.get(session_id)
        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")
        if not record.is_connected():
            raise ConnectionError(f"Session {session_id} is not connected")
        transport = record.client.get_transport()
        if transport is None:
            raise ConnectionError(f"Session {session_id} has no transport")
        channel = transport.open_session()
        channel.get_pty(term=term, width=cols, height=rows)
        channel.invoke_shell()
        record.touch()
        return channel

    # ------------------------------------------------------------------
    # Disconnect
    # ------------------------------------------------------------------

    async def disconnect(self, session_id: str) -> None:
        """Close an SSH session (or return its transport to the pool)."""
        async with self._lock:
            record = self._sessions.pop(session_id, None)

        if not record:
            raise SessionNotFoundError(f"Session {session_id} not found")

        host, port, username = record.host, record.port, record.username

        try:
            transport = record.client.get_transport()
            alive = transport is not None and transport.is_active()
        except Exception:
            alive = False

        if self._pool is not None and alive and record.destination_ip is not None:
            # Return the idle transport to the pool for reuse instead of
            # tearing down the TCP connection. The actual validated destination
            # is part of the identity so a later DNS answer cannot adopt it.
            pool_key = (
                host,
                port,
                username,
                record.auth_method,
                record.credential_fingerprint,
                record.destination_ip,
            )
            await self._pool.release(pool_key, record.client)
        else:
            try:
                record.client.close()
            except Exception as exc:
                logger.warning("Error closing client for session %s: %s", session_id, exc)

        logger.info("SSH session %s disconnected", session_id)
        _emit(
            "session.disconnected",
            session_id=session_id,
            host=host,
            port=port,
            username=username,
            reason="manual",
        )

    async def close_pool(self) -> None:
        """Close all idle pooled connections (graceful shutdown)."""
        if self._pool is not None:
            await self._pool.close_all()

    @property
    def pool_stats(self) -> dict[str, int] | None:
        """Return connection pool stats, or None when pooling is disabled."""
        if self._pool is None:
            return None
        return self._pool.stats()

    # ------------------------------------------------------------------
    # List Sessions
    # ------------------------------------------------------------------

    async def get_session(self, session_id: str) -> SessionRecord | None:
        """Get a session by ID."""
        async with self._lock:
            return self._sessions.get(session_id)

    async def acquire_operation_lease(self, session_id: str) -> SessionRecord:
        """Pin a session across accepted work that has not entered SSH I/O yet.

        Acquisition shares the session-map lock with both stale reapers, so a
        successful return means the record cannot be concurrently removed for
        idleness before ``active_operations`` is incremented. The lease itself
        is activity caused by a real accepted operation, not a background
        heartbeat.
        """
        async with self._lock:
            record = self._sessions.get(session_id)
            if record is None:
                raise SessionNotFoundError(f"Session {session_id} not found")
            record.active_operations += 1
            record.touch()
            return record

    @staticmethod
    async def release_operation_lease(record: SessionRecord) -> None:
        """Release a lease atomically; the coroutine contains no yield point."""
        record.active_operations = max(0, record.active_operations - 1)
        record.touch()

    async def list_sessions(self) -> list[SessionRecord]:
        """Return list of active session records."""
        async with self._lock:
            return list(self._sessions.values())


# ---------------------------------------------------------------------------
# Standalone Helpers
# ---------------------------------------------------------------------------


async def disconnect_sessions_for_actor_source(
    manager: SSHSessionManager,
    actor_fingerprint: str,
    source_ip: str,
) -> int:
    """Disconnect all sessions matching actor+IP. Returns count."""
    count = 0
    for sid, record in list(manager._sessions.items()):
        if (
            record.owner_token_fingerprint == actor_fingerprint
            and record.source_ip == source_ip
        ):
            try:
                await manager.disconnect(sid)
                count += 1
            except Exception:
                pass
    return count
