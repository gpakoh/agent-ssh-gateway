"""Persistent session storage using PostgreSQL."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy import (
    Sequence as SASequence,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import declarative_base

from app.config import settings as _settings
from app.security import SecretManager

logger = logging.getLogger(__name__)


def _get_secret_manager() -> SecretManager:
    if _settings.encryption_key:
        return SecretManager(_settings.encryption_key)
    raise RuntimeError(
        "PERSISTENT_SESSIONS_ENABLED requires ENCRYPTION_KEY. "
        "Generate one with: "
        'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
    )


Base = declarative_base()


class PersistentSession(Base):
    """Persistent SSH session storage."""

    __tablename__ = "ssh_sessions"

    session_id = Column(String(36), primary_key=True)
    host = Column(String(255), nullable=False)
    port = Column(Integer, default=22)
    username = Column(String(255), nullable=False)
    password_encrypted = Column(Text, nullable=True)
    private_key_encrypted = Column(Text, nullable=True)
    key_passphrase_encrypted = Column(Text, nullable=True)
    connected_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    last_activity = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    expires_at = Column(DateTime(timezone=True), nullable=False)
    is_active = Column(Boolean, default=True)
    reconnect_count = Column(Integer, default=0)
    owner_type = Column(String(32), nullable=False, default="master")
    owner_name = Column(String(255), nullable=True)
    owner_token_fingerprint = Column(String(64), nullable=True)
    source_ip = Column(String(64), nullable=True)
    tenant_labels = Column(JSON, default=list)
    metadata_json = Column(JSON, default=dict)

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "connected_at": self.connected_at.isoformat() if self.connected_at else None,
            "last_activity": self.last_activity.isoformat() if self.last_activity else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "is_active": self.is_active,
            "reconnect_count": self.reconnect_count,
            "owner_type": self.owner_type or "master",
            "owner_name": self.owner_name,
            "owner_token_fingerprint": self.owner_token_fingerprint,
            "source_ip": self.source_ip,
            "tenant_labels": list(self.tenant_labels or []),
        }


class EventHook(Base):
    """Event hook registration for webhook notifications."""

    __tablename__ = "event_hooks"

    id = Column(String(36), primary_key=True)
    url = Column(String(2048), nullable=False)
    events = Column(JSON, nullable=False)
    session_id = Column(String(36), nullable=True)
    headers_encrypted = Column(Text, nullable=True)
    secret_encrypted = Column(Text, nullable=True)
    include_output = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "events": self.events,
            "session_id": self.session_id,
            "include_output": self.include_output,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class WebhookDelivery(Base):
    """Outbox delivery record for event hooks."""

    __tablename__ = "webhook_deliveries"

    delivery_id = Column(String(36), primary_key=True)
    event_id = Column(String(36), nullable=False, index=True)
    hook_id = Column(String(36), nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    url = Column(String(2048), nullable=False)
    payload_json = Column(Text, nullable=False)
    headers_json = Column(Text, nullable=True)
    status = Column(String(16), default="pending", index=True)
    attempts = Column(Integer, default=0)
    next_retry_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    http_status = Column(Integer, nullable=True)
    leased_by = Column(String(64), nullable=True)
    leased_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class AuditLogEntry(Base):
    """Persistent audit log entry — command execution trail in PostgreSQL.

    Mirrors the metadata-only AuditEvent fields plus command execution
    details (command, exit_code, duration_ms). No command output, no
    file content, no secrets are stored.
    """

    __tablename__ = "audit_log"

    id = Column(String(36), primary_key=True)
    event_id = Column(String(64), nullable=False, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    session_id = Column(String(36), nullable=True, index=True)
    actor_type = Column(String(64), nullable=True)
    actor_name = Column(String(255), nullable=True)
    actor_fingerprint = Column(String(64), nullable=True)
    request_id = Column(String(64), nullable=True)
    source_ip = Column(String(64), nullable=True)
    route = Column(String(255), nullable=True)
    tool = Column(String(128), nullable=True)
    action = Column(String(512), nullable=True)
    target_type = Column(String(64), nullable=True)
    target_id = Column(String(512), nullable=True)
    policy = Column(String(128), nullable=True)
    profile = Column(String(128), nullable=True)
    decision = Column(String(16), nullable=True)
    reason = Column(Text, nullable=True)
    error_code = Column(String(64), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    command = Column(Text, nullable=True)
    exit_code = Column(Integer, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "session_id": self.session_id,
            "actor_type": self.actor_type,
            "actor_name": self.actor_name,
            "actor_fingerprint": self.actor_fingerprint,
            "request_id": self.request_id,
            "source_ip": self.source_ip,
            "route": self.route,
            "tool": self.tool,
            "action": self.action,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "policy": self.policy,
            "profile": self.profile,
            "decision": self.decision,
            "reason": self.reason,
            "error_code": self.error_code,
            "metadata": self.metadata_json or {},
            "command": self.command,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


_agent_events_seq = SASequence("agent_events_sequence_seq")


class AgentEventRecord(Base):
    """Append-only agent event log row (observability v2).

    Each event carries a monotonically increasing ``sequence`` drawn from the
    dedicated ``agent_events_sequence_seq`` PostgreSQL sequence, enabling
    replay/resume cursors scoped per job.
    """

    __tablename__ = "agent_events"
    __mapper_args__ = {"eager_defaults": True}

    id = Column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    sequence = Column(BigInteger, _agent_events_seq, nullable=False, unique=True)
    job_id = Column(String(36), nullable=False, index=True)
    attempt_id = Column(String(36), nullable=True, index=True)
    owner_id = Column(String(128), nullable=False)
    agent_id = Column(String(128), nullable=False)
    event_type = Column(String(32), nullable=False)
    payload = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SessionStore:
    """Async session store using PostgreSQL."""

    def __init__(self, database_url: str):
        self._database_url = database_url
        self._engine: AsyncEngine | None = None
        self._session_maker: async_sessionmaker[AsyncSession] | None = None
        # Serializes reconnect()/disconnect() so concurrent health probes
        # cannot race to dispose and rebuild the engine.
        self._reconnect_lock = asyncio.Lock()
        # Set when the store has successfully connected and persisted
        # sessions were restored (lifespan or health recovery). Cleared
        # on a failed connect so a later recovery re-restores them.
        self._sessions_restored_after_recovery = False

    @property
    def session_maker(self) -> async_sessionmaker[AsyncSession] | None:
        """Expose the async session maker for sibling stores (agent events)."""
        return self._session_maker

    async def connect(self):
        """Initialize database connection, proving reachability first.

        Creating the engine alone does not open a connection, so a store
        started while PostgreSQL is down would otherwise report success
        while the pool holds dead connections and ``/health`` stays
        degraded forever. Verify with ``SELECT 1`` and dispose the
        half-built engine on failure so callers see a clean failure.
        """
        engine = None
        try:
            engine = create_async_engine(
                self._database_url,
                echo=False,
                pool_pre_ping=True,
                pool_recycle=300,
            )
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            self._engine = engine
            self._session_maker = async_sessionmaker(
                self._engine, class_=AsyncSession, expire_on_commit=False
            )

            # Persistent-session schema ownership belongs to Alembic.
            # SessionStore startup must not silently create/reshape ssh_sessions.
            logger.info("Connected To Postgresql Session Store")
        except Exception as exc:
            logger.error("Failed to connect to PostgreSQL: %s", exc)
            if engine is not None:
                try:
                    await engine.dispose()
                except Exception:
                    logger.warning("Failed to dispose unusable engine", exc_info=True)
            self._engine = None
            self._session_maker = None
            self._sessions_restored_after_recovery = False
            raise

    async def reconnect(self):
        """Replace the engine with a fresh one, proving reachability.

        Used when a health probe finds the pooled connections dead (e.g.
        PostgreSQL was down at startup or restarted). On failure the store
        is left disconnected (``_engine``/``_session_maker`` are ``None``)
        and the exception propagates; the caller decides whether to retry.

        Serialized: concurrent callers wait, then re-check health under
        the lock so only one rebuild happens per outage.
        """
        async with self._reconnect_lock:
            if self._engine is not None:
                try:
                    from sqlalchemy import text

                    async with self._engine.connect() as connection:
                        await connection.execute(text("SELECT 1"))
                    return
                except Exception:
                    pass
            if self._engine is not None:
                await self._engine.dispose()
                self._engine = None
                self._session_maker = None
            await self.connect()

    async def disconnect(self):
        """Close database connection and drop engine/session-maker refs."""
        async with self._reconnect_lock:
            if self._engine:
                await self._engine.dispose()
                logger.info("Disconnected From Postgresql")
            self._engine = None
            self._session_maker = None

    async def save_session(
        self,
        session_id: str,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        key_passphrase: str | None = None,
        ttl: int = 3600,
        owner_type: str = "master",
        owner_name: str | None = None,
        owner_token_fingerprint: str | None = None,
        source_ip: str | None = None,
        tenant_labels: tuple[str, ...] | list[str] = (),
    ) -> None:
        """Save session to database."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            secret_manager = _get_secret_manager()
            db_session = PersistentSession(
                session_id=session_id,
                host=host,
                port=port,
                username=username,
                password_encrypted=secret_manager.encrypt(password) if password else None,
                private_key_encrypted=secret_manager.encrypt(private_key) if private_key else None,
                key_passphrase_encrypted=secret_manager.encrypt(key_passphrase)
                if key_passphrase
                else None,
                expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
                is_active=True,
                owner_type=owner_type,
                owner_name=owner_name,
                owner_token_fingerprint=owner_token_fingerprint,
                source_ip=source_ip,
                tenant_labels=list(tenant_labels or ()),
            )

            await session.merge(db_session)
            await session.commit()

            logger.info("Session %s saved to database", session_id)

    async def get_session(self, session_id: str) -> dict | None:
        """Get session from database."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(
                    PersistentSession.session_id == session_id,
                    PersistentSession.is_active == True,  # noqa: E712
                    PersistentSession.expires_at > datetime.now(UTC),
                )
            )
            db_session = result.scalar_one_or_none()

            if db_session:
                # Update Last Activity
                db_session.last_activity = datetime.now(UTC)
                await session.commit()
                return db_session.to_dict()

            return None

    async def update_session_activity(self, session_id: str) -> None:
        """Update session last activity."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(PersistentSession.session_id == session_id)
            )
            db_session = result.scalar_one_or_none()

            if db_session:
                db_session.last_activity = datetime.now(UTC)
                await session.commit()

    async def refresh_session_expiry(self, session_id: str, ttl: int) -> None:
        """Extend a restored session lease without rewriting credentials."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(PersistentSession.session_id == session_id)
            )
            db_session = result.scalar_one_or_none()
            if db_session:
                now = datetime.now(UTC)
                db_session.last_activity = now
                db_session.expires_at = now + timedelta(seconds=ttl)
                db_session.is_active = True
                await session.commit()

    async def deactivate_session(self, session_id: str) -> None:
        """Deactivate session."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(PersistentSession.session_id == session_id)
            )
            db_session = result.scalar_one_or_none()

            if db_session:
                db_session.is_active = False
                await session.commit()
                logger.info("Session %s deactivated", session_id)

    async def list_active_sessions(self) -> list[dict]:
        """List all active sessions."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(
                    PersistentSession.is_active == True,  # noqa: E712
                    PersistentSession.expires_at > datetime.now(UTC),
                )
            )
            sessions = result.scalars().all()
            return [s.to_dict() for s in sessions]

    async def cleanup_expired_sessions(self) -> int:
        """Remove expired sessions in batches. Returns count removed."""
        total = 0
        batch_size = 1000
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import delete, select

            while True:
                subq = (
                    select(PersistentSession.session_id)
                    .where(PersistentSession.expires_at < datetime.now(UTC))
                    .limit(batch_size)
                )
                result = await session.execute(
                    delete(PersistentSession).where(PersistentSession.session_id.in_(subq))
                )
                await session.commit()
                if cast(CursorResult, result).rowcount == 0:
                    break
                total += cast(CursorResult, result).rowcount

        if total > 0:
            logger.info("Cleaned up %d expired sessions", total)
        return total

    async def get_session_credentials(self, session_id: str) -> dict | None:
        """Get decrypted credentials for session."""
        sm = self._session_maker
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(PersistentSession).where(
                    PersistentSession.session_id == session_id,
                    PersistentSession.is_active == True,  # noqa: E712
                )
            )
            db_session = result.scalar_one_or_none()

            if not db_session:
                return None

            secret_manager = _get_secret_manager()
            return {
                "host": db_session.host,
                "port": db_session.port,
                "username": db_session.username,
                "password": secret_manager.decrypt(db_session.password_encrypted)
                if db_session.password_encrypted
                else None,
                "private_key": secret_manager.decrypt(db_session.private_key_encrypted)
                if db_session.private_key_encrypted
                else None,
                "key_passphrase": secret_manager.decrypt(db_session.key_passphrase_encrypted)
                if db_session.key_passphrase_encrypted
                else None,
            }
